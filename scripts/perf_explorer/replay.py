"""Replay a recorded campaign exactly, and reproduce a finding on fresh measurements.

replay: re-runs the campaign's strategy, but every measurement is served from the recorded raw
result files (the verdict is recomputed by the oracle) and every agent model turn from
agent_turns.jsonl. Nothing is measured and no model is called, so the replay is deterministic: it
either matches the original step for step or reports the first step where it differs. Because
verdicts are recomputed from raw data, a replay also re-scores an old campaign after oracle changes.

reproduce: re-confirms a recorded finding in a fresh benchmark session with new worker-order and
layout seeds, after checking that both wheels are still the exact builds the campaign used.
"""

from __future__ import annotations

from dataclasses import fields
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from typing import Optional

from . import agent
from . import oracle
from . import strategies
from . import workloads
from .campaign import Budget
from .campaign import BudgetExhausted
from .campaign import Campaign
from .session import SESSIONS_DIR
from .session import Session
from .session import wheel_for_label


CAMPAIGNS_DIR = Path(".perf-explorer") / "campaigns"


class ReplayDivergence(Exception):
    """The replayed campaign asked for something the recording does not contain.

    Not a RuntimeError: Campaign.measure records RuntimeError as a failed experiment and carries on,
    which would hide the divergence instead of stopping the replay at it.
    """


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _settings(data: dict[str, Any]) -> oracle.Settings:
    known = {f.name for f in fields(oracle.Settings)}
    return oracle.Settings(**{k: v for k, v in data.items() if k in known})


class ReplaySession:
    """Serves recorded measurements, in order, in place of a benchmark container."""

    def __init__(self, root: Path, config: dict[str, Any], ledger: list[dict[str, Any]]) -> None:
        self.root = root
        self.config = config
        self.ledger = ledger
        self.session_dir = root / SESSIONS_DIR / config["session"]["session"]
        self.labels = config["session"]["labels"]
        self.manifests: dict[str, dict[str, Any]] = {"baseline": {}, "candidate": {}}
        self.calls = 0

    def run(
        self,
        target: str,
        spec: dict[str, Any],
        processes: int = 20,
        order_seed: Optional[int] = None,
        settings: Optional[oracle.Settings] = None,
    ) -> dict[str, Any]:
        index = self.calls
        self.calls += 1
        if index >= len(self.ledger):
            raise ReplayDivergence(f"step {index + 1}: the replay measured more than the {len(self.ledger)} recorded")
        recorded = self.ledger[index]
        requested = workloads.spec_id(target, spec)
        if requested != recorded["spec_id"]:
            raise ReplayDivergence(
                f"step {index + 1}: replay measured spec {requested} but the recording has {recorded['spec_id']}"
            )
        if recorded["result"]["verdict"] == "error":
            # Reproduce the recorded failure; the campaign records it and moves on, as it did originally.
            raise RuntimeError(recorded["result"].get("error", "recorded experiment failure"))
        exp_dir = self.session_dir / recorded["experiment"]
        stored = json.loads((exp_dir / "verdict.json").read_text())
        verdict = oracle.compare_files(
            exp_dir / "baseline.json",
            exp_dir / "candidate.json",
            settings=_settings(stored["settings"]),
            provenance=stored["provenance"],
        )
        record = verdict.to_dict()
        record.update({"spec": spec, "elapsed_s": recorded.get("elapsed_s"), "loops": stored.get("loops")})
        return record


def _namespace(block: dict[str, Any], turn: int, position: int) -> SimpleNamespace:
    kind = block["type"]
    if kind == "tool_use":
        return SimpleNamespace(type=kind, id=f"replay_{turn}_{position}", name=block["name"], input=block["input"])
    if kind == "thinking":
        return SimpleNamespace(type=kind, thinking=block.get("summary", ""))
    if kind == "text":
        return SimpleNamespace(type=kind, text=block.get("text", ""))
    return SimpleNamespace(type=kind)


class ReplayClient:
    """Returns recorded agent turns in order, in place of the Messages API."""

    def __init__(self, turns: list[dict[str, Any]]) -> None:
        self.turns = turns
        self.calls = 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request: Any) -> SimpleNamespace:
        if self.calls >= len(self.turns):
            raise ReplayDivergence(f"the replayed agent asked for turn {self.calls + 1}; {len(self.turns)} recorded")
        turn = self.turns[self.calls]
        self.calls += 1
        return SimpleNamespace(
            content=[_namespace(b, turn["turn"], i) for i, b in enumerate(turn["blocks"])],
            stop_reason=turn["stop_reason"],
            model=turn.get("model"),
            usage=SimpleNamespace(**turn["usage"]),
        )


def _step(entry: dict[str, Any]) -> tuple[Any, ...]:
    r = entry["result"]
    return (entry["purpose"], entry["spec_id"], r["verdict"], r.get("effect"))


def compare(original: list[dict[str, Any]], replayed: list[dict[str, Any]]) -> dict[str, Any]:
    """Step-by-step comparison of two ledgers: identical, or the first step that differs."""
    for i, (a, b) in enumerate(zip(original, replayed)):
        if _step(a) != _step(b):
            return {"identical": False, "first_difference": i + 1, "original": _step(a), "replayed": _step(b)}
    if len(original) != len(replayed):
        return {
            "identical": False,
            "first_difference": min(len(original), len(replayed)) + 1,
            "original_steps": len(original),
            "replayed_steps": len(replayed),
        }
    return {"identical": True, "steps": len(original)}


def replay(root: Path, name: str, into: Optional[str] = None) -> dict[str, Any]:
    root = root.resolve()
    source = root / CAMPAIGNS_DIR / name
    config = json.loads((source / "campaign.json").read_text())
    ledger = _load_jsonl(source / "ledger.jsonl")
    target_name = into or f"{name}-replay"
    directory = root / CAMPAIGNS_DIR / target_name
    if directory.exists():
        raise SystemExit(f"perf-explore: {target_name!r} already exists; pass --into to choose another name")
    session = ReplaySession(root, config, ledger)
    settings = _settings(json.loads(_first_verdict(root, config, ledger)).get("settings", {})) if ledger else None
    campaign = Campaign(
        session,
        config["target"],
        directory,
        Budget(config["budget"]),
        strategy=config["strategy"],
        settings=settings or oracle.Settings(min_effect=config.get("min_effect", 0.05)),
        processes=config.get("processes", 20),
        confirm_repeats=config.get("confirm_repeats", 3),
    )
    (directory / "campaign.json").write_text(json.dumps(dict(config, replay_of=name), indent=2) + "\n")
    strategy = config["strategy"]

    divergence: Optional[str] = None
    try:
        if strategy == "agent":
            turns = _load_jsonl(source / "agent_turns.jsonl")
            args = SimpleNamespace(
                model=_model(turns),
                effort="recorded",
                show_diff=False,
                no_fallbacks=True,
                stop_after=1,
                max_turns=len(turns),
            )
            summary = agent.run_agent(campaign, root, args, client=ReplayClient(turns))
        elif strategy in ("random", "heuristic"):
            cls = {"random": strategies.RandomStrategy, "heuristic": strategies.HeuristicStrategy}[strategy]
            summary = strategies.run_search(campaign, cls(config["target"], config.get("seed", 0)))
        else:
            # Interactive campaigns have no strategy to re-run: re-score each recorded step in order.
            for entry in ledger:
                campaign.measure(entry["spec"], purpose=entry["purpose"], note=entry.get("note"))
            summary = {
                "strategy": strategy,
                "measurements": campaign.budget.used,
                "findings": [f.to_dict() for f in campaign.findings],
            }
    except ReplayDivergence as e:
        divergence = str(e)
        summary = {
            "strategy": strategy,
            "measurements": campaign.budget.used,
            "findings": [f.to_dict() for f in campaign.findings],
        }
    except BudgetExhausted:
        summary = {
            "strategy": strategy,
            "measurements": campaign.budget.used,
            "findings": [f.to_dict() for f in campaign.findings],
        }

    result = compare(ledger, _load_jsonl(directory / "ledger.jsonl"))
    if divergence:
        result.update(identical=False, divergence=divergence)
    original_findings = [f["spec_id"] for f in _load_jsonl(source / "findings.jsonl")]
    replayed_findings = [f["spec_id"] for f in _load_jsonl(directory / "findings.jsonl")]
    # Interactive replays re-score each step but do not re-run investigate, so they record no findings.
    result["findings_match"] = (
        None if strategy not in ("agent", "random", "heuristic") else (original_findings == replayed_findings)
    )
    summary.update(campaign=target_name, replay_of=name, comparison=result)
    (directory / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    return {
        "replay": target_name,
        "directory": str(directory),
        "comparison": result,
        "original_findings": original_findings,
        "replayed_findings": replayed_findings,
    }


def _first_verdict(root: Path, config: dict[str, Any], ledger: list[dict[str, Any]]) -> str:
    session_dir = root / SESSIONS_DIR / config["session"]["session"]
    for entry in ledger:
        if entry.get("experiment"):
            return str((session_dir / entry["experiment"] / "verdict.json").read_text())
    return "{}"


def _model(turns: list[dict[str, Any]]) -> str:
    return str(next((t["model"] for t in turns if t.get("model")), "recorded"))


def check_wheels(root: Path, config: dict[str, Any]) -> None:
    """Refuse to reproduce against wheels that are not the exact builds the campaign measured."""
    recorded = config["session"].get("wheel_sha256", {})
    for side, label in config["session"]["labels"].items():
        _, manifest = wheel_for_label(root, label)
        if recorded.get(side) and manifest["wheel_sha256"] != recorded[side]:
            raise SystemExit(
                f"perf-explore: the {side} wheel {label!r} was rebuilt since this campaign "
                f"(sha256 {manifest['wheel_sha256'][:12]}, campaign used {recorded[side][:12]}); "
                "rebuild it from the recorded ref or reproduce against new labels explicitly"
            )


def reproduce(root: Path, name: str, finding: int = 0, repeats: int = 3) -> dict[str, Any]:
    root = root.resolve()
    directory = root / CAMPAIGNS_DIR / name
    config = json.loads((directory / "campaign.json").read_text())
    recorded = _load_jsonl(directory / "findings.jsonl")
    if not recorded:
        raise SystemExit(f"perf-explore: campaign {name!r} has no findings to reproduce")
    if not 0 <= finding < len(recorded):
        raise SystemExit(f"perf-explore: campaign {name!r} has {len(recorded)} finding(s); --finding is 0-based")
    target_finding = recorded[finding]
    check_wheels(root, config)
    labels = config["session"]["labels"]
    attempts = directory / "reproductions"
    attempt = len(list(attempts.glob("finding-*"))) if attempts.exists() else 0
    scratch = attempts / f"finding-{finding}-{attempt}"
    with Session(root, labels["baseline"], labels["candidate"]) as session:
        campaign = Campaign(
            session,
            config["target"],
            scratch,
            Budget(repeats),
            strategy="reproduce",
            settings=oracle.Settings(min_effect=config.get("min_effect", 0.05)),
            processes=config.get("processes", 20),
            confirm_repeats=repeats,
        )
        # New order and layout seeds, so the check is independent of the original measurements.
        campaign._order_seed = 50_000 + 1_000 * attempt
        outcome = campaign.confirm(target_finding["spec"], note=f"reproduce finding {finding} of {name}")
    result = {
        "campaign": name,
        "finding": finding,
        "spec_id": target_finding["spec_id"],
        "reproduced": bool(outcome.get("confirmed")),
        "original_median_effect": target_finding["median_effect"],
        "reproduced_median_effect": outcome.get("median_effect"),
        "effects": outcome.get("effects"),
        "regressions": f"{outcome.get('regressions')}/{outcome.get('repeats')}",
        "wheels": config["session"].get("wheel_sha256"),
        "directory": str(scratch),
    }
    with (directory / "reproductions.jsonl").open("a") as f:
        f.write(json.dumps(result) + "\n")
    return result
