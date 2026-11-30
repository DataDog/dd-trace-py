"""Non-AI search strategies, which the agent is compared against on the same budget.

Each strategy proposes the next spec from the campaign history. The shared driver (run_search)
measures it and, on a regression verdict, hands the spec to Campaign.investigate, exactly as an
agent reporting a suspected regression would.
"""

from __future__ import annotations

from collections.abc import Iterator
import random
from typing import Any
from typing import Optional

from . import oracle
from . import workloads
from .campaign import BudgetExhausted
from .campaign import Campaign


class RandomStrategy:
    name = "random"

    def __init__(self, target: str, seed: int) -> None:
        self.target = target
        self.rng = random.Random(seed)  # nosec B311 - seeded search, not security

    def proposals(self) -> Iterator[tuple[dict[str, Any], str]]:
        while True:
            yield workloads.random_spec(self.target, self.rng), "uniform random draw"


class HeuristicStrategy:
    """One-factor-at-a-time from the defaults: each field's extremes (or each choice), then pairs
    of extremes for the fields that moved the effect most. A reasonable engineer's first sweep.
    """

    name = "heuristic"

    def __init__(self, target: str, seed: int) -> None:
        self.target = target
        self.rng = random.Random(seed)  # nosec B311 - seeded search, not security
        self.observed: dict[tuple[str, Any], float] = {}
        self._factor_for_note: dict[str, tuple[str, Any]] = {}

    def _extremes(self, f: workloads.Field) -> list[Any]:
        if f.kind == "bool":
            return [not f.default]
        if f.kind == "choice":
            return [c for c in f.choices if c != f.default]
        return [v for v in (f.lo, f.hi) if v is not None and v != f.default]

    def _clamp_to_valid(self, spec: dict[str, Any]) -> Optional[dict[str, Any]]:
        full, errors = workloads.validate(self.target, spec)
        if not errors:
            return full
        # Too large: halve the biggest integer fields until the workload fits.
        target = workloads.TARGETS[self.target]
        trial = dict(full)
        for _ in range(20):
            ints = [f for f in target.fields if f.kind == "int" and f.name != "seed" and trial[f.name] > (f.lo or 0)]
            if not ints:
                return None
            biggest = max(ints, key=lambda f: trial[f.name] / max(f.default, 1))
            trial[biggest.name] = max(int(biggest.lo or 0), trial[biggest.name] // 2)
            full, errors = workloads.validate(self.target, trial)
            if not errors:
                return full
        return None

    def proposals(self) -> Iterator[tuple[dict[str, Any], str]]:
        # Canonicalization can make different proposals the same workload (for example an extreme
        # zipf_s with cyclic access is just the defaults); never spend budget on a repeat.
        seen: set[str] = set()
        for spec, note in self._raw_proposals():
            key = workloads.spec_id(self.target, spec)
            if key not in seen:
                seen.add(key)
                yield spec, note

    def _raw_proposals(self) -> Iterator[tuple[dict[str, Any], str]]:
        target = workloads.TARGETS[self.target]
        base = target.defaults()
        yield workloads.validate(self.target, base)[0], "defaults"
        for f in target.fields:
            if f.name in ("seed",):
                continue
            for value in self._extremes(f):
                spec = self._clamp_to_valid(dict(base, **{f.name: value}))
                if spec is not None:
                    note = f"one factor: {f.name}={value!r}"
                    self._factor_for_note[note] = (f.name, value)
                    yield spec, note
        # Combine the extremes that produced the largest effects so far, two at a time.
        ranked = sorted(self.observed.items(), key=lambda kv: kv[1], reverse=True)
        top = [factor for factor, _ in ranked[:6]]
        for i in range(len(top)):
            for j in range(i + 1, len(top)):
                (fa, va), (fb, vb) = top[i], top[j]
                if fa == fb:
                    continue
                spec = self._clamp_to_valid(dict(base, **{fa: va, fb: vb}))
                if spec is not None:
                    yield spec, f"pair: {fa}={va!r}, {fb}={vb!r}"
        while True:
            yield workloads.random_spec(self.target, self.rng), "random after exhausting the sweep"

    def observe(self, note: str, effect: Optional[float]) -> None:
        factor = self._factor_for_note.get(note)
        if factor is not None and effect is not None:
            self.observed[factor] = effect


class StrategyError(RuntimeError):
    pass


def run_search(
    campaign: Campaign, strategy: Any, stop_after_findings: int = 1, max_invalid_in_a_row: int = 25
) -> dict[str, Any]:
    """Drive a non-AI strategy until the budget runs out or enough findings are confirmed.

    Invalid proposals cost no budget, so a strategy that only proposes invalid specs would never
    finish; after max_invalid_in_a_row of them in a row the search stops with an error instead.
    """
    proposals = strategy.proposals()
    invalid_in_a_row = 0
    try:
        while campaign.budget.remaining > 0 and len(campaign.findings) < stop_after_findings:
            spec, note = next(proposals)
            result = campaign.measure(spec, purpose="explore", note=note)
            if "error" in result:
                if result["error"] != "invalid spec":
                    # A failed experiment is already recorded and charged; it says nothing about
                    # whether the strategy can propose valid specs.
                    continue
                invalid_in_a_row += 1
                if invalid_in_a_row >= max_invalid_in_a_row:
                    raise StrategyError(f"{invalid_in_a_row} invalid proposals in a row; last: {result['problems']}")
                continue
            invalid_in_a_row = 0
            if hasattr(strategy, "observe"):
                strategy.observe(note, result.get("effect"))
            if result["verdict"] == oracle.REGRESSION:
                campaign.investigate(spec, hypothesis=note)
    except BudgetExhausted:
        pass
    return {
        "strategy": strategy.name,
        "measurements": campaign.budget.used,
        "findings": [f.to_dict() for f in campaign.findings],
    }
