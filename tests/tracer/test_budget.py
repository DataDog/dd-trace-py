from unittest import mock

import pytest

from ddtrace._trace.processor import TraceProcessor
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.internal import core
from ddtrace.internal.budget import product
from ddtrace.internal.budget.policy import Policy
from ddtrace.internal.budget.processor import BudgetTraceProcessor
from ddtrace.internal.budget.processor import SLOT_NAMES
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.remoteconfig.products.apm_tracing import APMTracingCallback
from ddtrace.trace import Span


def _span(name, span_id, parent_id, component, duration_ms=1.0, error=0, service="svc", resource=None, trace_id=7):
    s = Span(name, service=service, resource=resource or name, trace_id=trace_id, span_id=span_id, parent_id=parent_id)
    s._set_attribute("component", component)
    s.duration_ns = int(duration_ms * 1e6)
    s.error = error
    return s


def _trace(n_queries=6, extra=(), trace_id=7):
    """root(web) -> handler -> n queries (same resource) ; handler -> client call -> remote-facing child"""
    root = _span("web.request", 1, 0, "web", 50, trace_id=trace_id)
    root.context.sampling_priority = 1
    handler = _span("web.handler", 2, 1, "web", 40, trace_id=trace_id)
    queries = [_span("db.query", 10 + i, 2, "db", 2, resource="select 1", trace_id=trace_id) for i in range(n_queries)]
    inner = [_span("db.parse", 100 + i, 10 + i, "dbparse", 1, trace_id=trace_id) for i in range(n_queries)]
    return [root, handler] + queries + inner + list(extra)


def _policy(**integrations):
    return Policy.from_dict({"version": "v1", "integrations": integrations})


def _processor(policy, sink=None):
    p = BudgetTraceProcessor()
    p.client_side_stats = True
    p.stats_sink = sink
    p.set_policy(policy)
    return p


def _orphans(spans):
    ids = {s.span_id for s in spans}
    return [s for s in spans if s.parent_id and s.parent_id not in ids and s.span_id != spans[0].span_id]


def test_is_a_trace_processor():
    assert issubclass(BudgetTraceProcessor, TraceProcessor)


def test_no_policy_changes_nothing():
    trace = _trace()
    p = BudgetTraceProcessor()
    p.client_side_stats = True
    assert p.process_trace(trace) is trace


def test_collapse_keeps_one_exemplar_with_group_totals():
    sink = mock.Mock()
    trace = _trace()
    out = _processor(_policy(db={"mode": "collapse"}), sink).process_trace(trace)
    queries = [s for s in out if s.name == "db.query"]
    assert len(queries) == 1
    ex = queries[0]
    assert ex._get_numeric_attribute("_dd.budget.group_count") == 6
    assert ex._get_numeric_attribute("_dd.budget.group_total_ms") == pytest.approx(12.0)
    assert out[0]._get_str_attribute("_dd.budget.v") == "v1"
    removed = sink.call_args[0][0]
    assert len(removed) == 5
    assert all(s._get_numeric_attribute(_SAMPLING_PRIORITY_KEY) == -1 for s in removed)


def test_children_of_removed_spans_are_reparented_and_no_orphans():
    trace = _trace()
    out = _processor(_policy(db={"mode": "collapse"})).process_trace(trace)
    assert not _orphans(out)
    # db.parse spans hang under db.query spans; five of those parents are gone, so their children moved up
    by_id = {s.span_id: s for s in out}
    for s in out:
        if s.name == "db.parse":
            assert s.parent_id in by_id
    assert any(s.name == "db.parse" and s.parent_id == 2 for s in out)


def test_metrics_only_drops_everything_not_pinned_and_keeps_shape():
    sink = mock.Mock()
    trace = _trace()
    out = _processor(_policy(db={"mode": "metrics_only"}, dbparse={"mode": "metrics_only"}), sink).process_trace(trace)
    assert [s.name for s in out] == ["web.request", "web.handler"]
    assert len(sink.call_args[0][0]) == 12
    assert not _orphans(out)


def test_off_is_not_counted_in_client_side_stats():
    sink = mock.Mock()
    out = _processor(_policy(db={"mode": "off"}), sink).process_trace(_trace())
    assert not [s for s in out if s.name == "db.query"]
    removed = sink.call_args[0][0] if sink.called else []
    assert not [s for s in removed if s.name == "db.query"]


def test_errors_outliers_and_roots_are_always_kept():
    trace = _trace()
    trace[3].error = 1  # one failing query
    trace[4].duration_ns = int(900e6)  # one slow query
    out = _processor(_policy(db={"mode": "metrics_only"}, dbparse={"mode": "metrics_only"})).process_trace(trace)
    names = sorted(s.span_id for s in out if s.name == "db.query")
    assert names == [11, 12]
    assert out[0].span_id == 1
    assert not _orphans(out)


def test_spans_whose_context_left_the_process_are_kept():
    trace = _trace()
    p = _processor(_policy(db={"mode": "metrics_only"}))
    core.dispatch("http.span_inject", (trace[5].context, {}))  # span 13 was injected into an outgoing request
    p._on_inject(trace[5].context, {})
    out = p.process_trace(trace)
    assert 13 in {s.span_id for s in out}


def test_sample_is_deterministic_and_roughly_the_rate():
    def run():
        kept = 0
        p = _processor(_policy(db={"mode": "sample", "rate": 0.25}))
        for t in range(400):
            tr = _trace(trace_id=1000 + t)
            for s in tr:
                s.context.sampling_priority = 1
            kept += sum(1 for s in p.process_trace(tr) if s.name == "db.query")
        return kept

    first = run()
    assert first == run()
    assert 0.15 * 2400 < first < 0.35 * 2400


def test_traces_that_are_not_sent_are_left_alone():
    trace = _trace()
    trace[0].context.sampling_priority = 0
    p = _processor(_policy(db={"mode": "metrics_only"}))
    assert p.process_trace(trace) is trace


def test_without_client_side_stats_nothing_is_removed():
    p = _processor(_policy(db={"mode": "metrics_only"}))
    p.client_side_stats = False
    trace = _trace()
    assert p.process_trace(trace) is trace


def test_partial_flush_chunks_are_left_alone():
    trace = _trace()
    trace[0]._set_attribute("_dd.py.partial_flush", 5)
    p = _processor(_policy(db={"mode": "metrics_only"}))
    assert p.process_trace(trace) is trace


def test_counters_describe_what_was_seen_before_reduction():
    p = _processor(_policy(db={"mode": "collapse"}))
    p.process_trace(_trace())
    counters, req = p.snapshot()
    c = dict(zip(SLOT_NAMES, counters[("db", "db.query")]))
    assert c["spans_seen"] == 6 and c["spans_kept"] == 1 and c["spans_collapsed"] == 5 and c["spans_repeat"] == 5
    assert c["bytes_seen"] > c["bytes_kept"] > 0


def test_policy_validation():
    assert Policy.from_dict({"version": "a"}).default.mode == "full"
    for bad in (
        None,
        {},
        {"version": "a", "integrations": {"db": {"mode": "wat"}}},
        {"version": "a", "integrations": {"db": {"mode": "sample", "rate": 2}}},
        {"version": "a", "outlier_ms": {"db": -1}},
    ):
        with pytest.raises(ValueError):
            Policy.from_dict(bad)


def test_operation_rule_beats_integration_rule():
    pol = Policy.from_dict(
        {
            "version": "a",
            "integrations": {"db": {"mode": "collapse", "operations": {"db.parse": {"mode": "off"}}}},
        }
    )
    assert pol.rule_for("db", "db.query").mode == "collapse"
    assert pol.rule_for("db", "db.parse").mode == "off"
    assert pol.rule_for("other", "x").mode == "full"


@pytest.fixture
def rc():
    """The APM_TRACING callback wired to the budget handler, with the product enabled."""
    product._state.update(state="none", version="", error="")
    processor = product.get_processor()
    processor.set_policy(None)
    callback = APMTracingCallback()
    with mock.patch.object(product.budget_config, "enabled", True):
        core.on("apm-tracing.rc", product.apm_tracing_rc, "budget-test")
        try:
            yield callback
        finally:
            core.reset_listeners("apm-tracing.rc", product.apm_tracing_rc)
            processor.set_policy(None)


def _payload(doc, version=1, path="datadog/2/APM_TRACING/budget-1/config"):
    meta = dict(id="budget-1", product_name="APM_TRACING", sha256_hash=None, length=1, tuf_version=version)
    return Payload(meta, path, doc)


def test_rc_applies_updates_and_reverts(rc):
    processor = product.get_processor()
    rc([_payload({"lib_config": {"tracing_budget": {"version": "v1", "integrations": {"db": {"mode": "collapse"}}}}})])
    assert processor.policy.version == "v1"
    assert product._state["state"] == "applied"

    rc([_payload({"lib_config": {"tracing_budget": {"version": "v2"}}}, version=2)])
    assert processor.policy.version == "v2"

    rc([_payload(None, version=3)])  # removed: back to full detail
    assert processor.policy is None
    assert product._state["state"] == "none"


def test_rc_keeps_what_is_in_force_when_the_new_policy_is_invalid(rc):
    processor = product.get_processor()
    rc([_payload({"lib_config": {"tracing_budget": {"version": "v1"}}})])
    rc([_payload({"lib_config": {"tracing_budget": {"version": "v2", "integrations": {"db": {"mode": "x"}}}}}, 2)])
    assert processor.policy.version == "v1"
    assert product._state["state"] == "error" and "unknown mode" in product._state["error"]


def test_rc_ignores_other_apm_tracing_configs_without_a_policy_key(rc):
    processor = product.get_processor()
    rc([_payload({"lib_config": {"tracing_budget": {"version": "v1"}}})])
    other = _payload({"lib_config": {"tracing_sampling_rate": 0.5}}, 1, "datadog/2/APM_TRACING/other/config")
    rc([other])
    assert processor.policy.version == "v1"  # configs are merged, the budget key survives


def test_rc_does_nothing_when_the_feature_is_off():
    callback = APMTracingCallback()
    processor = product.get_processor()
    processor.set_policy(None)
    core.on("apm-tracing.rc", product.apm_tracing_rc, "budget-test")
    try:
        callback([_payload({"lib_config": {"tracing_budget": {"version": "v1"}}})])
    finally:
        core.reset_listeners("apm-tracing.rc", product.apm_tracing_rc)
    assert processor.policy is None


def test_apply_state_is_reported_to_the_rc_client():
    native = mock.Mock()
    poller = mock.Mock(_client=mock.Mock(_native=native))
    product._state.update(state="error", error="boom")
    with mock.patch("ddtrace.internal.remoteconfig.worker.remoteconfig_poller", poller):
        product.report_rc_state([_payload({"lib_config": {"tracing_budget": {"version": "x"}}}), _payload(None)])
    native.set_config_state.assert_called_once_with("datadog/2/APM_TRACING/budget-1/config", "boom")
    product._state.update(state="none", error="")
