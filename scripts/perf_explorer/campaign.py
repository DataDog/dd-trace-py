"""One exploration campaign: a budget of measurements against a fixed baseline/candidate pair.

Every strategy (agent, random, heuristic) spends the same budget through the same three steps:

- measure:  run one spec once.
- confirm:  re-run a suspected regression with fresh order and layout seeds; it counts only if
            it holds in most repeats, with every repeat on the slow side.
- minimize: move each field toward its default while the regression still confirms, so the
            reported reproduction is the simplest workload that shows it.

Everything is appended to a JSON-lines ledger, which is the record the evaluation is scored from.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import json
from pathlib import Path
import statistics
import subprocess  # nosec B404
import time
from typing import Any
from typing import Optional

from . import oracle
from . import workloads


class BudgetExhausted(RuntimeError):
    pass


@dataclass
class Budget:
    measurements: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return self.measurements - self.used

    def charge(self) -> None:
        if self.used >= self.measurements:
            raise BudgetExhausted(f"measurement budget of {self.measurements} is used up")
        self.used += 1


@dataclass
class Finding:
    target: str
    spec: dict[str, Any]
    effect: float
    confirmations: list[dict[str, Any]] = field(default_factory=list)
    minimized: bool = False
    hypothesis: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "spec_id": workloads.spec_id(self.target, self.spec),
            "spec": self.spec,
            "median_effect": self.effect,
            "minimized": self.minimized,
            "hypothesis": self.hypothesis,
            "confirmations": self.confirmations,
        }


def summarize(record: dict[str, Any]) -> dict[str, Any]:
    """The part of a verdict a strategy sees: compact, without file paths or settings."""
    return {
        "verdict": record["verdict"],
        "effect": record["effect"],
        "ci_low": record["ci_low"],
        "ci_high": record["ci_high"],
        "p_value": record["p_value"],
        "baseline_median_s": (record.get("baseline") or {}).get("median_of_process_means"),
        "candidate_median_s": (record.get("candidate") or {}).get("median_of_process_means"),
        "issues": [f"{i['side']}:{i['code']}" for i in record.get("issues", [])],
    }


class Campaign:
    def __init__(
        self,
        session: Any,
        target: str,
        directory: Path,
        budget: Budget,
        strategy: str,
        settings: Optional[oracle.Settings] = None,
        processes: int = 20,
        confirm_repeats: int = 3,
    ) -> None:
        self.session = session
        self.target = target
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.dir / "ledger.jsonl"
        self.findings_path = self.dir / "findings.jsonl"
        self.budget = budget
        self.strategy = strategy
        self.settings = settings or oracle.Settings()
        self.processes = processes
        self.confirm_repeats = confirm_repeats
        self.started = time.monotonic()
        self.history: list[dict[str, Any]] = []
        self.findings: list[Finding] = []
        self._order_seed = 1000

    def resume(self) -> Campaign:
        """Reload budget, history and findings from this campaign's files, for a new process."""
        if self.ledger_path.exists():
            self.history = [json.loads(line) for line in self.ledger_path.read_text().splitlines() if line.strip()]
        self.budget.used = len(self.history)
        self._order_seed = 1000 + len(self.history)
        if self.findings_path.exists():
            for line in self.findings_path.read_text().splitlines():
                if line.strip():
                    data = json.loads(line)
                    self.findings.append(
                        Finding(
                            target=data["target"],
                            spec=data["spec"],
                            effect=data["median_effect"],
                            confirmations=data.get("confirmations", []),
                            minimized=data.get("minimized", False),
                            hypothesis=data.get("hypothesis"),
                        )
                    )
        return self

    def _log(self, entry: dict[str, Any]) -> None:
        with self.ledger_path.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def measure(self, spec: dict[str, Any], purpose: str = "explore", note: Optional[str] = None) -> dict[str, Any]:
        """Run one spec. Invalid specs are rejected without spending budget."""
        full, errors = workloads.validate(self.target, spec)
        if errors:
            return {"error": "invalid spec", "problems": errors}
        self.budget.charge()
        self._order_seed += 1
        try:
            record = self.session.run(
                self.target, full, processes=self.processes, order_seed=self._order_seed, settings=self.settings
            )
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            # One failed experiment (a worker crash or timeout) is recorded and costs its budget,
            # but does not end the campaign.
            failure = {
                "index": self.budget.used,
                "elapsed_campaign_s": round(time.monotonic() - self.started, 1),
                "strategy": self.strategy,
                "purpose": purpose,
                "note": note,
                "spec_id": workloads.spec_id(self.target, full),
                "spec": full,
                "result": {"verdict": "error", "effect": None, "error": str(e)[-500:]},
            }
            self._log(failure)
            self.history.append(failure)
            return {"error": "experiment failed", "detail": str(e)[-300:], "budget_remaining": self.budget.remaining}
        entry = {
            "index": self.budget.used,
            "elapsed_campaign_s": round(time.monotonic() - self.started, 1),
            "strategy": self.strategy,
            "purpose": purpose,
            "note": note,
            "spec_id": workloads.spec_id(self.target, full),
            "spec": full,
            "result": summarize(record),
            "experiment": record["provenance"]["experiment"],
            "elapsed_s": record["elapsed_s"],
        }
        self._log(entry)
        self.history.append(entry)
        return dict(entry["result"], spec_id=entry["spec_id"], budget_remaining=self.budget.remaining)

    def confirm(self, spec: dict[str, Any], note: Optional[str] = None) -> dict[str, Any]:
        """Re-run a suspected regression with fresh order and layout seeds."""
        results = []
        for _ in range(self.confirm_repeats):
            if self.budget.remaining <= 0:
                break
            result = self.measure(spec, purpose="confirm", note=note)
            if "error" in result:
                return result
            results.append(result)
        regressions = sum(r["verdict"] == oracle.REGRESSION for r in results)
        effects = [r["effect"] for r in results if r["effect"] is not None]
        confirmed = (
            len(results) == self.confirm_repeats
            and regressions * 2 > len(results)
            and bool(effects)
            and all(e > 0 for e in effects)
        )
        return {
            "confirmed": confirmed,
            "regressions": regressions,
            "repeats": len(results),
            "median_effect": statistics.median(effects) if effects else None,
            "effects": effects,
            "budget_remaining": self.budget.remaining,
        }

    def minimize(self, spec: dict[str, Any], effect: float, note: Optional[str] = None) -> tuple[dict[str, Any], bool]:
        """Reset fields to their defaults while the regression persists, so the reported
        reproduction is the simplest workload that still shows it.

        A reset is kept when a single re-measurement is still a regression of at least half the
        original effect; the caller re-confirms the result. Passes repeat until none changes
        anything, because one field's reset can be invalid until another field is reset first
        (rule_tags cannot exceed span_tags, for example). Inactive fields are already at their
        defaults after validation, so they never cost a measurement, and a trial spec is never
        measured twice.
        """
        target = workloads.TARGETS[self.target]
        current, _ = workloads.validate(self.target, spec)
        changed = False
        tried: set[str] = set()
        progress = True
        while progress:
            progress = False
            for f in target.fields:
                if f.name == "seed" or current[f.name] == f.default:
                    continue
                trial, errors = workloads.validate(self.target, dict(current, **{f.name: f.default}))
                trial_id = workloads.spec_id(self.target, trial)
                if errors or trial_id in tried:
                    continue
                if self.budget.remaining <= self.confirm_repeats:
                    # Keep enough budget to re-confirm what has been minimized so far.
                    return current, changed
                tried.add(trial_id)
                result = self.measure(trial, purpose="minimize", note=f"reset {f.name} to {f.default!r}")
                if result.get("verdict") == oracle.REGRESSION and (result.get("effect") or 0) >= effect / 2:
                    current, changed, progress = trial, True, True
        return current, changed

    def record_finding(self, finding: Finding) -> None:
        self.findings.append(finding)
        with self.findings_path.open("a") as f:
            f.write(json.dumps(finding.to_dict(), default=str) + "\n")

    def investigate(self, spec: dict[str, Any], hypothesis: Optional[str] = None) -> dict[str, Any]:
        """Confirm, minimize and re-confirm a suspected regression; record it if it holds."""
        first = self.confirm(spec, note="confirm suspected regression")
        if "error" in first or not first["confirmed"]:
            return {"status": "not confirmed", **first}
        minimized, changed = self.minimize(spec, first["median_effect"], note="minimize")
        final = first
        if changed:
            second = self.confirm(minimized, note="confirm minimized reproduction")
            if second.get("confirmed"):
                final = second
            else:
                minimized, changed = workloads.validate(self.target, spec)[0], False
        finding = Finding(
            target=self.target,
            spec=minimized,
            effect=final["median_effect"],
            confirmations=[first] + ([final] if changed else []),
            minimized=changed,
            hypothesis=hypothesis,
        )
        self.record_finding(finding)
        return {"status": "confirmed", "finding": finding.to_dict(), "budget_remaining": self.budget.remaining}
