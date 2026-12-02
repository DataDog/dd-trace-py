"""perf-explore costs: the tracer's cost on ten realistic request workloads, broken down.

Every workload (workloads.WORKLOADS) runs under three conditions on each build, all interleaved in a
new random order each round in one benchmark session:

  off   the app untraced: the application's own work;
  none  traced, without the writer's encoding;
  put   traced, with each finished trace encoded as the writer does on the request thread.

Per request, the tracer's time is put - off, split into span work (none - off) and encoding
(put - none), each with a 95% interval from a paired bootstrap over rounds (every round measures
every condition once, so rounds are resampled together). Memory is what a request's finished spans
hold until the trace is flushed; data volume is exact, split by span kind and tag. With two builds,
the traced time (put) is compared with the same statistics as the comparison oracle, and data volume
exactly.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import random
import statistics
from typing import Any
from typing import Optional
from typing import Sequence

from . import stats
from . import workloads
from .session import Session


COSTS_DIR = Path(".perf-explorer") / "costs"
CONDITIONS: dict[str, dict[str, Any]] = {
    "off": {"tracing": False},
    "none": {"tracing": True, "writer_encoding": "none"},
    "put": {"tracing": True, "writer_encoding": "put"},
}
BOOTSTRAP = 2000
MIN_EFFECT = 0.05
ALPHA = 0.05
# Volume differences below this share are random IDs and timestamps, not a change.
VOLUME_TOLERANCE = 0.005


def plan(selected: Sequence[workloads.Workload]) -> list[dict[str, Any]]:
    return [
        {"workload": w.name, "condition": c, "spec": dict(w.spec, **settings)}
        for w in selected
        for c, settings in CONDITIONS.items()
    ]


def _interval(samples: list[float]) -> list[float]:
    s = sorted(samples)
    return [s[int(0.025 * (len(s) - 1))], s[int(0.975 * (len(s) - 1))]]


def analyze_side(points: dict[str, dict[str, Any]], requests: int, seed: int = 0) -> dict[str, Any]:
    """One workload on one build: points maps condition to that build's sweep result."""
    rounds = min(len(p["process_means"]) for p in points.values())

    def per_request(idx: list[int]) -> dict[str, float]:
        m = {c: statistics.median(points[c]["process_means"][i] for i in idx) for c in CONDITIONS}
        return {
            "tracer": (m["put"] - m["off"]) / requests,
            "span_work": (m["none"] - m["off"]) / requests,
            "encoding": (m["put"] - m["none"]) / requests,
            "app": m["off"] / requests,
        }

    everything = list(range(rounds))
    estimate = per_request(everything)
    rng = random.Random(seed)  # nosec B311 - bootstrap resampling, not security
    samples: dict[str, list[float]] = {k: [] for k in estimate}
    for _ in range(BOOTSTRAP):
        idx = [rng.randrange(rounds) for _ in everything]
        for k, v in per_request(idx).items():
            samples[k].append(v)
    time = {k: {"seconds": v, "ci95": _interval(samples[k])} for k, v in estimate.items()}

    memory = None
    held = points["none"].get("memory") or []
    if held:
        per = [(s["rss_bytes"], s["python_bytes"], s["operations"] * requests) for s in held]
        memory = {
            "rss_bytes": statistics.median(r / n for r, _, n in per),
            "python_bytes": statistics.median(p / n for _, p, n in per),
        }

    volume = points["put"]["volume"] or {}
    spans = volume.get("spans_per_op", 0)
    decoded = volume.get("decoded_bytes_per_op")
    if decoded is None and volume.get("analyzed_spans"):
        # Spans past the analysis cap: scale the analyzed spans' decoded size up to all of them.
        kinds = volume.get("span_kinds", {})
        analyzed_bytes = sum(k["bytes_per_span"] * k["spans_per_op"] for k in kinds.values())
        decoded = analyzed_bytes * spans / volume["analyzed_spans"]
    return {
        "rounds": rounds,
        "time": time,
        "memory": memory,
        "spans": spans / requests,
        "decoded_bytes": (decoded or 0) / requests,
        "wire_bytes": volume.get("payload_bytes_per_op", 0) / requests,
        "span_kinds": volume.get("span_kinds", {}),
        "process_means_put": points["put"]["process_means"],
    }


def compare_sides(base: dict[str, Any], cand: dict[str, Any]) -> dict[str, Any]:
    """Traced time (put) and data volume, candidate against baseline."""
    b, c = base["process_means_put"], cand["process_means_put"]
    effect = stats.median_ratio(b, c) - 1
    lo, hi = stats.bootstrap_ratio_ci(b, c)
    p = stats.mann_whitney_p(b, c)
    if p < ALPHA and lo > 1 and effect >= MIN_EFFECT:
        verdict = "slower"
    elif p < ALPHA and hi < 1 and -effect >= MIN_EFFECT:
        verdict = "faster"
    else:
        verdict = "no change"
    volume = cand["wire_bytes"] / base["wire_bytes"] - 1 if base["wire_bytes"] else 0.0
    return {
        "effect": effect,
        "ci95": [lo - 1, hi - 1],
        "p_value": p,
        "verdict": verdict,
        "volume_change": volume,
        "volume_verdict": "same" if abs(volume) < VOLUME_TOLERANCE else ("bigger" if volume > 0 else "smaller"),
    }


def run(
    root: Path,
    labels: list[str],
    selected: Optional[Sequence[workloads.Workload]] = None,
    rounds: int = 10,
    name: Optional[str] = None,
    agent_env_file: Optional[Path] = None,
    progress: Any = None,
) -> dict[str, Any]:
    root = root.resolve()
    selected = list(selected or workloads.WORKLOADS)
    points = plan(selected)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = name or f"{'-vs-'.join(labels)}-{stamp}"
    directory = root / COSTS_DIR / name
    directory.mkdir(parents=True, exist_ok=True)
    if progress:
        builds = " and ".join(labels)
        progress(f"measuring {len(selected)} workloads x {len(CONDITIONS)} conditions on {builds}, {rounds} rounds")
    with Session(root, labels) as session:
        measured = session.sweep([p["spec"] for p in points], rounds=rounds)
        provenance = session.describe()
    sides = list(provenance["labels"])
    results = []
    for w in selected:
        by_condition = {p["condition"]: m for p, m in zip(points, measured) if p["workload"] == w.name}
        requests = workloads.validate("request", w.spec)[0]["requests"]
        entry: dict[str, Any] = {"workload": w.name, "description": w.description, "spec": w.spec}
        for side in sides:
            entry[side] = analyze_side({c: by_condition[c][side] for c in CONDITIONS}, requests)
        if len(sides) == 2:
            entry["comparison"] = compare_sides(entry["baseline"], entry["candidate"])
        results.append(entry)

    if agent_env_file is not None:
        from . import calibrate

        for entry in results:
            if progress:
                progress(f"sending {entry['workload']} through a local Datadog Agent")
            cal = calibrate.calibrate(
                root, labels[0], entry["spec"], agent_env_file, name=f"{name}-{entry['workload']}"
            )
            requests = workloads.validate("request", entry["spec"])[0]["requests"]
            sent = cal["operations"] * requests
            entry["baseline"]["forwarded_bytes"] = cal["agent_forwarded"]["bytes_compressed"] / sent

    output = {
        "costs": name,
        "labels": dict(zip(sides, labels)),
        "rounds": rounds,
        "results": results,
        "provenance": provenance,
    }
    (directory / "costs.json").write_text(json.dumps(output, indent=2, default=str) + "\n")
    (directory / "report.md").write_text(render(output))
    output["report"] = str(directory / "report.md")
    return output


def _us(seconds: float) -> str:
    return f"{seconds * 1e6:,.0f}"


def _kb(n: Optional[float]) -> str:
    return "–" if n is None else f"{n / 1024:,.1f}"


def _ci(entry: dict[str, Any]) -> str:
    lo, hi = entry["ci95"]
    return f"{_us(entry['seconds'])} ({_us(lo)}–{_us(hi)})"


def _pct(v: float) -> str:
    return f"{v * 100:+.1f}%"


def render(output: dict[str, Any]) -> str:
    labels, results = output["labels"], output["results"]
    sides = list(labels)
    title = " vs ".join(f"`{labels[s]}`" for s in sides)
    lines = [
        f"# Tracer costs: {title}",
        "",
        f"{len(results)} request workloads (Flask with the flask, sqlite3 and redis integrations), "
        f"{output['rounds']} rounds per condition. All figures are per request.",
        "",
    ]
    for side in sides:
        if len(sides) == 2:
            lines += [f"## {side.capitalize()}: `{labels[side]}`", ""]
        forwarded = any("forwarded_bytes" in r[side] for r in results)
        lines += [
            "| workload | spans | tracer time, µs (95% CI) | span work, µs | encoding, µs | app, µs | memory, KB "
            "| decoded, KB | wire, KB |" + (" forwarded, KB |" if forwarded else ""),
            "|---|---|---|---|---|---|---|---|---|" + ("---|" if forwarded else ""),
        ]
        for r in results:
            s = r[side]
            t = s["time"]
            memory = _kb(s["memory"]["rss_bytes"]) if s["memory"] else "–"
            row = (
                f"| {r['workload']} | {s['spans']:,.0f} | {_ci(t['tracer'])} | {_us(t['span_work']['seconds'])} "
                f"| {_us(t['encoding']['seconds'])} | {_us(t['app']['seconds'])} | {memory} "
                f"| {_kb(s['decoded_bytes'])} | {_kb(s['wire_bytes'])} |"
            )
            if forwarded:
                row += f" {_kb(s.get('forwarded_bytes'))} |"
            lines.append(row)
        lines.append("")
    if len(sides) == 2:
        lines += [
            "## Candidate against baseline",
            "",
            "| workload | traced time | 95% CI | verdict | wire bytes |",
            "|---|---|---|---|---|",
        ]
        for r in results:
            c = r["comparison"]
            lo, hi = c["ci95"]
            volume = "same" if c["volume_verdict"] == "same" else _pct(c["volume_change"])
            lines.append(
                f"| {r['workload']} | {_pct(c['effect'])} | {_pct(lo)} to {_pct(hi)} | {c['verdict']} | {volume} |"
            )
        lines.append("")

    side = sides[-1]
    lines += [f"## Where the bytes go (`{labels[side]}`)", ""]
    for r in results:
        kinds = r[side]["span_kinds"]
        if not kinds:
            continue
        requests = workloads.validate("request", r["spec"])[0]["requests"]
        lines += [
            f"### {r['workload']}: {r['description']}",
            "",
            "| span kind | per request | decoded B/span | share | largest tags, B/span |",
            "|---|---|---|---|---|",
        ]
        for kind, k in list(kinds.items())[:8]:
            tags = ", ".join(f"`{t}` {v['bytes_per_span']:,.0f}" for t, v in list(k["tags"].items())[:3])
            lines.append(
                f"| `{kind}` | {k['spans_per_op'] / requests:g} | {k['bytes_per_span']:,.0f} "
                f"| {k['bytes_share'] * 100:.0f}% | {tags or '–'} |"
            )
        lines.append("")
    lines += [
        "## How to read this",
        "",
        "- Tracer time is traced (with the writer's per-trace encoding) minus untraced, per request, with a "
        "paired-bootstrap 95% interval. Span work is creating, tagging and processing spans; encoding is what the "
        "writer does on the request thread. Finalizing payloads on the writer's background thread is not included.",
        "- Memory is what a request's finished spans hold until their trace is flushed (process RSS, native "
        "allocations included).",
        "- Decoded is the spans' size encoded one at a time (v0.4); wire is one batched v0.5 payload, which shares "
        "repeated strings across the payload. Forwarded (with `--agent`) is what a local Datadog Agent sent on, "
        "compressed.",
        "- With two builds, a difference is reported when traced time changes by at least 5% with p < 0.05 and an "
        "interval that excludes zero; wire bytes are compared exactly.",
        "- One machine, one build each. The app's database and cache are in-process, so the tracer's share of a "
        "request is larger than it would be with network calls.",
        "",
    ]
    p = output["provenance"]
    lines.append("Builds: " + ", ".join(f"`{p['labels'][s]}` {(p['heads'].get(s) or '')[:12]}" for s in sides) + ".")
    lines.append("")
    return "\n".join(lines)


def summarize(root: Path, output: dict[str, Any]) -> str:
    """A few lines for the terminal; the full report is in the file."""
    labels, results = output["labels"], output["results"]
    sides = list(labels)
    width = max(len(r["workload"]) for r in results)
    if len(sides) == 1:
        lines = [
            f"Tracer cost per request on {labels['baseline']}:",
            f"  {'workload':{width}s}   tracer   (encoding)   memory   decoded    wire",
        ]
        for r in results:
            s = r["baseline"]
            t = s["time"]
            memory = f"{s['memory']['rss_bytes'] / 1024:5.0f} KB" if s["memory"] else "    –   "
            tracer_us, encoding_us = t["tracer"]["seconds"] * 1e6, t["encoding"]["seconds"] * 1e6
            lines.append(
                f"  {r['workload']:{width}s}  {tracer_us:6,.0f} µs ({encoding_us:5,.0f})"
                f"  {memory}  {s['decoded_bytes'] / 1024:5.1f} KB  {s['wire_bytes'] / 1024:5.1f} KB"
            )
    else:
        lines = [
            f"{labels['baseline']} → {labels['candidate']}, traced time and wire bytes per request:",
        ]
        for r in results:
            c = r["comparison"]
            flag = {"slower": "  SLOWER", "faster": "  faster"}.get(c["verdict"], "")
            size = "" if c["volume_verdict"] == "same" else f"  bytes {_pct(c['volume_change'])}"
            lines.append(f"  {r['workload']:{width}s}  {_pct(c['effect']):>7s}{flag}{size}")
        slower = [r["workload"] for r in results if r["comparison"]["verdict"] == "slower"]
        bigger = [r["workload"] for r in results if r["comparison"]["volume_verdict"] == "bigger"]
        lines.append(
            ("Slower: " + ", ".join(slower) if slower else "No workload slower (5% threshold)")
            + ("; bigger: " + ", ".join(bigger) if bigger else "; data volume unchanged")
            + "."
        )
    try:
        report = str(Path(output["report"]).resolve().relative_to(root.resolve()))
    except ValueError:
        report = output["report"]
    lines.append(f"Report: {report}")
    return "\n".join(lines) + "\n"
