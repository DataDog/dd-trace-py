"""Render a campaign directory as a Markdown report for sharing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import workloads


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _pct(value: Any) -> str:
    return "-" if value is None else f"{value * 100:+.1f}%"


def _changed(target: str, spec: dict[str, Any]) -> str:
    # The seed is listed too: a repeat with a different seed is a different workload instance.
    defaults = workloads.validate(target, {})[0]
    diff = {k: v for k, v in spec.items() if defaults.get(k) != v}
    return ", ".join(f"`{k}={v}`" for k, v in diff.items()) or "defaults"


def _consistent_small_slowdowns(ledger: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Measurements below the regression threshold whose whole confidence interval is above zero."""
    return [
        e
        for e in ledger
        if e["result"].get("verdict") == "no_change"
        and e["result"].get("ci_low") is not None
        and e["result"]["ci_low"] > 0
    ]


def render(directory: Path) -> str:
    config = json.loads((directory / "campaign.json").read_text())
    target = config["target"]
    ledger = _load_jsonl(directory / "ledger.jsonl")
    findings = _load_jsonl(directory / "findings.jsonl")
    summary_path = directory / "summary.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    session = config.get("session", {})
    labels = session.get("labels", {})

    lines = [f"# Performance investigation: {config['campaign']}", ""]
    if findings:
        f = findings[0]
        lines += [
            f"**Verdict: regression found.** The candidate is **{_pct(f['median_effect'])}** slower "
            f"(median of {len(f['confirmations'][-1]['effects']) if f.get('confirmations') else '?'} confirmations).",
            "",
            f"**Minimal reproduction** ({target}): {_changed(target, f['spec'])}",
            "",
            "```json",
            json.dumps(f["spec"], indent=2, sort_keys=True),
            "```",
            "",
        ]
        if f.get("hypothesis"):
            lines += [f"**Why (the investigator's hypothesis, not verified):** {f['hypothesis']}", ""]
    else:
        lines += [
            "**Verdict: no regression found within the budget.** "
            "This is not proof of no regression; see what was tested below.",
            "",
        ]
        small = _consistent_small_slowdowns(ledger)
        if len(small) >= 2:
            effects = sorted(e["result"]["effect"] for e in small)
            lines += [
                f"**Possible small regression below the threshold:** {len(small)} measurements were slower "
                f"by {_pct(effects[0])} to {_pct(effects[-1])} with confidence intervals entirely above zero "
                f"(measurements {', '.join(str(e['index']) for e in small)}). Effects this small can come from "
                "build-to-build code layout alone, so this run cannot attribute them to the change; confirm "
                "on quieter hardware or with independently rebuilt wheels before acting on it.",
                "",
            ]
    if summary.get("agent_summary") or summary.get("summary"):
        lines += [f"**Investigator summary:** {summary.get('agent_summary') or summary.get('summary')}", ""]

    explored = [e for e in ledger if e["purpose"] == "explore"]
    lines += [
        "## Experiments",
        "",
        "| # | purpose | workload (changed from defaults) | verdict | effect | hypothesis |",
    ]
    lines += ["|---|---|---|---|---|---|"]
    for e in ledger:
        r = e["result"]
        note = (e.get("note") or "").replace("|", "/")
        lines.append(
            f"| {e['index']} | {e['purpose']} | {_changed(target, e['spec'])} | {r['verdict']} "
            f"| {_pct(r.get('effect'))} | {note} |"
        )
    ruled_out = [e for e in explored if e["result"]["verdict"] in ("no_change", "improvement")]
    lines += [
        "",
        f"{len(explored)} exploratory workloads, {len(ruled_out)} without a regression; "
        f"{len(ledger)} measurements in total.",
        "",
        "## Provenance",
        "",
        f"- Baseline build: `{labels.get('baseline')}`; candidate build: `{labels.get('candidate')}`",
        f"- Wheel SHA-256: {', '.join(f'{k} `{v[:12]}`' for k, v in session.get('wheel_sha256', {}).items())}",
        f"- Strategy: {config['strategy']}; budget {config['budget']} measurements",
        f"- Regression threshold: at least {config.get('min_effect', 0.05):.0%} slower, p < 0.05, "
        "confidence interval above zero",
        f"- Ledger: `{directory / 'ledger.jsonl'}`",
        "",
        "Measured on one machine; effects below a few percent are within build-to-build layout noise.",
    ]
    return "\n".join(lines) + "\n"
