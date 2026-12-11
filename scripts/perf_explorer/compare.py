"""perf-explore compare: is a candidate build slower or bigger than a baseline on the request workloads?

Both builds run every workload traced, with the writer's per-trace encoding, interleaved in a new
random order each round in one benchmark session, so drift in the machine falls evenly on both.
Traced time per request is compared with the comparison oracle's statistics (median ratio, bootstrap
interval, Mann-Whitney p): a workload is slower when it grows by at least 5%, p < 0.05 and the
interval is above zero. Data volume is compared exactly, overall and per span kind. Only the traced
condition runs, so compare takes about two thirds of the time a two-build breakdown would; for the
breakdown into span work, encoding and memory, run perf-explore costs on each build.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import statistics
from typing import Any
from typing import Optional
from typing import Sequence

from . import costs
from . import workloads
from .session import Session


COMPARES_DIR = Path(".perf-explorer") / "compares"
TRACED = costs.CONDITIONS["put"]


def _side(point: dict[str, Any], requests: int) -> dict[str, Any]:
    volume = point["volume"] or {}
    return {
        "traced_seconds": statistics.median(point["process_means"]) / requests,
        "process_means_put": point["process_means"],
        "spans": volume.get("spans_per_op", 0) / requests,
        "wire_bytes": volume.get("payload_bytes_per_op", 0) / requests,
        "span_size_bytes": (volume.get("span_size_bytes_per_op") or 0) / requests,
        "span_kinds": volume.get("span_kinds", {}),
    }


def kind_changes(base: dict[str, Any], cand: dict[str, Any], requests: int) -> list[dict[str, Any]]:
    """Span kinds whose count or span size changed, largest change in bytes first."""
    out = []
    for kind in sorted(set(base["span_kinds"]) | set(cand["span_kinds"])):
        b, c = base["span_kinds"].get(kind), cand["span_kinds"].get(kind)
        b_count = b["spans_per_op"] / requests if b else 0
        c_count = c["spans_per_op"] / requests if c else 0
        b_bytes, c_bytes = (b["bytes_per_span"] if b else 0), (c["bytes_per_span"] if c else 0)
        delta = c_count * c_bytes - b_count * b_bytes
        if b_count != c_count or abs(c_bytes - b_bytes) > 0.005 * max(b_bytes, 1):
            out.append(
                {"kind": kind, "count": [b_count, c_count], "bytes_per_span": [b_bytes, c_bytes], "delta": delta}
            )
    return sorted(out, key=lambda k: -abs(k["delta"]))


def run(
    root: Path,
    baseline: str,
    candidate: str,
    selected: Optional[Sequence[workloads.Workload]] = None,
    rounds: int = 10,
    name: Optional[str] = None,
    progress: Any = None,
) -> dict[str, Any]:
    root = root.resolve()
    selected = list(selected or workloads.WORKLOADS)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = name or f"{baseline}-vs-{candidate}-{stamp}"
    directory = root / COMPARES_DIR / name
    directory.mkdir(parents=True, exist_ok=True)
    if progress:
        progress(f"comparing {baseline} and {candidate} on {len(selected)} workloads, {rounds} rounds")
    with Session(root, [baseline, candidate]) as session:
        measured = session.sweep([dict(w.spec, **TRACED) for w in selected], rounds=rounds)
        provenance = session.describe()
    results = []
    for w, m in zip(selected, measured):
        requests = workloads.validate("request", w.spec)[0]["requests"]
        base, cand = _side(m["baseline"], requests), _side(m["candidate"], requests)
        results.append(
            {
                "workload": w.name,
                "description": w.description,
                "spec": w.spec,
                "baseline": base,
                "candidate": cand,
                "comparison": costs.compare_sides(base, cand),
                "span_kind_changes": kind_changes(base, cand, requests),
            }
        )
    output = {
        "compare": name,
        "labels": {"baseline": baseline, "candidate": candidate},
        "rounds": rounds,
        "results": results,
        "provenance": provenance,
    }
    (directory / "compare.json").write_text(json.dumps(output, indent=2, default=str) + "\n")
    (directory / "report.md").write_text(render(output))
    output["report"] = str(directory / "report.md")
    return output


def _pct(v: float) -> str:
    return f"{v * 100:+.1f}%"


def render(output: dict[str, Any]) -> str:
    labels, results = output["labels"], output["results"]
    slower = [r["workload"] for r in results if r["comparison"]["verdict"] == "slower"]
    bigger = [r["workload"] for r in results if r["comparison"]["volume_verdict"] == "bigger"]
    lines = [
        f"# Comparison: `{labels['baseline']}` → `{labels['candidate']}`",
        "",
        f"{len(results)} request workloads, traced with the writer's per-trace encoding, {output['rounds']} rounds, "
        "both builds interleaved. Times and bytes are per request.",
        "",
        ("**Slower:** " + ", ".join(slower) if slower else "**No workload is slower** at the 5% threshold")
        + ("; **bigger:** " + ", ".join(bigger) if bigger else "; data volume is unchanged")
        + ".",
        "",
        "| workload | baseline, µs | candidate, µs | change (95% CI) | verdict | wire bytes, baseline → candidate |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        b, c, cmp = r["baseline"], r["candidate"], r["comparison"]
        lo, hi = cmp["ci95"]
        wire = f"{b['wire_bytes']:,.0f} → {c['wire_bytes']:,.0f}"
        if cmp["volume_verdict"] != "same":
            wire += f" ({_pct(cmp['volume_change'])})"
        lines.append(
            f"| {r['workload']} | {b['traced_seconds'] * 1e6:,.0f} | {c['traced_seconds'] * 1e6:,.0f} "
            f"| {_pct(cmp['effect'])} ({_pct(lo)} to {_pct(hi)}) | {cmp['verdict']} | {wire} |"
        )
    changed = [r for r in results if r["span_kind_changes"]]
    lines += ["", "## Span kinds whose bytes changed", ""]
    if not changed:
        lines += ["None: every span kind has the same count and span size on both builds.", ""]
    for r in changed:
        lines += [
            f"### {r['workload']}",
            "",
            "| span kind | per request | span size, B | change, B per request |",
            "|---|---|---|---|",
        ]
        for k in r["span_kind_changes"][:8]:
            (bc, cc), (bb, cb) = k["count"], k["bytes_per_span"]
            lines.append(f"| `{k['kind']}` | {bc:g} → {cc:g} | {bb:,.0f} → {cb:,.0f} | {k['delta']:+,.0f} |")
        lines.append("")
    lines += [
        "## How to read this",
        "",
        "- Times include the application's own work: both builds run the same app, so the difference is the "
        "tracer's. `perf-explore costs` on one build splits its time into span work and encoding.",
        "- Slower or faster needs a change of at least 5% with p < 0.05 and a 95% interval that excludes zero; "
        "smaller differences are within build-to-build noise on one machine.",
        "- Wire bytes are one batched v0.5 payload, compared exactly (within 0.5%, for random IDs and timestamps). "
        "Span size is each span encoded alone in v0.4, so strings it shares with other spans count on every span.",
        "",
    ]
    p = output["provenance"]
    heads = p["heads"]
    lines += [
        f"Builds: `{labels['baseline']}` {(heads.get('baseline') or '')[:12]}, "
        f"`{labels['candidate']}` {(heads.get('candidate') or '')[:12]}.",
        "",
    ]
    return "\n".join(lines)


def summarize(root: Path, output: dict[str, Any]) -> str:
    """A few lines for the terminal; the full report is in the file."""
    labels, results = output["labels"], output["results"]
    width = max(len(r["workload"]) for r in results)
    lines = [f"{labels['baseline']} → {labels['candidate']}, traced time and wire bytes per request:"]
    for r in results:
        cmp = r["comparison"]
        flag = {"slower": "  SLOWER", "faster": "  faster"}.get(cmp["verdict"], "")
        size = "" if cmp["volume_verdict"] == "same" else f"  bytes {_pct(cmp['volume_change'])}"
        lines.append(f"  {r['workload']:{width}s}  {_pct(cmp['effect']):>7s}{flag}{size}")
    slower = [r["workload"] for r in results if r["comparison"]["verdict"] == "slower"]
    bigger = [r["workload"] for r in results if r["comparison"]["volume_verdict"] == "bigger"]
    lines.append(
        ("Slower: " + ", ".join(slower) if slower else "No workload slower (5% threshold)")
        + ("; bigger: " + ", ".join(bigger) if bigger else "; data volume unchanged")
        + "."
    )
    lines.append(f"Report: {costs.relative_report(root, output)}")
    return "\n".join(lines) + "\n"
