"""The in-container workload builders run against the ddtrace under test."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from perf_explorer import workloads
import pytest


WORKER = Path(__file__).resolve().parents[2] / "scripts" / "perf_explorer" / "worker.py"


@pytest.fixture(scope="module")
def worker():
    spec = importlib.util.spec_from_file_location("perf_explorer_worker", WORKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SAMPLING_SPECS = [
    {},
    {"rules": 6, "pattern": "glob", "rule_position": "last", "access": "zipf", "zipf_s": 1.5, "stream": 300},
    {"rules": 3, "pattern": "mixed", "rule_position": "none", "services": 400, "span_tags": 4, "rule_tags": 2},
    {"span_tags": 0, "rule_tags": 0, "access": "uniform", "name_length": 40},
]

ENCODING_SPECS = [
    {"spans_per_trace": 20},
    {"traces": 3, "spans_per_trace": 10, "tags_per_span": 5, "tag_value_pool": 4, "metrics_per_span": 3},
    {"spans_per_trace": 15, "span_links": 2, "dd_origin": True, "encoding": "v0.5"},
]


@pytest.mark.parametrize("raw", SAMPLING_SPECS)
def test_sampling_workloads_build_and_run(worker, raw):
    spec, errors = workloads.validate("sampling", raw)
    assert errors == []
    operation = worker.build_sampling(spec)
    matched = operation()
    assert 0 <= matched <= spec["stream"]
    if spec["rule_position"] == "first" and spec["rules"] == 1 and spec["rule_tags"] <= spec["span_tags"]:
        # The hot rule matches its template span, which a cyclic stream visits.
        assert matched > 0
    if spec["rule_position"] == "none" and spec["rules"] == 1:
        assert matched == 0


def test_sampling_workload_is_deterministic_for_a_seed(worker):
    spec, _ = workloads.validate("sampling", {"rules": 4, "access": "uniform", "services": 50, "seed": 9})
    assert worker.build_sampling(spec)() == worker.build_sampling(spec)()


@pytest.mark.parametrize("raw", ENCODING_SPECS)
def test_encoding_workloads_build_and_run(worker, raw):
    spec, errors = workloads.validate("encoding", raw)
    assert errors == []
    operation = worker.build_encoding(spec)
    operation()
    operation()
