"""Build and measure one request workload inside the benchmark container.

Runs under one build's virtualenv with `python -I`, so it imports only that environment's ddtrace,
the standard library and the request workloads' pinned requirements. It must stay self-contained:
the explorer's own modules are not importable here, except the sample app, loaded by path.

Modes:
  calibrate: print the loop count whose timed value takes at least --min-time seconds.
  run:       print one JSON object with --values timed values (seconds per loop) and process metadata.
  volume:    print the data volume the workload's spans would send, measured once, untimed.
  memory:    print the memory held by --repeat operations' finished traces (RSS, native allocations
             included, and Python allocations from tracemalloc).
  send:      run --repeat operations with tracing sending to the agent at DD_TRACE_AGENT_URL, flush,
             and print the volume of exactly the traces sent (Agent calibration).
"""

from __future__ import annotations

import argparse
import datetime
import gc
import json
import os
import platform
import random
import resource
import sys
import time
from typing import Any
from typing import Callable
from typing import Optional


# Spans analyzed one by one for the per-span breakdown; payload totals always cover every span.
MAX_ANALYZED_SPANS = 5000
MAX_SPAN_KINDS = 20
MAX_TAGS_PER_KIND = 12
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apps", "flask_db.py")
# The app runs with tracing enabled; keep everything else off so no background products or network
# calls run during timing.
ENVIRONMENT = {
    "DD_SERVICE": "perf-explorer-app",
    "DD_ENV": "perf-explorer",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
    "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    "DD_TRACE_STARTUP_LOGS": "false",
    "DD_RUNTIME_METRICS_ENABLED": "false",
}
# Distinct incoming trace contexts for distributed requests, cycled through like the routes.
DISTRIBUTED_CONTEXTS = 64


def distributed_headers(seed: int, count: int = DISTRIBUTED_CONTEXTS) -> list[dict[str, str]]:
    """Datadog and W3C headers for the same incoming context, as a Datadog SDK sends them, plus baggage.

    Both formats carry the same 128-bit trace ID and parent ID, so the tracer merges them instead of
    treating them as conflicting contexts. Each request gets different IDs from a seeded pool.
    """
    rng = random.Random(seed)  # nosec B311 - workload generation, not security
    out = []
    for _ in range(count):
        high, low, parent = rng.getrandbits(32) << 32, rng.getrandbits(63) | 1, rng.getrandbits(63) | 1
        out.append(
            {
                "x-datadog-trace-id": str(low),
                "x-datadog-parent-id": str(parent),
                "x-datadog-sampling-priority": "1",
                "x-datadog-tags": f"_dd.p.dm=-0,_dd.p.tid={high:016x}",
                "traceparent": f"00-{high:016x}{low:016x}-{parent:016x}-01",
                "tracestate": "dd=s:1;t.dm:-0,congo=t61rcWkgMzE",
                "baggage": "user.id=12345,session.id=abcdef,feature.flag=on",
            }
        )
    return out


class Workload:
    """A timed operation, plus a way to capture the traces one operation produces (untimed)."""

    def __init__(self, operation: Callable[[], Any], encoding: str, collect: Callable[[], list[list[Any]]]) -> None:
        self.operation = operation
        self.encoding = encoding
        self.collect = collect

    def __call__(self) -> Any:
        return self.operation()


def sampling_rules(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Glob rules that all keep their traces, so they cost matching time but change no volume."""
    if spec["sampling_rule_kind"] == "tags":
        return [
            {"service": "perf-explorer-*", "tags": {f"custom.{i}": f"{chr(97 + i)}*"}, "sample_rate": 1.0}
            for i in range(spec["sampling_rules"])
        ]
    return [{"resource": f"GET /r{d}*", "sample_rate": 1.0} for d in range(1, spec["sampling_rules"] + 1)]


def _load_app(spec: dict[str, Any], on_request: Optional[Callable[[int], None]]) -> tuple[Any, Any]:
    import importlib.util

    loader = importlib.util.spec_from_file_location("perf_explorer_app", APP)
    if loader is None or loader.loader is None:
        raise RuntimeError(f"cannot load the sample app from {APP}")
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    return module, module.create_app(spec, on_request).test_client()


def _requests(spec: dict[str, Any], module: Any, client: Any) -> Callable[[], None]:
    # Built before timing, so generating the headers is not part of a request's cost.
    contexts = distributed_headers(spec["seed"]) if spec["distributed"] else [{}]
    counter = [0]

    def run() -> None:
        for _ in range(spec["requests"]):
            n = counter[0]
            # Routes and contexts cycle across operations, so all of them are visited over a run.
            # Closing the response finishes the request span, which completes the trace.
            client.get(module.route(spec, n), headers=contexts[n % len(contexts)]).close()
            counter[0] += 1

    return run


def build_request(spec: dict[str, Any], send: bool = False) -> Workload:
    """Traced Flask requests (see apps/flask_db.py), or, with tracing false, the same requests untraced.

    The tracer's writer is replaced by a capturing writer, so finished traces arrive after the whole
    processor chain (sampling, trace tags, service names), exactly where the real writer gets them.
    It then does the encoding work writer_encoding asks for: put encodes the trace into a buffer, as
    the writer's write() does on the request thread; put_flush also finalizes the payload, as its
    background thread does. A full buffer is replaced rather than flushed, so put never pays for
    encode(). Nothing is sent. With send=True (Agent calibration) it captures each trace and passes
    it to the real writer, which sends it.
    """
    for key, value in ENVIRONMENT.items():
        os.environ.setdefault(key, value)

    if not spec["tracing"]:
        # ddtrace is never imported or patched: the application's own cost.
        module, client = _load_app(spec, None)
        return Workload(_requests(spec, module, client), spec["encoding"], collect=lambda: [])

    if spec["sampling_rules"]:
        # Read when ddtrace is imported, so set it first.
        os.environ["DD_TRACE_SAMPLING_RULES"] = json.dumps(sampling_rules(spec))

    from ddtrace import patch

    patch(flask=True, sqlite3=True, redis=True)
    from ddtrace.internal._encoding import BufferFull
    from ddtrace.internal.encoding import MSGPACK_ENCODERS
    from ddtrace.trace import tracer

    captured: list[list[Any]] = []
    capturing = [False]
    mode = "none" if send else spec["writer_encoding"]
    encoder_cls = MSGPACK_ENCODERS[spec["encoding"]]
    buffer_size = 8 << 20
    encoder = [encoder_cls(buffer_size, buffer_size)]

    aggregator = tracer._span_aggregator
    real_writer = aggregator.writer

    class CaptureWriter:
        """Stands in for the tracer's writer: receives every finished trace after all processors."""

        def write(self, spans: Optional[list[Any]] = None) -> None:
            if not spans:
                return
            trace = list(spans)
            if capturing[0]:
                captured.append(trace)
            if mode != "none":
                try:
                    encoder[0].put(trace)
                except BufferFull:
                    encoder[0] = encoder_cls(buffer_size, buffer_size)
                    encoder[0].put(trace)
            # Only the workload's own traces are sent, not the app's setup queries.
            if send and capturing[0]:
                real_writer.write(trace)

        def flush_queue(self, *args: Any, **kwargs: Any) -> None:
            if send:
                real_writer.flush_queue(*args, **kwargs)

        def stop(self, timeout: Optional[float] = None) -> None:
            if send:
                real_writer.stop(timeout)

        def recreate(self, *args: Any, **kwargs: Any) -> CaptureWriter:
            return self

        def __getattr__(self, name: str) -> Any:
            return getattr(real_writer, name)

    # Duck-typed: the aggregator only calls write, flush_queue, stop and recreate on its writer.
    aggregator.writer = CaptureWriter()  # type: ignore[assignment]
    tag_value = "v" * spec["custom_tag_length"]

    def on_request(n: int) -> None:
        root = tracer.current_root_span()
        if root is not None:
            for i in range(spec["custom_tags"]):
                # Values start with a different letter per key, so tag rules each match one key.
                root.set_tag(f"custom.{i}", chr(97 + i % 26) + tag_value[1:])
            for i in range(spec["span_links"]):
                root.set_link(trace_id=(n << 8) + i + 1, span_id=(n << 4) + i + 1)
        for i in range(spec["manual_spans"]):
            with tracer.trace("job.step", resource=f"step {i % 20}"):
                pass

    module, client = _load_app(spec, on_request)
    requests = _requests(spec, module, client)

    def operation() -> None:
        requests()
        if mode == "put_flush":
            encoder[0].encode()

    def collect() -> list[list[Any]]:
        captured.clear()
        capturing[0] = True
        try:
            operation()
        finally:
            capturing[0] = False
        return list(captured)

    return Workload(operation, spec["encoding"], collect=collect)


def _rss_bytes() -> int:
    """Current resident set size, which includes native (Rust and C) allocations."""
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def measure_memory(spec: dict[str, Any], repeat: int) -> dict[str, Any]:
    """Memory held by repeat operations' finished traces, kept alive as a trace's spans are until its
    root span finishes.

    RSS and Python allocations are measured in separate passes: tracemalloc's own bookkeeping grows
    with every tracked allocation, so RSS read while it runs would count that bookkeeping too.
    """
    import tracemalloc

    workload = build_request(dict(spec, writer_encoding="none"))
    workload.collect()  # warm up: imports, caches, first-request allocations
    gc.collect()
    rss_before = _rss_bytes()
    held = [t for _ in range(repeat) for t in workload.collect()]
    gc.collect()
    rss_after = _rss_bytes()
    spans = sum(len(trace) for trace in held)
    del held
    gc.collect()

    tracemalloc.start()
    python_before = tracemalloc.get_traced_memory()[0]
    held = [t for _ in range(repeat) for t in workload.collect()]
    gc.collect()
    python_after = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    del held
    return {
        "spans": spans,
        "operations": repeat,
        "rss_bytes": rss_after - rss_before,
        "python_bytes": python_after - python_before,
    }


def _time(operation: Callable[[], Any], loops: int) -> float:
    start = time.perf_counter()
    for _ in range(loops):
        operation()
    return time.perf_counter() - start


def _payload_bytes(encoded: Any) -> int:
    """Total bytes from encode(): a list of (payload, count) pairs, one pair, or raw bytes."""
    if encoded is None:
        return 0
    if isinstance(encoded, (bytes, bytearray)):
        return len(encoded)
    if isinstance(encoded, tuple):
        return len(encoded[0]) if encoded[0] is not None else 0
    return sum(_payload_bytes(item) for item in encoded)


def _msgpack_size(value: Any) -> int:
    """Bytes msgpack uses for one string or number, header included."""
    if isinstance(value, str):
        n = len(value.encode("utf-8", "surrogatepass"))
        return n + (1 if n < 32 else 2 if n < 256 else 3 if n < 65536 else 5)
    if isinstance(value, bool):
        return 1
    if isinstance(value, int):
        m = value if value >= 0 else -value - 1
        if value >= 0 and value < 128 or value < 0 and m < 32:
            return 1
        return 2 if m < 256 else 3 if m < 65536 else 5 if m < 1 << 32 else 9
    return 9  # float64


def _attributes(span: Any) -> dict[str, Any]:
    getter = getattr(span, "_get_attributes", None)
    if getter is not None:
        return dict(getter())
    attrs: dict[str, Any] = {}
    for name in ("get_tags", "get_metrics"):
        if hasattr(span, name):
            attrs.update(getattr(span, name)())
    return attrs


def _share(parts: dict[str, int], total: int, top: Optional[int] = None) -> dict[str, float]:
    ranked = sorted(parts.items(), key=lambda kv: -kv[1])
    if top is not None:
        ranked = ranked[:top]
    return {k: round(v / total, 4) if total else 0.0 for k, v in ranked}


def measure_volume(traces: list[list[Any]], encoding: str) -> dict[str, Any]:
    """The bytes these traces would send, with a breakdown by field, span kind and tag.

    payload_bytes_per_op encodes all the traces as one payload in the workload's encoding, as the
    writer batches them. The breakdown encodes up to MAX_ANALYZED_SPANS spans one at a time in v0.4
    (v0.5 shares strings across a payload, so a span has no size of its own there) and splits each
    span into tags, metrics, the strings in resource, name and service, and the rest: IDs,
    timestamps, type, error, span links and map headers. Span IDs and timestamps are random, so
    repeated measurements can differ by a few bytes.
    """
    from ddtrace.internal.encoding import MSGPACK_ENCODERS

    limit = 64 << 20
    encoder = MSGPACK_ENCODERS[encoding](limit, limit)
    spans = 0
    for trace in traces:
        encoder.put(trace)
        spans += len(trace)
    payload = _payload_bytes(encoder.encode()) if traces else 0

    single = MSGPACK_ENCODERS["v0.4"](limit, limit)
    analyzed = analyzed_bytes = 0
    parts = {"tags": 0, "metrics": 0, "resource": 0, "name": 0, "service": 0, "other": 0}
    by_kind = {"root": 0, "child": 0}
    kinds: dict[str, dict[str, Any]] = {}
    for trace in traces:
        for span in trace:
            if analyzed >= MAX_ANALYZED_SPANS:
                break
            single.put([span])
            # Two bytes of array headers: the payload's list of traces and the one-span trace.
            size = _payload_bytes(single.encode()) - 2
            attrs = _attributes(span)
            tags = metrics = 0
            for key, value in attrs.items():
                if isinstance(value, str):
                    tags += _msgpack_size(key) + _msgpack_size(value)
                else:
                    metrics += _msgpack_size(key) + _msgpack_size(value)
            # Each string field costs its map key plus its value.
            fields = {
                f: _msgpack_size(f) + _msgpack_size(getattr(span, f) or "") for f in ("resource", "name", "service")
            }
            other = max(size - tags - metrics - sum(fields.values()), 0)
            component = attrs.get("component") if isinstance(attrs.get("component"), str) else "-"
            kind = kinds.setdefault(
                span.name,
                {"component": component, "spans": 0, "child": 0, "bytes": 0, "max": 0,
                 "fields": dict.fromkeys(parts, 0), "tags": {}},
            )  # fmt: skip
            for target in (parts, kind["fields"]):
                target["tags"] += tags
                target["metrics"] += metrics
                target["other"] += other
                for f, cost in fields.items():
                    target[f] += cost
            kind["spans"] += 1
            kind["child"] += 1 if span.parent_id else 0
            kind["bytes"] += size
            kind["max"] = max(kind["max"], size)
            for key, value in attrs.items():
                if isinstance(value, str):
                    tag = kind["tags"].setdefault(key, {"spans": 0, "bytes": 0, "lengths": []})
                    tag["spans"] += 1
                    tag["bytes"] += _msgpack_size(key) + _msgpack_size(value)
                    tag["lengths"].append(len(value))
            by_kind["child" if span.parent_id else "root"] += size
            analyzed += 1
            analyzed_bytes += size

    span_kinds = {}
    for name, kind in sorted(kinds.items(), key=lambda kv: -kv[1]["bytes"])[:MAX_SPAN_KINDS]:
        n = kind["spans"]
        kind_tags = {}
        for key, tag in sorted(kind["tags"].items(), key=lambda kv: -kv[1]["bytes"])[:MAX_TAGS_PER_KIND]:
            lengths = sorted(tag["lengths"])
            kind_tags[key] = {
                "on_share": round(tag["spans"] / n, 3),
                "bytes_per_span": round(tag["bytes"] / n, 1),
                "value_length_median": lengths[len(lengths) // 2],
                "value_length_max": lengths[-1],
            }
        span_kinds[name] = {
            "component": kind["component"],
            "spans_per_op": n,
            "child_share": round(kind["child"] / n, 3),
            "bytes_per_span": round(kind["bytes"] / n, 1),
            "bytes_max": kind["max"],
            "bytes_share": round(kind["bytes"] / analyzed_bytes, 4) if analyzed_bytes else 0.0,
            "fields_per_span": {f: round(v / n, 1) for f, v in kind["fields"].items()},
            "tags": kind_tags,
        }
    return {
        "encoding": encoding,
        "spans_per_op": spans,
        "payload_bytes_per_op": payload,
        "bytes_per_span": round(payload / spans, 1) if spans else 0.0,
        "span_size_bytes_per_op": analyzed_bytes if analyzed == spans else None,
        "analyzed_spans": analyzed,
        "breakdown": _share(parts, analyzed_bytes),
        "by_kind": _share(by_kind, analyzed_bytes),
        "span_kinds": span_kinds,
    }


def _uptime() -> Optional[float]:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except OSError:
        return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("calibrate", "run", "volume", "memory", "send"))
    parser.add_argument("--target", default="request", choices=("request",))
    parser.add_argument("--spec", required=True, help="path to the workload spec JSON")
    parser.add_argument("--repeat", type=int, default=1, help="memory and send modes: operations to run")
    parser.add_argument("--loops", type=int, default=1)
    parser.add_argument("--values", type=int, default=3)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--min-time", type=float, default=0.05)
    args = parser.parse_args()

    started = time.perf_counter()
    with open(args.spec) as f:
        spec = json.load(f)

    if args.mode == "memory":
        print(json.dumps({"memory": measure_memory(spec, args.repeat)}))
        return
    if args.mode == "send":
        sent = build_request(spec, send=True)
        traces = [t for _ in range(args.repeat) for t in sent.collect()]
        from ddtrace.trace import tracer

        tracer.shutdown(timeout=30)  # flushes the writer: everything captured has been sent
        # Totals over all the operations sent.
        print(json.dumps({"volume": measure_volume(traces, spec["encoding"]), "operations": args.repeat}))
        return

    workload = build_request(spec)
    workload.operation()  # first call outside timing: imports, caches, encoder buffers
    if args.mode == "volume":
        traces = workload.collect()
        print(json.dumps({"volume": measure_volume(traces, spec["encoding"]) if spec["tracing"] else None}))
        return
    if args.mode == "calibrate":
        loops = 1
        while _time(workload.operation, loops) < args.min_time and loops < 1 << 24:
            loops *= 2
        print(json.dumps({"loops": loops}))
        return

    gc.collect()
    for _ in range(args.warmups):
        _time(workload.operation, args.loops)
    values = [_time(workload.operation, args.loops) / args.loops for _ in range(args.values)]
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
                    "traced": spec["tracing"],
                },
            }
        )
    )


if __name__ == "__main__":
    main()
