"""The in-container worker: byte accounting on real ddtrace spans, sampling rules, and the workloads."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

from perf_explorer import workloads
import pytest


WORKER = Path(__file__).resolve().parents[2] / "scripts" / "perf_explorer" / "worker.py"


@pytest.fixture(scope="module")
def worker():
    spec = importlib.util.spec_from_file_location("perf_explorer_worker", WORKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _trace(tags_per_span=0, value_length=16, spans=10):
    from ddtrace._trace.span import Span

    trace = []
    for i in range(spans):
        with Span("op", service="svc", resource=f"res {i}", parent_id=trace[0].span_id if trace else None) as span:
            for t in range(tags_per_span):
                span.set_tag(f"tag.{t}", "x" * value_length)
            trace.append(span)
    return trace


def test_msgpack_sizes_match_the_format(worker):
    assert worker._msgpack_size("a" * 31) == 32
    assert worker._msgpack_size("a" * 32) == 34
    assert worker._msgpack_size("a" * 300) == 303
    assert worker._msgpack_size(5) == 1 and worker._msgpack_size(70_000) == 5 and worker._msgpack_size(1.5) == 9


def test_volume_grows_with_tag_count_and_length(worker):
    small = worker.measure_volume([_trace(2)], "v0.4")
    more = worker.measure_volume([_trace(8)], "v0.4")
    longer = worker.measure_volume([_trace(2, value_length=256)], "v0.4")
    assert more["span_size_bytes_per_op"] > small["span_size_bytes_per_op"]
    assert longer["span_size_bytes_per_op"] > small["span_size_bytes_per_op"] + 10 * 2 * 200
    assert sum(longer["breakdown"].values()) == pytest.approx(1.0, abs=0.01)


def test_volume_by_span_kind_and_root_or_child(worker):
    v = worker.measure_volume([_trace(4), _trace(4)], "v0.5")
    assert v["spans_per_op"] == 20 and v["encoding"] == "v0.5"
    assert v["by_kind"]["child"] > v["by_kind"]["root"] > 0
    kind = v["span_kinds"]["op"]
    assert kind["spans_per_op"] == 20 and kind["tags"]["tag.0"]["value_length_median"] == 16


def test_sampling_rules_keep_every_trace(worker):
    spec = {"sampling_rules": 8, "distinct_routes": 1000}
    rules = worker.sampling_rules(workloads.validate("request", spec)[0])
    assert len(rules) == 8 and all(r["sample_rate"] == 1.0 and r["resource"].endswith("*") for r in rules)
    tag_spec = {"sampling_rules": 8, "sampling_rule_kind": "tags", "custom_tags": 10}
    tag_rules = worker.sampling_rules(workloads.validate("request", tag_spec)[0])
    assert all(r["sample_rate"] == 1.0 and len(r["tags"]) == 1 for r in tag_rules)


def test_the_eight_workloads_are_valid_and_distinct():
    assert len(workloads.WORKLOADS) == 8
    ids = set()
    for w in workloads.WORKLOADS:
        full, errors = workloads.validate("request", w.spec)
        assert errors == [], w.name
        ids.add(workloads.spec_id("request", full))
    assert len(ids) == 8


def test_inactive_fields_are_reset_and_size_is_bounded():
    a, _ = workloads.validate("request", {"custom_tag_length": 500})
    b, _ = workloads.validate("request", {})
    assert workloads.spec_id("request", a) == workloads.spec_id("request", b)
    _, errors = workloads.validate("request", {"requests": 50, "manual_spans": 2000})
    assert any("too large" in e for e in errors)
    _, errors = workloads.validate("request", {"nope": 1, "db_queries": -1})
    assert "unknown field 'nope'" in errors and any("db_queries" in e for e in errors)


@pytest.mark.parametrize("name", [w.name for w in workloads.WORKLOADS])
def test_each_workload_runs_end_to_end(tmp_path, name):
    # Runs in a subprocess: the workloads patch flask, sqlite3 and redis process-wide.
    pytest.importorskip("flask")
    pytest.importorskip("fakeredis")
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(workloads.validate("request", workloads.workload(name).spec)[0]))
    out = subprocess.run(
        [sys.executable, str(WORKER), "volume", "--spec", str(spec_file)], capture_output=True, text=True, check=True
    )
    v = json.loads(out.stdout.strip().splitlines()[-1])["volume"]
    assert v["spans_per_op"] >= workloads.validate("request", workloads.workload(name).spec)[0]["requests"]


def test_distributed_headers_describe_one_context_in_both_formats(worker):
    contexts = worker.distributed_headers(seed=1)
    assert len({c["x-datadog-trace-id"] for c in contexts}) == len(contexts)
    for c in contexts:
        _, trace_id, parent_id, _ = c["traceparent"].split("-")
        # The W3C trace ID is the Datadog one: _dd.p.tid holds the high 64 bits, x-datadog-trace-id the low.
        assert trace_id == c["x-datadog-tags"].split("_dd.p.tid=")[1] + f"{int(c['x-datadog-trace-id']):016x}"
        assert int(parent_id, 16) == int(c["x-datadog-parent-id"])
        assert "o:" not in c["tracestate"] and "x-datadog-origin" not in c
    assert worker.distributed_headers(seed=1) == contexts
