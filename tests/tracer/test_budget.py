from unittest import mock

import pytest

from ddtrace._trace.processor import SpanAggregator
from ddtrace._trace.processor import TraceProcessor
from ddtrace._trace.span import _RUNTIME_IDENTITY_GENERATION_KEY
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.internal import core
from ddtrace.internal.budget import product
from ddtrace.internal.budget.policy import Policy
from ddtrace.internal.budget.processor import SLOT_NAMES
from ddtrace.internal.budget.processor import BudgetTraceProcessor
from ddtrace.internal.budget.processor import trace_unit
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


def _policy(keep_whole=None, **integrations):
    doc = {"version": "v1", "integrations": integrations}
    if keep_whole is not None:
        doc["keep_whole"] = keep_whole
    return Policy.from_dict(doc)


NO_WHOLE = {"errors": False, "slow": False}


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
    policy = _policy(NO_WHOLE, db={"mode": "metrics_only"}, dbparse={"mode": "metrics_only"})
    out = _processor(policy).process_trace(trace)
    names = sorted(s.span_id for s in out if s.name == "db.query")
    assert names == [11, 12]
    assert out[0].span_id == 1
    assert not _orphans(out)


def test_a_lone_span_that_starts_its_own_trace_follows_its_integration_rule():
    sink = mock.Mock()

    def lone(error=0, parent_id=0, span_id=50):
        s = _span("db.query", span_id, parent_id, "db", 2, error=error, trace_id=9)
        s.context.sampling_priority = 1
        return [s]

    proc = _processor(_policy(db={"mode": "metrics_only"}), sink)
    assert proc.process_trace(lone()) is None  # removed, still counted in client-side stats
    assert sink.call_args[0][0][0].span_id == 50
    assert proc.process_trace(lone(error=1)) is not None  # errors are kept
    assert proc.process_trace(lone(parent_id=77)) is not None  # the far end of a propagated context is kept
    proc._propagated.add(51)
    assert proc.process_trace(lone(span_id=51)) is not None  # its context left the process


def test_spans_whose_context_left_the_process_are_kept():
    trace = _trace()
    p = _processor(_policy(db={"mode": "metrics_only"}))
    core.dispatch("http.span_inject", (trace[5].context, {}))  # span 13 was injected into an outgoing request
    p._on_inject(trace[5].context, {})
    out = p.process_trace(trace)
    assert 13 in {s.span_id for s in out}


def _sampled_run(rate, traces=400, **kw):
    """ids of the traces in which the sampled operation was sent, and the spans sent"""
    p = _processor(_policy(db={"mode": "sample", "rate": rate}, **kw))
    kept_traces, spans = set(), []
    for t in range(traces):
        out = p.process_trace(_trace(trace_id=1000 + t))
        q = [s for s in out if s.name == "db.query"]
        assert len(q) in (0, 6)  # a trace keeps the operation entirely or not at all
        if q:
            kept_traces.add(1000 + t)
            spans.extend(q)
    return kept_traces, spans


def test_sample_is_by_trace_deterministic_and_roughly_the_rate():
    first, spans = _sampled_run(0.25)
    assert first == _sampled_run(0.25)[0]
    assert 0.15 * 400 < len(first) < 0.35 * 400
    assert all(s._get_numeric_attribute("_dd.budget.rate") == 0.25 for s in spans)


def test_sample_weights_scale_the_count_back():
    kept, spans = _sampled_run(0.25, traces=2000)
    estimate = sum(1.0 / s._get_numeric_attribute("_dd.budget.rate") for s in spans)
    assert estimate == pytest.approx(2000 * 6, rel=0.15)


def test_a_trace_kept_at_a_low_rate_is_kept_at_every_higher_rate():
    low, _ = _sampled_run(0.1)
    mid, _ = _sampled_run(0.25)
    high, _ = _sampled_run(0.5)
    assert low <= mid <= high and len(low) < len(mid) < len(high)


def test_two_processes_make_the_same_choice_for_a_trace():
    # the same trace seen by two services, each with its own span ids and its own processor
    def service(first_span_id):
        p = _processor(_policy(db={"mode": "sample", "rate": 0.3}))
        kept = set()
        for t in range(300):
            root = _span("web.request", first_span_id, 999, "web", 50, trace_id=5000 + t)
            root.context.sampling_priority = 1
            q = [_span("db.query", first_span_id + 1 + i, first_span_id, "db", 2, trace_id=5000 + t) for i in range(3)]
            if any(s.name == "db.query" for s in p.process_trace([root] + q)):
                kept.add(5000 + t)
        return kept

    assert service(10) == service(70000)


def test_sampling_is_independent_of_head_sampling():
    # the head sampler keeps a trace when (trace_id * K) mod 2**64 is under rate * 2**64
    kept_by_head = [t for t in range(1, 40000) if (t * 1111111111111111111) % 2**64 <= 0.2 * 2**64]
    under = sum(1 for t in kept_by_head if trace_unit(t) < 0.25)
    assert under / len(kept_by_head) == pytest.approx(0.25, abs=0.03)


def test_a_chunk_with_an_error_is_sent_whole():
    sink = mock.Mock()
    trace = _trace()
    trace[1].error = 1  # the handler failed
    p = _processor(_policy(db={"mode": "metrics_only"}, dbparse={"mode": "metrics_only"}), sink)
    out = p.process_trace(trace)
    assert out is trace and not sink.called
    assert out[0]._get_str_attribute("_dd.budget.whole") == "error"
    c = dict(zip(SLOT_NAMES, p.snapshot()[0][("db", "db.query")]))
    assert c["spans_kept_whole"] == 6 and c["spans_pinned"] == 6  # the planner sees them as not reducible


def test_a_slow_request_is_sent_whole_once_the_endpoint_is_known():
    p = _processor(_policy(db={"mode": "metrics_only"}, dbparse={"mode": "metrics_only"}))
    for t in range(60):  # warm-up: 50 ms requests
        assert len(p.process_trace(_trace(trace_id=100 + t))) == 2
    slow = _trace(trace_id=999)
    slow[0].duration_ns = int(400e6)
    out = p.process_trace(slow)
    assert len(out) == 14 and out[0]._get_str_attribute("_dd.budget.whole") == "slow"
    assert len(p.process_trace(_trace(trace_id=1000))) == 2  # an ordinary one after it is reduced again


def test_whole_chunks_are_limited_per_second():
    p = _processor(_policy({"max_per_s": 2}, db={"mode": "metrics_only"}, dbparse={"mode": "metrics_only"}))
    whole = 0
    with mock.patch("ddtrace.internal.budget.processor.time.monotonic", return_value=1000.0):
        for t in range(20):
            trace = _trace(trace_id=300 + t)
            trace[1].error = 1
            out = p.process_trace(trace)
            whole += len(out) == 14
            assert 1 in {s.span_id for s in out} and 2 in {s.span_id for s in out}  # the error is sent either way
    assert whole == 4  # two seconds' worth, then the ordinary rules


def test_what_was_turned_off_by_hand_stays_off_in_a_whole_chunk():
    trace = _trace()
    trace[1].error = 1
    out = _processor(_policy(db={"mode": "off"})).process_trace(trace)
    assert not [s for s in out if s.name == "db.query"]
    assert len([s for s in out if s.name == "db.parse"]) == 6 and not _orphans(out)


def test_traces_dropped_by_the_head_sampler_are_not_counted_as_cost():
    p = _processor(_policy(db={"mode": "collapse"}))
    trace = _trace()
    trace[0].context.sampling_priority = 0
    trace[0]._set_attribute("_dd.top_level", 1)
    assert p.process_trace(trace) is trace
    counters, req = p.snapshot()
    assert counters == {}
    assert req[("svc", "web.request")][0] == 1  # the request itself is still counted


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


def test_later_chunks_of_a_trace_flushed_in_parts_are_left_alone():
    p = _processor(_policy(db={"mode": "metrics_only"}))
    first = _trace(trace_id=31)
    first[0]._set_attribute("_dd.py.partial_flush", len(first))
    assert p.process_trace(first) is first
    last = _trace(trace_id=31)  # the final part carries no marker
    assert p.process_trace(last) is last
    other = _trace(trace_id=32)
    assert len(p.process_trace(other)) < len(other)


def test_a_manual_keep_is_sent_whole():
    trace = _trace()
    trace[0].context.sampling_priority = 2
    trace[0].context._meta["_dd.p.dm"] = "-4"
    assert _processor(_policy(db={"mode": "metrics_only"})).process_trace(trace) is trace


def test_a_keep_made_by_a_sampling_rule_is_reduced_like_any_sampled_trace():
    trace = _trace()
    trace[0].context.sampling_priority = 2
    trace[0].context._meta["_dd.p.dm"] = "-3"
    assert len(_processor(_policy(db={"mode": "metrics_only"})).process_trace(trace)) < len(trace)


def test_otlp_export_is_left_alone():
    p = _processor(_policy(db={"mode": "metrics_only"}))
    p.otlp_export = True
    trace = _trace()
    assert p.process_trace(trace) is trace


def test_a_span_that_finishes_after_its_parent_was_removed_is_attached_to_what_took_its_place():
    p = _processor(_policy(db={"mode": "metrics_only"}))
    out = p.process_trace(_trace(trace_id=41))
    assert 12 not in {s.span_id for s in out}
    late = _span("task.run", 500, 12, "task", trace_id=41)  # its parent, db.query 12, was removed
    late.context.sampling_priority = 1
    p.process_trace([late])
    assert late.parent_id == 2  # web.handler, the kept ancestor of the removed query


def _floor_ids(share, n=4000):
    ids = range(1, n)
    return [i for i in ids if trace_unit(i) < share], [i for i in ids if trace_unit(i) >= share]


def test_a_share_of_traces_is_sent_whole_in_every_mode():
    inside, outside = _floor_ids(0.05)
    assert 0.03 < len(inside) / 4000 < 0.07
    doc = {
        "version": "v1",
        "whole_trace_share": 0.05,
        "integrations": {
            "db": {"mode": "metrics_only"},
            "dbparse": {"mode": "collapse"},
            "web": {"mode": "sample", "rate": 0.5},
        },
    }
    p = _processor(Policy.from_dict(doc))
    trace = _trace(trace_id=inside[0])
    out = p.process_trace(trace)
    assert len(out) == len(trace)
    assert out[0]._get_str_attribute("_dd.budget.whole") == "share"
    # every span that the rules would have removed says at what rate it was sent
    assert {s._get_numeric_attribute("_dd.budget.rate") for s in out if s.name == "db.query"} == {0.05}
    assert {s._get_numeric_attribute("_dd.budget.rate") for s in out if s.name == "web.handler"} == {0.5}
    trace = _trace(trace_id=next(i for i in outside if trace_unit(i) > 0.5))
    out = p.process_trace(trace)
    assert {s.name for s in out} == {"web.request", "db.parse"}  # each parse has its own parent: nothing to collapse
    assert not _orphans(out)


def test_metrics_only_counts_scale_back_through_the_share():
    doc = {"version": "v1", "whole_trace_share": 0.05, "integrations": {"db": {"mode": "metrics_only"}}}
    p = _processor(Policy.from_dict(doc))
    estimate = 0.0
    n = 4000
    for i in range(1, n + 1):
        for s in p.process_trace(_trace(trace_id=i)):
            if s.name == "db.query":
                estimate += 1.0 / s._get_numeric_attribute("_dd.budget.rate")
    assert estimate == pytest.approx(6 * n, rel=0.2)


def test_the_whole_trace_share_holds_for_off_and_for_a_lower_sample_rate():
    inside, _ = _floor_ids(0.05)
    for rule in ({"mode": "off"}, {"mode": "sample", "rate": 0.0}):
        doc = {"version": "v1", "whole_trace_share": 0.05, "integrations": {"db": rule, "dbparse": rule}}
        trace = _trace(trace_id=inside[0])
        out = _processor(Policy.from_dict(doc)).process_trace(trace)
        assert len(out) == len(trace)
        assert {s._get_numeric_attribute("_dd.budget.rate") for s in out if s.name == "db.query"} == {0.05}


def test_a_span_whose_id_was_written_into_a_database_comment_is_kept():
    trace = _trace()
    trace[4]._set_attribute("_dd.dbm_trace_injected", "true")
    out = _processor(_policy(db={"mode": "metrics_only"})).process_trace(trace)
    assert [s.span_id for s in out if s.name == "db.query"] == [trace[4].span_id]


def test_the_memory_of_propagated_spans_holds_only_unfinished_spans_and_fails_towards_keeping():
    p = _processor(_policy(db={"mode": "metrics_only"}))
    trace = _trace()
    p._on_inject(trace[5].context, {})
    assert 13 in p._propagated
    assert 13 in {s.span_id for s in p.process_trace(trace)}
    assert 13 not in p._propagated  # forgotten once its chunk was handled
    # when more spans are in flight than can be remembered, spans started before that moment are all kept
    p._propagated._size = 2
    started_before = _trace(trace_id=8)
    for i in (901, 902, 903):
        assert not p._pin_started_before_ns
        p._on_inject(mock.Mock(span_id=i), {})
    assert p._pin_started_before_ns
    assert len(p.process_trace(started_before)) == len(started_before)
    assert len(p.process_trace(_trace(trace_id=9))) < len(started_before)  # spans started afterwards follow the rules


def test_an_endpoint_that_turns_slow_and_stays_slow_keeps_qualifying():
    p = _processor(_policy(db={"mode": "metrics_only"}, keep_whole={"errors": False, "max_per_s": 1e9}))

    def request(i, ms):
        t = _trace(trace_id=1000 + i)
        t[0].duration_ns = int(ms * 1e6)
        return p.process_trace(t)

    for i in range(60):
        request(i, 50)
    whole = sum(1 for i in range(200) if len(request(100 + i, 200)) == 14)
    assert whole == 200  # four times slower for 200 requests in a row: all sent whole


def test_self_time_is_counted_per_operation():
    p = _processor(None)
    p.observe = True
    p.process_trace(_trace())
    counters, _ = p.snapshot()
    slot = SLOT_NAMES.index("self_ns")
    assert counters[("web", "web.request")][slot] == int(10e6)  # 50 ms less the 40 ms handler
    assert counters[("db", "db.query")][slot] == 6 * int(1e6)  # 2 ms less the 1 ms parse, six times


def test_outliers_are_counted_before_any_policy_is_set():
    p = _processor(None)
    p.observe = True
    p.process_trace(_trace(extra=[_span("db.query", 77, 2, "db", 900, resource="select slow")]))
    counters, _ = p.snapshot()
    assert counters[("db", "db.query")][SLOT_NAMES.index("outliers")] == 1


def test_the_number_of_counted_operations_is_bounded():
    p = _processor(None)
    p.observe = True
    for i in range(2100):
        s = _span("job.%d" % i, 1, 0, "jobs")
        s.context.sampling_priority = 1
        p.process_trace([s])
    counters, _ = p.snapshot()
    assert len(counters) <= 2001
    assert counters[("other", "other")][0] == 100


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
        {"version": "a", "keep_whole": {"max_per_s": -1}},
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


def test_removed_spans_pass_the_same_runtime_identity_check_as_their_chunk():
    span = _span("db.query", 10, 2, "db")
    span._set_ctx_item(_RUNTIME_IDENTITY_GENERATION_KEY, 2)
    aggregator = mock.Mock()
    aggregator._runtime_identity = (3, "runtime-id")
    SpanAggregator._write_removed_spans(aggregator, [span])
    aggregator._write_if_identity_generation_is_current.assert_called_once_with(2, [span])
    aggregator.writer.write.assert_not_called()

    aggregator._runtime_identity = None
    SpanAggregator._write_removed_spans(aggregator, [span])
    aggregator.writer.write.assert_called_once_with([span])


def _mvc(trace_id=7):
    """web.request -> web.middleware ; web.request -> web.dispatch -> web.controller -> db.query x3, cache.get,
    a span made by hand ; web.request -> web.render (measured)
    """
    root = _span("web.request", 1, 0, "web", 50, trace_id=trace_id)
    root.context.sampling_priority = 1
    spans = [
        root,
        _span("web.middleware", 2, 1, "web", 1, trace_id=trace_id),
        _span("web.dispatch", 3, 1, "web", 40, trace_id=trace_id),
        _span("web.controller", 4, 3, "web", 39, trace_id=trace_id),
        _span("web.render", 5, 1, "web", 5, trace_id=trace_id),
    ]
    spans[4]._set_attribute("_dd.measured", 1)
    for i in range(3):
        q = _span("db.query", 10 + i, 4, "db", 2, resource="select 1", trace_id=trace_id)
        q._set_attribute("span.kind", "client")
        spans.append(q)
        spans.append(_span("db.parse", 20 + i, 10 + i, "db", 1, trace_id=trace_id))
    spans.append(_span("cache.get", 30, 4, "cache", 1, trace_id=trace_id))
    spans[-1].span_type = "cache"
    by_hand = Span("checkout.total", service="svc", trace_id=trace_id, span_id=40, parent_id=4)
    by_hand.duration_ns = 1000000
    spans.append(by_hand)
    return spans


def _level(level, **extra):
    return Policy.from_dict(dict({"version": "v1", "level": level, "keep_whole": NO_WHOLE}, **extra))


def test_level_must_be_known():
    with pytest.raises(ValueError):
        Policy.from_dict({"version": "v1", "level": "everything"})
    with pytest.raises(ValueError):
        Policy.from_dict({"version": "v1", "route": "elsewhere"})


def test_integration_level_keeps_entry_handler_measured_and_hand_made_spans():
    out = _processor(_level("integration")).process_trace(_mvc())
    names = [s.name for s in out]
    # the framework's inner steps and the driver's inner step go
    assert "web.middleware" not in names and "web.dispatch" not in names and "db.parse" not in names
    # the entry, the controller that does the work, the measured span, every query and the span made by hand stay
    assert names.count("db.query") == 3
    for name in ("web.request", "web.controller", "web.render", "cache.get", "checkout.total"):
        assert name in names
    assert not _orphans(out)


def test_integration_level_loses_a_handler_that_calls_nothing():
    trace = _mvc()[:4]  # no query, no cache, no span made by hand under the controller
    out = _processor(_level("integration")).process_trace(trace)
    assert [s.name for s in out] == ["web.request"]


def test_service_level_keeps_only_what_enters_or_leaves_the_process():
    out = _processor(_level("service")).process_trace(_mvc())
    assert sorted(s.name for s in out) == ["cache.get", "checkout.total"] + ["db.query"] * 3 + ["web.request"]
    assert not _orphans(out)
    assert all(s.parent_id == 1 for s in out[1:])


def test_a_rule_of_its_own_wins_over_the_level_and_collapse_combines_with_it():
    policy = _level("service", integrations={"db": {"mode": "collapse"}, "web": {"operations": {"web.dispatch": {}}}})
    out = _processor(policy).process_trace(_mvc())
    names = [s.name for s in out]
    assert names.count("db.query") == 1 and "web.dispatch" in names and "web.controller" not in names
    assert [s for s in out if s.name == "db.query"][0]._get_numeric_attribute("_dd.budget.group_count") == 3


def test_level_leaves_the_whole_trace_share_alone():
    policy = _level("service", whole_trace_share=1.0)
    trace = _mvc()
    assert len(_processor(policy).process_trace(trace)) == len(trace)


def test_level_still_sends_errors():
    trace = _mvc()
    trace[1].error = 1
    out = _processor(_level("service")).process_trace(trace)
    assert "web.middleware" in [s.name for s in out]


def test_mark_route_tags_and_sends_everything_without_reparenting():
    sink = mock.Mock()
    trace = _mvc()
    parents = {s.span_id: s.parent_id for s in trace}
    out = _processor(_level("service", route="mark"), sink).process_trace(trace)
    assert out is trace
    assert {s.span_id: s.parent_id for s in out} == parents
    marked = sorted(s.name for s in out if s._has_attribute("_dd.budget.skip"))
    assert marked == ["db.parse"] * 3 + ["web.controller", "web.dispatch", "web.middleware", "web.render"]
    assert out[0]._get_numeric_attribute("_dd.budget.left_out") == 7
    sink.assert_not_called()


def test_mark_route_does_not_need_client_side_stats_and_marks_parts_flushed_early():
    p = BudgetTraceProcessor()
    p.set_policy(_level("service", route="mark"))
    trace = _mvc()
    trace[0]._set_attribute("_dd.py.partial_flush", 5)
    out = p.process_trace(trace)
    assert any(s._has_attribute("_dd.budget.skip") for s in out)
    # the remove route leaves both cases alone
    p = BudgetTraceProcessor()
    p.set_policy(_level("service"))
    trace = _mvc()
    assert len(p.process_trace(trace)) == len(trace)


def test_mark_route_marks_collapsed_siblings_and_keeps_the_group_totals():
    policy = Policy.from_dict(
        {"version": "v1", "route": "mark", "keep_whole": NO_WHOLE, "integrations": {"db": {"mode": "collapse"}}}
    )
    out = _processor(policy).process_trace(_mvc())
    queries = [s for s in out if s.name == "db.query"]
    assert [s._has_attribute("_dd.budget.skip") for s in queries] == [False, True, True]
    assert queries[0]._get_numeric_attribute("_dd.budget.group_count") == 3


def test_a_span_kept_by_a_span_sampling_rule_is_always_sent():
    spans = _mvc()
    single = next(s for s in spans if s.name == "web.middleware")
    single._set_attribute("_dd.span_sampling.mechanism", 8)
    for route in ("remove", "mark"):
        out = _processor(_level("service", route=route)).process_trace(list(spans))
        sent = [s for s in out if not s._has_attribute("_dd.budget.skip")]
        assert single in sent
        assert "web.dispatch" not in [s.name for s in sent]


def test_a_span_with_a_link_or_an_event_is_always_sent():
    spans = _mvc()
    linked = next(s for s in spans if s.name == "web.middleware")
    linked.set_link(trace_id=99, span_id=5)
    noted = next(s for s in spans if s.name == "web.dispatch")
    noted._add_event("retry", {"attempt": 2})
    for route in ("remove", "mark"):
        out = _processor(_level("service", route=route)).process_trace(list(spans))
        sent = [s.name for s in out if not s._has_attribute("_dd.budget.skip")]
        assert "web.middleware" in sent and "web.dispatch" in sent
        assert "web.controller" not in sent


def test_a_level_never_skips_user_code_spans_but_a_setting_that_names_them_does():
    # a span no library made has no component tag; its settings are keyed by the first part of its name
    out = _processor(_level("service")).process_trace(_mvc())
    assert "checkout.total" in [s.name for s in out]
    doc = {"integrations": {"checkout": {"operations": {"checkout.total": {"mode": "metrics_only"}}}}}
    out = _processor(_level("service", **doc)).process_trace(_mvc())
    names = [s.name for s in out]
    assert "checkout.total" not in names and "cache.get" in names
    assert not _orphans(out)


def test_what_names_a_skipped_span_is_written_on_the_span_above_it():
    for route in ("remove", "mark"):
        spans = _mvc()
        next(s for s in spans if s.name == "web.controller").resource = "OrdersController.show"
        out = _processor(_level("service", route=route)).process_trace(spans)
        root = next(s for s in out if s.name == "web.request")
        assert root._get_str_attribute("_dd.budget.inner") == "web.controller=OrdersController.show"
        # a skipped span that says nothing new (its resource is its name) is not written anywhere
        assert all(not s._has_attribute("_dd.budget.inner") for s in out if s is not root)


def test_the_folded_names_are_few_and_short():
    root = _span("web.request", 1, 0, "web", 50)
    root.context.sampling_priority = 1
    spans = [root] + [_span("web.step", 2 + i, 1, "web", 1, resource="step %d " % i + "x" * 200) for i in range(6)]
    out = _processor(_level("service")).process_trace(spans)
    folded = out[0]._get_str_attribute("_dd.budget.inner").split("; ")
    assert len(folded) == 3 and all(len(f) <= len("web.step=") + 80 for f in folded)


def test_the_level_comes_from_plain_configuration_when_remote_configuration_sends_nothing():
    processor = product.get_processor()
    with (
        mock.patch.object(product.budget_config, "level", "service"),
        mock.patch.object(product.budget_config, "route", "mark"),
        mock.patch.object(product.budget_config, "whole_trace_share", 0.1),
    ):
        try:
            assert product.apply_policy(None)
            local = processor.policy
            assert (local.level, local.route, local.whole_trace_share, local.version) == (
                "service",
                "mark",
                0.1,
                "local",
            )
            # a policy from Remote Configuration takes over, and its removal goes back to the configured level
            assert product.apply_policy({"version": "rc-1", "level": "integration"})
            assert processor.policy.version == "rc-1"
            assert product.apply_policy(None)
            assert processor.policy.version == "local"
        finally:
            processor.set_policy(None)
            product._state.update(state="none", version="", error="")
    with mock.patch.object(product.budget_config, "level", "everything"):
        assert product.local_policy() is None
    assert product.local_policy() is None  # the default level is full: nothing is applied
