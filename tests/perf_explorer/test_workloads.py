"""Workload spec validation, canonicalization and sampling."""

from __future__ import annotations

import random

from perf_explorer import workloads
import pytest


@pytest.mark.parametrize("target", sorted(workloads.TARGETS))
def test_defaults_are_valid(target):
    full, errors = workloads.validate(target, {})
    assert errors == []
    assert full == workloads.canonicalize(target, workloads.TARGETS[target].defaults())


@pytest.mark.parametrize("target", sorted(workloads.TARGETS))
def test_random_specs_are_valid_and_canonical(target):
    rng = random.Random(0)
    for _ in range(200):
        spec = workloads.random_spec(target, rng)
        full, errors = workloads.validate(target, spec)
        assert errors == []
        assert full == spec


def test_unknown_fields_and_out_of_range_values_are_reported():
    _, errors = workloads.validate("sampling", {"rules": 0, "bogus": 1, "pattern": "regex"})
    assert any("unknown field 'bogus'" in e for e in errors)
    assert any(e.startswith("rules must be between") for e in errors)
    assert any(e.startswith("pattern must be one of") for e in errors)


def test_type_errors_are_reported():
    _, errors = workloads.validate("encoding", {"traces": 2.5, "dd_origin": 1})
    assert "traces must be an integer" in errors
    assert "dd_origin must be true or false" in errors


def test_rule_tags_cannot_exceed_span_tags():
    _, errors = workloads.validate("sampling", {"span_tags": 1, "rule_tags": 3})
    assert "rule_tags cannot exceed span_tags" in errors


def test_string_lengths_must_allow_enough_distinct_values():
    # 2 characters give 36**2 = 1296 strings, too few for 2577 distinct resources: this once hung.
    _, errors = workloads.validate("sampling", {"resources": 2577, "name_length": 2})
    assert any(e.startswith("name_length:") for e in errors)
    assert workloads.validate("sampling", {"resources": 2577, "name_length": 3})[1] == []
    _, errors = workloads.validate("encoding", {"tags_per_span": 4, "tag_value_pool": 5000, "tag_value_length": 1})
    assert any(e.startswith("tag_value_length:") for e in errors)


def test_size_limits():
    _, errors = workloads.validate("sampling", {"rules": 32, "rule_tags": 4, "span_tags": 4, "stream": 5000})
    assert any(e.startswith("workload too large") for e in errors)
    _, errors = workloads.validate("encoding", {"spans_per_trace": 2000, "tags_per_span": 64, "tag_value_length": 512})
    assert any(e.startswith("traces too large") for e in errors)


def test_inactive_fields_are_reset_so_equivalent_specs_share_an_id():
    a, _ = workloads.validate("sampling", {"access": "cyclic", "zipf_s": 2.5})
    b, _ = workloads.validate("sampling", {"access": "cyclic", "zipf_s": 1.7})
    assert a["zipf_s"] == workloads.SAMPLING.field("zipf_s").default
    assert workloads.spec_id("sampling", a) == workloads.spec_id("sampling", b)
    zipf, _ = workloads.validate("sampling", {"access": "zipf", "zipf_s": 2.5})
    assert zipf["zipf_s"] == 2.5


def test_encoding_tag_fields_are_inactive_without_tags():
    spec, _ = workloads.validate("encoding", {"tags_per_span": 0, "tag_value_length": 300, "tag_key_pool": 5})
    assert spec["tag_value_length"] == 16 and spec["tag_key_pool"] == 64


def test_spec_id_is_stable_and_order_independent():
    a = workloads.spec_id("sampling", {"rules": 2, "stream": 10})
    b = workloads.spec_id("sampling", {"stream": 10, "rules": 2})
    assert a == b and len(a) == 12
    assert a != workloads.spec_id("encoding", {"rules": 2, "stream": 10})


def test_describe_lists_every_field_with_bounds():
    schema = workloads.describe("encoding")
    assert set(schema["fields"]) == {f.name for f in workloads.ENCODING.fields}
    assert schema["fields"]["encoding"]["choices"] == ["v0.4", "v0.5"]
    assert schema["fields"]["traces"]["min"] == 1
