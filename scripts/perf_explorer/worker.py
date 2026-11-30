"""Build and time one workload inside the benchmark container.

Runs under one side's virtualenv (baseline or candidate) with `python -I`, so it imports only that
environment's installed ddtrace and the standard library. It must stay self-contained: the
explorer's own modules are not importable here.

Modes:
  calibrate: print the loop count whose timed value takes at least --min-time seconds.
  run:       print one JSON object with --values timed values (seconds per loop) and process metadata.
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import gc
import json
import os
import platform
import random
import resource
import string
import sys
import time
from typing import Any
from typing import Callable
from typing import Optional


ALPHABET = string.ascii_lowercase + string.digits


def _random_string(rng: random.Random, length: int) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(length))


def _pool(rng: random.Random, size: int, length: int) -> list[str]:
    # Specs are validated to leave headroom, but never loop forever if that check is bypassed.
    if len(ALPHABET) ** length < size:
        raise ValueError(f"cannot draw {size} distinct strings of length {length}")
    seen: dict[str, None] = {}
    while len(seen) < size:
        seen.setdefault(_random_string(rng, length), None)
    return list(seen)


def _glob_for(value: str, rng: random.Random) -> str:
    # A leading * followed by the value's suffix still matches value, and makes every match attempt
    # start in the matcher's wildcard branch. A trailing * would be reached only by subjects that
    # already share the prefix, which random subjects almost never do.
    keep = max(1, len(value) // 2)
    return "*" + value[keep:]


def build_sampling(spec: dict[str, Any]) -> Callable[[], int]:
    from ddtrace._trace.sampling_rule import SamplingRule
    from ddtrace._trace.span import Span

    rng = random.Random(spec["seed"])  # nosec B311 - seeded workload, not security
    length = spec["name_length"]
    services = _pool(rng, spec["services"], length)
    names = _pool(rng, spec["names"], length)
    resources = _pool(rng, spec["resources"], length)
    tag_keys = _pool(rng, spec["span_tags"], 8)
    tag_values = _pool(rng, 16, 8)

    population_size = max(spec["services"], spec["names"], spec["resources"])
    population = []
    for i in range(population_size):
        span = Span(names[i % len(names)], service=services[i % len(services)], resource=resources[i % len(resources)])
        # Index-based, not hash-based: str hashes are randomized per process.
        for j, key in enumerate(tag_keys):
            span.set_tag(key, tag_values[(i + j) % len(tag_values)])
        population.append(span)

    def rule_for(template: Any, matching: bool) -> Any:
        pattern = spec["pattern"]
        use_glob = pattern == "glob" or (pattern == "mixed" and rng.random() < 0.5)
        service, name, res = template.service, template.name, template.resource
        if not matching:
            # Same shape as a real rule, but built from values no span carries.
            service, name, res = (_random_string(rng, length) + "x" for _ in range(3))
        tags = {}
        for key in tag_keys[: spec["rule_tags"]]:
            value = template.get_tag(key) if matching else "nomatch"
            tags[key] = _glob_for(value, rng) if use_glob else value
        if use_glob:
            service, name, res = (_glob_for(v, rng) for v in (service, name, res))
        return SamplingRule(sample_rate=1.0, service=service, name=name, resource=res, tags=tags or None)

    # The "hot" rule matches the most frequently drawn span (index 0); the others target random spans.
    others = [rule_for(population[rng.randrange(population_size)], True) for _ in range(spec["rules"] - 1)]
    position = spec["rule_position"]
    hot = rule_for(population[0], matching=position != "none")
    rules = [hot] + others if position == "first" else others + [hot]

    if spec["access"] == "cyclic":
        indices = [i % population_size for i in range(spec["stream"])]
    elif spec["access"] == "uniform":
        indices = [rng.randrange(population_size) for _ in range(spec["stream"])]
    else:
        weights = [1.0 / (rank + 1) ** spec["zipf_s"] for rank in range(population_size)]
        total = sum(weights)
        cdf, acc = [], 0.0
        for w in weights:
            acc += w / total
            cdf.append(acc)
        indices = [min(bisect.bisect_left(cdf, rng.random()), population_size - 1) for _ in range(spec["stream"])]
    stream = [population[i] for i in indices]

    def operation() -> int:
        matched = 0
        for span in stream:
            for rule in rules:
                if rule.matches(span):
                    matched += 1
                    break
        return matched

    return operation


def build_encoding(spec: dict[str, Any]) -> Callable[[], None]:
    from ddtrace._trace.span import Span
    from ddtrace.internal.encoding import MSGPACK_ENCODERS

    rng = random.Random(spec["seed"])  # nosec B311 - seeded workload, not security
    names = _pool(rng, spec["name_pool"], 16)
    resources = _pool(rng, spec["resource_pool"], 16)
    services = _pool(rng, spec["service_pool"], 16)
    tag_keys = _pool(rng, spec["tag_key_pool"], 16)
    value_pool = _pool(rng, spec["tag_value_pool"], spec["tag_value_length"]) if spec["tag_value_pool"] else None
    metric_keys = _pool(rng, max(spec["metrics_per_span"], 1), 12)

    traces = []
    for _ in range(spec["traces"]):
        trace: list[Any] = []
        for i in range(spec["spans_per_trace"]):
            parent_id = trace[0].span_id if i > 0 else None
            with Span(
                rng.choice(names), resource=rng.choice(resources), service=rng.choice(services), parent_id=parent_id
            ) as span:
                if i == 0 and spec["dd_origin"]:
                    span.context.dd_origin = "synthetics"
                if spec["tags_per_span"]:
                    keys = rng.sample(tag_keys, min(spec["tags_per_span"], len(tag_keys)))
                    if value_pool:
                        values = [rng.choice(value_pool) for _ in keys]
                    else:
                        values = [_random_string(rng, spec["tag_value_length"]) for _ in keys]
                    span.set_tags(dict(zip(keys, values)))
                if spec["metrics_per_span"]:
                    keys = metric_keys[: spec["metrics_per_span"]]
                    span.set_metrics({k: rng.randint(0, 2**16) for k in keys})
                for _ in range(spec["span_links"]):
                    span.set_link(trace_id=rng.getrandbits(64), span_id=rng.getrandbits(64))
                trace.append(span)
        traces.append(trace)

    # Twice the explorer's per-trace size limit, so a valid spec never overflows the buffer.
    encoder = MSGPACK_ENCODERS[spec["encoding"]](32 << 20, 32 << 20)

    def operation() -> None:
        for trace in traces:
            encoder.put(trace)
            encoder.encode()

    return operation


BUILDERS: dict[str, Callable[[dict[str, Any]], Callable[[], Any]]] = {
    "sampling": build_sampling,
    "encoding": build_encoding,
}


def _time(operation: Callable[[], Any], loops: int) -> float:
    start = time.perf_counter()
    for _ in range(loops):
        operation()
    return time.perf_counter() - start


def _uptime() -> Optional[float]:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except OSError:
        return None


def _seed_markers() -> dict[str, Any]:
    # Report the compiled-seed marker, so the driver can confirm which build this process ran.
    try:
        from ddtrace.internal import _encoding

        return {"ddtrace.internal._encoding": getattr(_encoding, "_PERF_SEED_MARKER", None)}
    except Exception as e:  # pragma: no cover - reported, not fatal
        return {"error": repr(e)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("calibrate", "run"))
    parser.add_argument("--target", required=True, choices=sorted(BUILDERS))
    parser.add_argument("--spec", required=True, help="path to the workload spec JSON")
    parser.add_argument("--loops", type=int, default=1)
    parser.add_argument("--values", type=int, default=3)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--min-time", type=float, default=0.05)
    args = parser.parse_args()

    started = time.perf_counter()
    with open(args.spec) as f:
        spec = json.load(f)
    operation = BUILDERS[args.target](spec)
    operation()  # first call outside timing: imports, caches, encoder buffers

    if args.mode == "calibrate":
        loops = 1
        while _time(operation, loops) < args.min_time and loops < 1 << 24:
            loops *= 2
        print(json.dumps({"loops": loops}))
        return

    gc.collect()
    for _ in range(args.warmups):
        _time(operation, args.loops)
    values = [_time(operation, args.loops) / args.loops for _ in range(args.values)]

    import ddtrace
    from ddtrace.version import __version__ as ddtrace_version

    print(
        json.dumps(
            {
                "values": values,
                "metadata": {
                    "date": datetime.datetime.now().isoformat(sep=" "),
                    "uptime": _uptime(),
                    "duration": time.perf_counter() - started,
                    "load_avg_1min": os.getloadavg()[0],
                    "mem_max_rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
                },
                "environment": {
                    "python_implementation": platform.python_implementation().lower(),
                    "python_version": platform.python_version(),
                    "platform": platform.platform(),
                    "executable": sys.executable,
                    "ddtrace_version": ddtrace_version,
                    "ddtrace_file": ddtrace.__file__,
                    "seed_markers": _seed_markers(),
                },
            }
        )
    )


if __name__ == "__main__":
    main()
