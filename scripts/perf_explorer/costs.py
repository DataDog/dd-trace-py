"""perf-explore costs: the tracer's cost on eight realistic request workloads, broken down, for one build.

Every workload (workloads.WORKLOADS) runs under three conditions, all interleaved in a new random
order each round in one benchmark session:

  off   the app untraced: the application's own work;
  none  traced, without the writer's encoding;
  put   traced, with each finished trace encoded as the writer does on the request thread.

Per request, the tracer's time is put - off, split into span work (none - off) and encoding
(put - none), each with a 95% interval from a paired bootstrap over rounds (every round measures
every condition once, so rounds are resampled together). Memory is what a request's finished spans
hold until the trace is flushed; data volume is exact, split by span kind and tag. Comparing two
builds is perf-explore compare (compare.py), which reuses compare_sides.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import random
import statistics
import time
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
    span_size = volume.get("span_size_bytes_per_op")
    if span_size is None and volume.get("analyzed_spans"):
        # Spans past the analysis cap: scale the analyzed spans' size up to all of them.
        kinds = volume.get("span_kinds", {})
        analyzed_bytes = sum(k["bytes_per_span"] * k["spans_per_op"] for k in kinds.values())
        span_size = analyzed_bytes * spans / volume["analyzed_spans"]
    return {
        "rounds": rounds,
        "time": time,
        "memory": memory,
        "spans": spans / requests,
        "span_size_bytes": (span_size or 0) / requests,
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
    label: str,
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
    name = name or f"{label}-{stamp}"
    directory = root / COSTS_DIR / name
    directory.mkdir(parents=True, exist_ok=True)
    if progress:
        progress(f"measuring {len(selected)} workloads x {len(CONDITIONS)} conditions on {label}, {rounds} rounds")
    with Session(root, [label]) as session:
        measured = session.sweep([p["spec"] for p in points], rounds=rounds)
        provenance = session.describe()
    results = []
    for w in selected:
        by_condition = {p["condition"]: m for p, m in zip(points, measured) if p["workload"] == w.name}
        requests = workloads.validate("request", w.spec)[0]["requests"]
        entry: dict[str, Any] = {"workload": w.name, "description": w.description, "spec": w.spec}
        entry["baseline"] = analyze_side({c: by_condition[c]["baseline"] for c in CONDITIONS}, requests)
        results.append(entry)

    if agent_env_file is not None:
        from . import build
        from . import calibrate
        from . import ingestion

        # Each workload gets an environment of its own, so Datadog's usage metrics can say what it
        # ingested for that workload alone.
        image = build.ensure_image(root)
        run_tag = f"perf-explorer-cal-{int(time.time())}"
        start = int(time.time()) - 60
        scopes = {}
        for entry in results:
            if progress:
                progress(f"sending {entry['workload']} through a local Datadog Agent")
            tag = f"{run_tag}-{entry['workload']}"
            cal = calibrate.calibrate(
                root, label, entry["spec"], agent_env_file, name=f"{name}-{entry['workload']}", image=image, env_tag=tag
            )
            requests = workloads.validate("request", entry["spec"])[0]["requests"]
            sent = cal["operations"] * requests
            entry["baseline"]["forwarded_bytes"] = cal["agent_forwarded"]["bytes_compressed"] / sent
            # The trailing *: an exact env scope misses the bytes of traces with a remote parent.
            scopes[entry["workload"]] = f"env:{tag}*"
        if progress:
            progress("waiting for Datadog's usage metrics to settle (usually 5 to 15 minutes)")
        settled = ingestion.wait_for_all(agent_env_file, image, list(scopes.values()), start, progress=progress)
        for entry in results:
            scope = scopes[entry["workload"]]
            totals = settled[scope]
            entry["baseline"]["ingestion_scope"] = scope
            if totals is not None:
                entry["baseline"]["ingested_bytes_per_span"] = totals["ingested_bytes"] / totals["ingested_spans"]

    output = {
        "costs": name,
        "labels": {"baseline": label},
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


def _bytes(n: Optional[float]) -> str:
    return "–" if n is None else f"{n:,.0f}"


def _ci(entry: dict[str, Any]) -> str:
    lo, hi = entry["ci95"]
    return f"{_us(entry['seconds'])} ({_us(lo)}–{_us(hi)})"


def _pct(v: float) -> str:
    return f"{v * 100:+.1f}%"


def render(output: dict[str, Any]) -> str:
    label, results = output["labels"]["baseline"], output["results"]
    forwarded = any("forwarded_bytes" in r["baseline"] for r in results)
    lines = [
        f"# Tracer costs: `{label}`",
        "",
        f"{len(results)} request workloads (Flask with the flask, sqlite3 and redis integrations), "
        f"{output['rounds']} rounds per condition.",
        "",
    ]
    lines += cost_per_span(results)
    lines += tags_per_span_kind(results)
    lines += [
        "## Cost per request",
        "",
        "| workload | spans | tracer time, µs (95% CI) | span work, µs | encoding, µs | app, µs | memory, KB "
        "| span size, KB | wire, KB |" + (" forwarded, KB |" if forwarded else ""),
        "|---|---|---|---|---|---|---|---|---|" + ("---|" if forwarded else ""),
    ]
    for r in results:
        s = r["baseline"]
        t = s["time"]
        memory = _kb(s["memory"]["rss_bytes"]) if s["memory"] else "–"
        row = (
            f"| {r['workload']} | {s['spans']:,.0f} | {_ci(t['tracer'])} | {_us(t['span_work']['seconds'])} "
            f"| {_us(t['encoding']['seconds'])} | {_us(t['app']['seconds'])} | {memory} "
            f"| {_kb(s['span_size_bytes'])} | {_kb(s['wire_bytes'])} |"
        )
        if forwarded:
            row += f" {_kb(s.get('forwarded_bytes'))} |"
        lines.append(row)
    lines += ["", "## Bytes by span kind", ""]
    lines += bytes_by_kind(results, "baseline")
    lines += [
        "## How to read this",
        "",
        "- Tracer time is traced (with the writer's per-trace encoding) minus untraced, per request, with a "
        "paired-bootstrap 95% interval. Span work is creating, tagging and processing spans; encoding is what the "
        "writer does on the request thread. Finalizing payloads on the writer's background thread is not included.",
        "- Memory is what a request's finished spans hold until their trace is flushed (process RSS, native "
        "allocations included).",
        "- Span size is each span encoded alone (v0.4), so strings shared with other spans count on every span; wire "
        "is one batched v0.5 payload, which shares "
        "repeated strings across the payload. Forwarded (with `--agent`) is what a local Datadog Agent sent on, "
        "compressed.",
        "- One machine, one build. The app's database and cache are in-process, so the tracer's share of a "
        "request is larger than it would be with network calls.",
        "",
    ]
    p = output["provenance"]
    lines += [f"Build: `{label}` {(p['heads'].get('baseline') or '')[:12]}.", ""]
    return "\n".join(lines)


def cost_per_span(results: list[dict[str, Any]]) -> list[str]:
    """Per workload, its costs divided by its spans: time and memory are averages over the request's spans."""
    ingested = any("ingestion_scope" in r["baseline"] for r in results)
    lines = [
        "## Cost per span",
        "",
        "| workload | spans per request | tracer time, µs/span (95% CI) | span work, µs | encoding, µs "
        "| memory, B/span (RSS / Python) | span size, B/span | wire, B/span |"
        + (" ingested, B/span |" if ingested else ""),
        "|---|---|---|---|---|---|---|---|" + ("---|" if ingested else ""),
    ]
    for r in results:
        s = r["baseline"]
        n = s["spans"] or 1
        t = s["time"]
        lo, hi = t["tracer"]["ci95"]
        memory = f"{s['memory']['rss_bytes'] / n:,.0f} / {s['memory']['python_bytes'] / n:,.0f}" if s["memory"] else "–"
        lines.append(
            f"| {r['workload']} | {s['spans']:,.0f} | {t['tracer']['seconds'] / n * 1e6:,.1f} "
            f"({lo / n * 1e6:,.1f}–{hi / n * 1e6:,.1f}) | {t['span_work']['seconds'] / n * 1e6:,.1f} "
            f"| {t['encoding']['seconds'] / n * 1e6:,.1f} | {memory} | {s['span_size_bytes'] / n:,.0f} "
            f"| {s['wire_bytes'] / n:,.0f} |" + (f" {_bytes(s.get('ingested_bytes_per_span'))} |" if ingested else "")
        )
    lines += [
        "",
        "Time and memory per span are the workload's totals divided by its spans, so they average over every "
        "span kind in the request. Bytes per span kind are exact: see the next table.",
    ]
    if ingested:
        lines.append(
            "Ingested (with `--agent`) is what Datadog's usage metrics counted for the workload's spans "
            "(ingested bytes over ingested spans); – means they had not settled in time."
        )
    lines.append("")
    return lines


def tags_per_span_kind(results: list[dict[str, Any]], kinds: int = 3, tags: int = 6) -> list[str]:
    """Per workload, the largest span kinds, each with its largest tags and their value lengths."""
    lines = [
        "## Tags per span kind",
        "",
        f"The {kinds} span kinds with the most bytes in each workload; every span kind and tag is in costs.json.",
        "",
    ]
    for r in results:
        span_kinds = r["baseline"]["span_kinds"]
        if not span_kinds:
            continue
        lines += [
            f"### {r['workload']}: {r['description']}",
            "",
            "| span kind | tag | on % of spans | B/span | value length (median / max) |",
            "|---|---|---|---|---|",
        ]
        for kind, k in list(span_kinds.items())[:kinds]:
            fields = k.get("fields_per_span") or {}
            if fields:
                parts = ", ".join(f"{f} {v:,.0f}" for f, v in fields.items())
                lines.append(f"| `{kind}` | all fields: {k['bytes_per_span']:,.0f} B ({parts}) | | | |")
            for tag, info in list(k["tags"].items())[:tags]:
                lines.append(
                    f"| `{kind}` | `{tag}` | {info.get('on_share', 1) * 100:.0f}% | {info['bytes_per_span']:,.0f} "
                    f"| {info.get('value_length_median', '–')} / {info.get('value_length_max', '–')} |"
                )
        lines.append("")
    return lines


def bytes_by_kind(results: list[dict[str, Any]], side: str) -> list[str]:
    """Per workload, the bytes of each span kind and its largest tags."""
    lines = []
    for r in results:
        kinds = r[side]["span_kinds"]
        if not kinds:
            continue
        requests = workloads.validate("request", r["spec"])[0]["requests"]
        lines += [
            f"### {r['workload']}: {r['description']}",
            "",
            "| span kind | per request | span size, B | share | largest tags, B/span |",
            "|---|---|---|---|---|",
        ]
        for kind, k in list(kinds.items())[:8]:
            tags = ", ".join(f"`{t}` {v['bytes_per_span']:,.0f}" for t, v in list(k["tags"].items())[:3])
            lines.append(
                f"| `{kind}` | {k['spans_per_op'] / requests:g} | {k['bytes_per_span']:,.0f} "
                f"| {k['bytes_share'] * 100:.0f}% | {tags or '–'} |"
            )
        lines.append("")
    return lines


def relative_report(root: Path, output: dict[str, Any]) -> str:
    try:
        return str(Path(output["report"]).resolve().relative_to(root.resolve()))
    except ValueError:
        return str(output["report"])


def summarize(root: Path, output: dict[str, Any]) -> str:
    """A few lines for the terminal; the full report is in the file."""
    label, results = output["labels"]["baseline"], output["results"]
    width = max(len(r["workload"]) for r in results)
    lines = [
        f"Tracer cost per request (and per span) on {label}:",
        f"  {'workload':{width}s}   tracer   (encoding)   per span   memory   span size    wire",
    ]
    for r in results:
        s = r["baseline"]
        t = s["time"]
        memory = f"{s['memory']['rss_bytes'] / 1024:5.0f} KB" if s["memory"] else "    –   "
        tracer_us, encoding_us = t["tracer"]["seconds"] * 1e6, t["encoding"]["seconds"] * 1e6
        per_span = tracer_us / (s["spans"] or 1)
        lines.append(
            f"  {r['workload']:{width}s}  {tracer_us:6,.0f} µs ({encoding_us:5,.0f})  {per_span:5,.1f} µs"
            f"  {memory}  {s['span_size_bytes'] / 1024:7.1f} KB  {s['wire_bytes'] / 1024:5.1f} KB"
        )
    lines.append(f"Report: {relative_report(root, output)}")
    return "\n".join(lines) + "\n"
