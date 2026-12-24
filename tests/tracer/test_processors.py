from threading import Thread
from unittest import mock

import pytest

import ddtrace
from ddtrace._trace.processor import SpanAggregator
from ddtrace._trace.processor import SpanProcessor
from ddtrace._trace.processor import TraceProcessor
from ddtrace._trace.processor import TraceSamplingProcessor
from ddtrace._trace.processor import TraceTagsProcessor
from ddtrace._trace.processor.endpoint_call_counter import EndpointCallCounterProcessor
from ddtrace._trace.sampler import DatadogSampler
from ddtrace._trace.sampling_rule import SamplingRule as TraceSamplingRule
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.constants import _SINGLE_SPAN_SAMPLING_MAX_PER_SEC
from ddtrace.constants import _SINGLE_SPAN_SAMPLING_MECHANISM
from ddtrace.constants import _SINGLE_SPAN_SAMPLING_RATE
from ddtrace.constants import AUTO_KEEP
from ddtrace.constants import AUTO_REJECT
from ddtrace.constants import USER_KEEP
from ddtrace.constants import USER_REJECT
from ddtrace.ext import SpanTypes
from ddtrace.internal.constants import HIGHER_ORDER_TRACE_ID_BITS
from ddtrace.internal.sampling import SamplingMechanism
from ddtrace.internal.sampling import SpanSamplingRule
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.telemetry.metrics import MetricRecorder
from ddtrace.internal.writer import NativeWriter
from ddtrace.trace import Context
from ddtrace.trace import Span
from tests.utils import DummyWriter
from tests.utils import override_global_config


class DummyProcessor(TraceProcessor):
    def process_trace(self, trace):
        return trace


def test_no_impl():
    class BadProcessor(SpanProcessor):
        pass

    with pytest.raises(TypeError):
        BadProcessor()


def test_aggregator_single_span():
    class Proc(TraceProcessor):
        def process_trace(self, trace):
            return trace

    mock_proc1 = mock.Mock(wraps=Proc())
    mock_proc2 = mock.Mock(wraps=Proc())
    writer = DummyWriter()
    aggr = SpanAggregator(
        partial_flush_enabled=False,
        partial_flush_min_spans=0,
        dd_processors=[
            mock_proc1,
            mock_proc2,
        ],
    )
    aggr.writer = writer

    span = Span("span", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    span.finish()

    mock_proc1.process_trace.assert_called_with([span])
    mock_proc2.process_trace.assert_called_with([span])
    assert writer.pop() == [span]


def test_aggregator_user_processors():
    """Test that user processors are called after dd processors and can override tags"""

    class Proc(TraceProcessor):
        def process_trace(self, trace):
            assert len(trace) == 1
            trace[0].set_tag("dd_processor")
            trace[0].set_tag("final_processor", "dd")
            return trace

    class UserProc(TraceProcessor):
        def process_trace(self, trace):
            assert len(trace) == 1
            trace[0].set_tag("user_processor")
            trace[0].set_tag("final_processor", "user")
            return trace

    aggr = SpanAggregator(
        partial_flush_enabled=False,
        partial_flush_min_spans=0,
        dd_processors=[Proc()],
        user_processors=[UserProc()],
    )

    with Span("span", on_finish=[aggr.on_span_finish]) as span:
        aggr.on_span_start(span)

    assert span.get_tag("dd_processor")
    assert span.get_tag("user_processor")
    assert span.get_tag("final_processor") == "user"


def test_aggregator_hands_the_writer_the_struct_tags_after_the_trace_processors():
    """The writer sees the state after the last processor, and the aggregator encodes nothing.

    Encoding belongs to the writer that reads the bytes. A writer that never reads them, like the CI
    Visibility one, must not pay for a copy.
    """

    class Proc(TraceProcessor):
        def process_trace(self, trace):
            trace[0]._get_struct_tag("edited")["late"] = True
            trace[0]._set_struct_tag("added", {"v": 1})
            trace[0]._remove_struct_tag("removed")
            return trace

    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0, user_processors=[Proc()])
    aggr.writer = writer

    span = Span("span", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    span._set_struct_tag("edited", {"early": True})
    span._set_struct_tag("removed", {"v": 0})
    span.finish()

    [written] = writer.pop()
    assert written._get_struct_tags() == {"edited": {"early": True, "late": True}, "added": {"v": 1}}
    assert not written._has_meta_structs()


def _dropped_points(mock_add):
    """Values recorded against the spans_dropped recorder during a patched block.

    autospec=True keeps self in the call args, so the recorder each point was recorded
    against - and therefore its metric name - is readable off the call itself.
    """
    return [c.args[1] for c in mock_add.call_args_list if c.args[0]._name == "spans_dropped"]


def test_aggregator_records_tp_drop_when_processor_drops_trace():
    """A trace processor dropping the whole trace records spans_dropped(reason=trace_processor)."""

    class DropProc(TraceProcessor):
        def process_trace(self, trace):
            return None

    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0, user_processors=[DropProc()])
    aggr.writer = DummyWriter()

    span = Span("span", on_finish=[aggr.on_span_finish])
    with mock.patch.object(MetricRecorder, "add", autospec=True) as mock_add:
        aggr.on_span_start(span)
        span.finish()

    assert _dropped_points(mock_add) == [1]
    assert aggr.writer.pop() == []


def test_aggregator_records_tp_drop_for_partial_processor_drop():
    """A trace processor dropping a subset of spans records only the dropped count."""

    class HalfDropProc(TraceProcessor):
        def process_trace(self, trace):
            return trace[:1]

    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0, user_processors=[HalfDropProc()])
    aggr.writer = DummyWriter()

    parent = Span("parent", on_finish=[aggr.on_span_finish])
    with mock.patch.object(MetricRecorder, "add", autospec=True) as mock_add:
        aggr.on_span_start(parent)
        child = Span("child", on_finish=[aggr.on_span_finish])
        child.trace_id = parent.trace_id
        child.parent_id = parent.span_id
        aggr.on_span_start(child)
        child.finish()
        parent.finish()

    assert _dropped_points(mock_add) == [1]


def test_aggregator_does_not_record_tp_drop_when_nothing_dropped():
    """When no spans are dropped by processors, no spans_dropped point is recorded."""
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = DummyWriter()

    span = Span("span", on_finish=[aggr.on_span_finish])
    with mock.patch.object(MetricRecorder, "add", autospec=True) as mock_add:
        aggr.on_span_start(span)
        span.finish()

    assert _dropped_points(mock_add) == []
    assert aggr.writer.pop() == [span]


def test_sampling_processor_discard_drops_matching_rejected_trace():
    """A discard=True rule that rejects the trace drops the whole chunk before the writer sees it."""
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(
        rules=[TraceSamplingRule(sample_rate=0.0, service="noisy-service", discard=True)]
    )

    span = Span("span", service="noisy-service", on_finish=[aggr.on_span_finish])
    with mock.patch.object(MetricRecorder, "add", autospec=True) as mock_add:
        aggr.on_span_start(span)
        span.finish()

    assert aggr.writer.pop() == []
    assert _dropped_points(mock_add) == [1]


def test_sampling_processor_discard_has_no_effect_when_rule_keeps_trace():
    """discard=True only applies to chunks the rule rejects; a kept chunk still passes through."""
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(
        rules=[TraceSamplingRule(sample_rate=1.0, service="noisy-service", discard=True)]
    )

    span = Span("span", service="noisy-service", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    span.finish()

    assert aggr.writer.pop() == [span]


def test_sampling_processor_non_matching_rule_passes_through():
    """A rule that doesn't match the span leaves the trace chunk untouched, even with discard=True."""
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(
        rules=[TraceSamplingRule(sample_rate=0.0, service="other-service", discard=True)]
    )

    span = Span("span", service="noisy-service", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    span.finish()

    assert aggr.writer.pop() == [span]


def test_sampling_processor_rejected_without_discard_is_kept():
    """Default behavior (discard=False) is unchanged: a rejected trace is kept with a reject priority."""
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(
        rules=[TraceSamplingRule(sample_rate=0.0, service="noisy-service")]
    )

    span = Span("span", service="noisy-service", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    span.finish()

    assert aggr.writer.pop() == [span]
    assert span.context.sampling_priority <= 0


def test_sampling_processor_discard_decision_frozen_by_early_partial_flush():
    """Documents a known limitation: the discard decision is made once, against whatever local-root
    state exists at the time of the FIRST flushed chunk. If partial flushing flushes an early chunk
    before the local root's matching metadata (e.g. resource) is set, that first chunk is evaluated
    against the not-yet-updated root and the resulting sampling_priority (and discard decision) is
    then reused as-is for every later chunk of the same trace, even after the root is updated to
    match a discard rule.
    """
    aggr = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=2)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(
        rules=[TraceSamplingRule(sample_rate=0.0, resource="health-check", discard=True)]
    )

    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child1 = Span("child1", on_finish=[aggr.on_span_finish])
    child1.trace_id = parent.trace_id
    child1.parent_id = parent.span_id
    child1._local_root = parent
    aggr.on_span_start(child1)
    child2 = Span("child2", on_finish=[aggr.on_span_finish])
    child2.trace_id = parent.trace_id
    child2.parent_id = parent.span_id
    child2._local_root = parent
    aggr.on_span_start(child2)

    # Root doesn't match the discard rule yet: the early partial flush keeps its chunk.
    child1.finish()
    child2.finish()
    assert aggr.writer.pop() == [child1, child2]
    assert parent.context.sampling_priority is not None

    # Root metadata now matches the discard rule, but the decision was already frozen above.
    parent.resource = "health-check"
    parent.finish()
    assert aggr.writer.pop() == [parent], "the final chunk is NOT retroactively discarded"


def test_sampling_processor_discard_persists_across_partial_flush_chunks():
    """Once an early partial-flush chunk matches a discard=True rule and is dropped, later chunks of
    the same trace must be dropped too, instead of falling through with the (already-set) reject
    priority and reaching the writer.
    """
    aggr = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=2)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(rules=[TraceSamplingRule(sample_rate=0.0, discard=True)])

    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child1 = Span("child1", on_finish=[aggr.on_span_finish])
    child1.trace_id = parent.trace_id
    child1.parent_id = parent.span_id
    child1._local_root = parent
    aggr.on_span_start(child1)
    child2 = Span("child2", on_finish=[aggr.on_span_finish])
    child2.trace_id = parent.trace_id
    child2.parent_id = parent.span_id
    child2._local_root = parent
    aggr.on_span_start(child2)

    child1.finish()
    child2.finish()
    assert aggr.writer.pop() == [], "first chunk matches the discard rule and is fully dropped"

    parent.finish()
    assert aggr.writer.pop() == [], "later chunk of the same trace must also be dropped"


def test_sampling_discard_allows_explicit_keep_after_trace_finishes(tracer):
    aggregator = tracer._span_aggregator
    aggregator.sampling_processor.sampler = DatadogSampler(rules=[TraceSamplingRule(sample_rate=0.0, discard=True)])
    with tracer.trace("root") as root:
        context = root.context.copy(root.trace_id, root.span_id)
    assert aggregator.writer.pop() == []

    with tracer.start_span("discarded-child", child_of=context):
        pass
    assert aggregator.writer.pop() == []

    with tracer.start_span("kept-child", child_of=context) as child:
        child.set_tag("manual.keep")
    assert aggregator.writer.pop() == [child]


def test_sampling_processor_discard_still_reaches_llmobs_processor():
    """A discarded chunk still reaches llmobs_processor: LLMObs is sampled independently of the
    APM trace and must handle a discarded chunk the same way it handles an ordinary (non-discard)
    rejected one -- discard only means the chunk never reaches stats or the writer.
    """
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = DummyWriter()
    aggr.sampling_processor.sampler = DatadogSampler(rules=[TraceSamplingRule(sample_rate=0.0, discard=True)])

    with mock.patch.object(aggr.llmobs_processor, "process_trace", side_effect=lambda trace: trace) as mock_llmobs:
        span = Span("span", on_finish=[aggr.on_span_finish])
        aggr.on_span_start(span)
        span.finish()

    mock_llmobs.assert_called_once_with([span])
    assert aggr.writer.pop() == [], "the chunk itself is still fully dropped from the writer"


def test_aggregator_reset_default_args():
    """
    Test that on reset, the aggregator recreates trace writer but not the sampling processor (by default).
    Processors and trace buffers should be reset not reset.
    """
    dd_proc = DummyProcessor()
    user_proc = DummyProcessor()
    aggr = SpanAggregator(
        partial_flush_enabled=False,
        partial_flush_min_spans=1,
        dd_processors=[dd_proc],
        user_processors=[user_proc],
    )
    sampling_proc = aggr.sampling_processor
    dm_writer = DummyWriter()
    aggr.writer = dm_writer
    # Generate a span to init _traces
    span = Span("span", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    # Expect SpanAggregator to have the processors and span in _traces
    assert dd_proc in aggr.dd_processors
    assert user_proc in aggr.user_processors
    assert span.trace_id in aggr._traces
    # Expect TraceWriter to be recreated and trace buffers to be reset but not the trace processors
    aggr.reset()
    assert dd_proc in aggr.dd_processors
    assert user_proc in aggr.user_processors
    assert aggr.writer is not dm_writer
    assert sampling_proc is aggr.sampling_processor
    assert not aggr._traces


def test_aggregator_reset_apm_opt_out_preserves_sampling():
    """
    Test that calling aggr.reset(apm_opt_out=True) updates the apm_opt_out setting
    but preserves the sampling rules on the TraceSamplingProcessor.
    """
    sampling_rule = SpanSamplingRule(service="test_service", name="test_name", sample_rate=0.5, max_per_second=10)

    dd_proc = DummyProcessor()
    user_proc = DummyProcessor()
    aggr = SpanAggregator(
        partial_flush_enabled=False,
        partial_flush_min_spans=1,
        dd_processors=[dd_proc],
        user_processors=[user_proc],
    )

    sampling_proc = aggr.sampling_processor
    original_apm_opt_out = sampling_proc.apm_opt_out

    sampling_proc.sampler.rules = [TraceSamplingRule(sample_rate=0.1)]
    rule = sampling_proc.sampler.rules[0]
    sampling_proc.single_span_rules = [sampling_rule]

    assert sampling_proc.single_span_rules == [sampling_rule]
    assert sampling_proc.apm_opt_out == original_apm_opt_out

    aggr.reset(apm_opt_out=True)

    # Assert that sampling rules are preserved after reset
    assert sampling_proc.apm_opt_out is True
    assert sampling_proc.single_span_rules == [sampling_rule]
    assert sampling_proc.sampler.rules[0] == rule
    assert sampling_proc is aggr.sampling_processor


def test_aggregator_reset_with_args():
    """
    Validates that the span aggregator can reset trace buffers, sampling processor,
    user processors/filters.
    """

    dd_proc = DummyProcessor()
    user_proc = DummyProcessor()
    aggr = SpanAggregator(
        partial_flush_enabled=False,
        partial_flush_min_spans=1,
        dd_processors=[dd_proc],
        user_processors=[user_proc],
    )

    aggr.writer = NativeWriter("http://localhost:8126", api_version="v0.5")
    span = Span("span", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)

    # Expect SpanAggregator to have the expected processors, api_version and span in _traces
    assert dd_proc in aggr.dd_processors
    assert user_proc in aggr.user_processors
    assert span.trace_id in aggr._traces
    assert aggr.writer._api_version == "v0.5"
    # Expect the default value of apm_opt_out to be False and compute_stats to be True
    assert aggr.sampling_processor.apm_opt_out is False
    assert aggr.sampling_processor._compute_stats_enabled is True
    # Reset the aggregator with new args and new user processors and expect the new values to be set
    aggr.reset(user_processors=[], compute_stats=True, reset_buffer=False)
    assert aggr.user_processors == []
    assert dd_proc in aggr.dd_processors
    assert aggr.sampling_processor.apm_opt_out is False
    assert aggr.sampling_processor._compute_stats_enabled is True
    assert aggr.writer._api_version == "v0.5"
    assert span.trace_id in aggr._traces


def test_aggregator_bad_processor():
    class Proc(TraceProcessor):
        def process_trace(self, trace):
            return trace

    class BadProc(TraceProcessor):
        def process_trace(self, trace):
            raise ValueError

    mock_good_before = mock.Mock(wraps=Proc())
    mock_bad = mock.Mock(wraps=BadProc())
    mock_good_after = mock.Mock(wraps=Proc())
    writer = DummyWriter()
    aggr = SpanAggregator(
        partial_flush_enabled=False,
        partial_flush_min_spans=0,
        dd_processors=[
            mock_good_before,
            mock_bad,
            mock_good_after,
        ],
    )
    aggr.writer = writer

    span = Span("span", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(span)
    span.finish()

    mock_good_before.process_trace.assert_called_with([span])
    mock_bad.process_trace.assert_called_with([span])
    mock_good_after.process_trace.assert_called_with([span])
    assert writer.pop() == [span]


def test_aggregator_multi_span():
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0, dd_processors=[])
    aggr.writer = writer

    # Normal usage
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = parent.trace_id
    child.parent_id = parent.span_id
    aggr.on_span_start(child)

    assert writer.pop() == []
    child.finish()
    assert writer.pop() == []
    parent.finish()
    assert writer.pop() == [parent, child]

    # Parent closes before child
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = parent.trace_id
    child.parent_id = parent.span_id
    aggr.on_span_start(child)

    assert writer.pop() == []
    parent.finish()
    assert writer.pop() == []
    child.finish()
    assert writer.pop() == [parent, child]


@pytest.mark.subprocess(
    parametrize={"DD_TRACE_PARTIAL_FLUSH_MIN_SPANS": ["0", "-1", "-20"]},
    err=b"DD_TRACE_PARTIAL_FLUSH_MIN_SPANS must be >= 1, defaulting to 1\n",
)
def test_config_partial_flush_min_spans_validation():
    """Test that DD_TRACE_PARTIAL_FLUSH_MIN_SPANS < 1 defaults to 1 with warning."""
    from ddtrace import config

    assert config._partial_flush_min_spans == 1


def test_aggregator_partial_flush_0_spans():
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=0)
    aggr.writer = writer

    # Normal usage
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = parent.trace_id
    child.parent_id = parent.span_id
    aggr.on_span_start(child)

    assert writer.pop() == []
    child.finish()
    assert writer.pop() == [child]
    parent.finish()
    assert writer.pop() == [parent]

    # Parent closes before child
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = parent.trace_id
    child.parent_id = parent.span_id
    aggr.on_span_start(child)

    assert writer.pop() == []
    parent.finish()
    assert writer.pop() == [parent]
    assert parent.get_metric("_dd.py.partial_flush") == 1
    child.finish()
    assert writer.pop() == [child]
    # Not a partial flush since the trace size at this point is 1 and we finished the last span
    assert child.get_metric("_dd.py.partial_flush") is None


def test_aggregator_partial_flush_2_spans():
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=2)
    aggr.writer = writer

    # Normal usage
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = parent.trace_id
    child.parent_id = parent.span_id
    aggr.on_span_start(child)

    assert writer.pop() == []
    child.finish()
    assert writer.pop() == []
    parent.finish()
    assert writer.pop() == [parent, child]

    # Parent closes before child
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = parent.trace_id
    child.parent_id = parent.span_id
    aggr.on_span_start(child)

    assert writer.pop() == []
    parent.finish()
    assert writer.pop() == []
    child.finish()
    assert writer.pop() == [parent, child]

    # Partial flush
    parent = Span("parent", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(parent)
    child1 = Span("child1", on_finish=[aggr.on_span_finish])
    child1.trace_id = parent.trace_id
    child1.parent_id = parent.span_id
    aggr.on_span_start(child1)
    child2 = Span("child2", on_finish=[aggr.on_span_finish])
    child2.trace_id = parent.trace_id
    child2.parent_id = parent.span_id
    aggr.on_span_start(child2)

    assert writer.pop() == []
    child1.finish()
    assert writer.pop() == []
    child2.finish()
    assert writer.pop() == [child1, child2]
    assert child1.get_metric("_dd.py.partial_flush") == 2
    assert child2.get_metric("_dd.py.partial_flush") is None
    parent.finish()
    assert writer.pop() == [parent]
    assert parent.get_metric("_dd.py.partial_flush") is None


def test_aggregator_partial_flush_skips_spans_not_yet_counted():
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=1)
    aggr.writer = writer

    root = Span("root", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(root)
    child1 = Span("child1", on_finish=[aggr.on_span_finish])
    child1.trace_id = root.trace_id
    child1.parent_id = root.span_id
    aggr.on_span_start(child1)
    child2 = Span("child2", on_finish=[aggr.on_span_finish])
    child2.trace_id = root.trace_id
    child2.parent_id = root.span_id
    aggr.on_span_start(child2)

    # child2 is mid-finish on another thread: duration_ns is set but its finish callback has not run yet.
    child2.duration_ns = 1
    child1.finish()
    assert writer.pop() == [child1]

    aggr.on_span_finish(child2)
    assert writer.pop() == [child2]

    root.finish()
    assert writer.pop() == [root]


def test_aggregator_unbuffered_span_finish_does_not_flush_open_spans():
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=1)
    aggr.writer = writer

    root = Span("root", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(root)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = root.trace_id
    child.parent_id = root.span_id
    aggr.on_span_start(child)
    # Finishes in this trace without having been buffered by on_span_start.
    unbuffered = Span("unbuffered", on_finish=[aggr.on_span_finish])
    unbuffered.trace_id = root.trace_id

    unbuffered.finish()
    assert writer.pop() == []

    child.finish()
    assert writer.pop() == [child]

    root.finish()
    assert writer.pop() == [root]


@pytest.mark.parametrize(
    "partial_flush_enabled,partial_flush_min_spans",
    [(False, 0), (True, 300)],
)
def test_aggregator_unbuffered_span_finish_does_not_complete_trace(partial_flush_enabled, partial_flush_min_spans):
    # Without a partial flush to clear it, an unbuffered finish must not count toward trace completion.
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=partial_flush_enabled, partial_flush_min_spans=partial_flush_min_spans)
    aggr.writer = writer

    root = Span("root", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(root)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = root.trace_id
    child.parent_id = root.span_id
    aggr.on_span_start(child)
    unbuffered = Span("unbuffered", on_finish=[aggr.on_span_finish])
    unbuffered.trace_id = root.trace_id

    unbuffered.finish()
    child.finish()
    assert writer.pop() == []
    assert root.trace_id in aggr._traces

    root.finish()
    assert writer.pop() == [root, child]


def test_aggregator_duplicate_finish_does_not_flush_open_spans():
    writer = DummyWriter()
    aggr = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=0)
    aggr.writer = writer

    root = Span("root", on_finish=[aggr.on_span_finish])
    aggr.on_span_start(root)
    child = Span("child", on_finish=[aggr.on_span_finish])
    child.trace_id = root.trace_id
    child.parent_id = root.span_id
    aggr.on_span_start(child)

    child.finish()
    aggr.on_span_finish(child)
    assert writer.pop() == []

    root.finish()
    assert writer.pop() == [root, child]


@pytest.mark.subprocess(env={"DD_TRACE_PARTIAL_FLUSH_ENABLED": "true", "DD_TRACE_PARTIAL_FLUSH_MIN_SPANS": "2"})
def test_trace_top_level_span_processor_partial_flushing():
    """Parent span and child span have the same service name"""
    from ddtrace import tracer

    with tracer.trace("parent") as parent:
        with tracer.trace("1") as child1:
            pass
        with tracer.trace("2") as child2:
            pass
        with tracer.trace("3") as child3:
            pass

    # child spans 1 and 2 were partial flushed WITHOUT the parent span in the trace chunk
    assert child1.get_metric("_dd.top_level") is None
    assert child2.get_metric("_dd.top_level") is None

    # child span 3 was partial flushed WITH the parent span in the trace chunk
    assert "_dd.top_level" not in child3.get_metrics()
    assert parent.get_metric("_dd.top_level") == 1


def test_trace_top_level_span_processor_same_service_name(tracer):
    """Parent span and child span have the same service name"""

    with tracer.trace("parent", service="top_level_test") as parent:
        with tracer.trace("child") as child:
            pass

    assert parent.get_metric("_dd.top_level") == 1
    assert "_dd.top_level" not in child.get_metrics()


def test_trace_top_level_span_processor_different_service_name(tracer):
    """Parent span and child span have the different service names"""
    with tracer.trace("parent", service="top_level_test_service") as parent:
        with tracer.trace("child", service="top_level_test_service2") as child:
            pass

    assert parent.get_metric("_dd.top_level") == 1
    assert child.get_metric("_dd.top_level") == 1


def test_apm_opt_out_tags_all_spans(tracer):
    """When APM tracing is disabled (apm_opt_out), _dd.apm.enabled:0 must be set on
    every span, not only on the local root span. This ensures child/inferred services
    (e.g. sibling service entry spans created for HTTP client calls) are also tagged so
    the backend meters all services in the trace as alive.
    """
    processor = TraceSamplingProcessor(False, [], True)
    switch_out_trace_sampling_processor(tracer, processor)

    with tracer.trace("root", service="svc") as root:
        with tracer.trace("same_service_child", service="svc") as same_service_child:
            pass
        with tracer.trace("other_service_child", service="other_svc") as other_service_child:
            pass

    assert root.get_metric("_dd.apm.enabled") == 0
    assert same_service_child.get_metric("_dd.apm.enabled") == 0
    assert other_service_child.get_metric("_dd.apm.enabled") == 0


def test_trace_top_level_span_processor_orphan_span(tracer):
    """Trace chuck does not contain parent span"""

    with tracer.trace("parent") as parent:
        pass

    with tracer.start_span("orphan span", child_of=parent) as orphan_span:
        pass

    # top_level in orphan_span should not be set as implicitly it is false
    assert orphan_span.get_metric("_dd.top_level") is None


@pytest.mark.parametrize(
    "trace_id",
    [
        2**128 - 1,
        2**64 + 1,
        2**96 - 1,
    ],
)
def test_trace_128bit_processor(trace_id, tracer):
    """
    When 128bit trace ids are generated, ensure the TraceTagsProcessor tags stores
    the higher order bits on the chunk root span.
    """
    ctx = Context(trace_id=trace_id, span_id=2**64 - 1)
    spans = [Span("hello", trace_id=ctx.trace_id, context=ctx, parent_id=ctx.span_id) for _ in range(10)]

    spans = TraceTagsProcessor(apm_opt_out=False).process_trace(spans)

    chunk_root = spans[0]
    assert chunk_root.trace_id == ctx.trace_id
    assert chunk_root.trace_id >= 2**64
    assert chunk_root._get_str_attribute(HIGHER_ORDER_TRACE_ID_BITS) == f"{chunk_root.trace_id >> 64:016x}"


@pytest.mark.parametrize("apm_opt_out", [False, True])
def test_trace_tags_processor_opt_out_shadows_single_span_tagging(tracer, apm_opt_out):
    """Standalone opt-out shadows the stats preference for single-span tag mirroring.

    Single-sampled spans only outlive their dropped root when stats are actually
    computed, so TraceTagsProcessor must not mirror the trace tags onto them while
    opted out, and must when stats are active.
    """
    ctx = Context(trace_id=1, span_id=1)
    root = Span("root", trace_id=ctx.trace_id, context=ctx)
    single_sampled = Span("child", trace_id=ctx.trace_id, context=ctx, parent_id=ctx.span_id)
    single_sampled._set_attribute(_SINGLE_SPAN_SAMPLING_MECHANISM, SamplingMechanism.SPAN_SAMPLING_RULE)

    with override_global_config(dict(_trace_compute_stats=True)):
        TraceTagsProcessor(apm_opt_out=apm_opt_out).process_trace([root, single_sampled])

    assert root.get_tag("language") == "python"
    if apm_opt_out:
        assert single_sampled.get_tag("language") is None
    else:
        assert single_sampled.get_tag("language") == "python"


@pytest.mark.subprocess(
    env={
        "DD_CIVISIBILITY_ENABLED": "false",
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true",
    }
)
def test_span_creation_metrics():
    """Each span start/finish records a spans_created/spans_finished telemetry point directly, with
    no in-Python batching (the native worker aggregates the points). The integration_name tag is
    resolved at that moment, so a component set during the span is only reflected at finish.
    """
    from unittest import mock

    from ddtrace.internal.telemetry.metrics import MetricRecorder
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter

    tracer._span_aggregator.writer = DummyWriter()

    # autospec keeps self in the recorded args (the recorder is __slots__-ed, so a per-instance
    # patch is not possible). A recorder is bound to one metric *and* one tag set, so both the
    # created/finished split and the integration name are read off the recorder itself.
    with mock.patch.object(MetricRecorder, "add", autospec=True) as mock_add:
        for _ in range(300):
            tracer.trace("span").finish()

        # component is set after the span starts, so it is only reflected at finish time
        with tracer.trace("span") as span:
            span.set_tag("component", "custom")

    def _integration_name(recorder):
        return dict(recorder._tags)["integration_name"]

    created = [_integration_name(c.args[0]) for c in mock_add.call_args_list if c.args[0]._name == "spans_created"]
    finished = [_integration_name(c.args[0]) for c in mock_add.call_args_list if c.args[0]._name == "spans_finished"]

    # One spans_created point per started span; integration_name is "datadog" (component unset at start)
    assert created == ["datadog"] * 301
    # One spans_finished point per finished span; the last span reports integration_name "custom"
    assert finished == ["datadog"] * 300 + ["custom"]


@pytest.mark.subprocess(
    env={
        "DD_CIVISIBILITY_ENABLED": "false",
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true",
    }
)
def test_span_dropped_metrics():
    """Each trace dropped by a processor records a spans_dropped point as it happens.

    There is no in-Python batching left to flush on shutdown - the native worker aggregates the
    points - so the drops arrive one per trace, carrying that trace's dropped span count.
    """
    from unittest import mock

    from ddtrace.internal.telemetry.metrics import MetricRecorder
    from ddtrace.trace import TraceFilter
    from ddtrace.trace import tracer

    class DropAllFilter(TraceFilter):
        def process_trace(self, trace):
            return None

    tracer.configure(trace_processors=[DropAllFilter()])

    # autospec keeps self in the recorded args, so spans_dropped points can be told apart from
    # the spans_created/spans_finished ones by the recorder they were recorded against.
    with mock.patch.object(MetricRecorder, "add", autospec=True) as mock_add:
        for _ in range(250):
            tracer.trace("span").finish()

    dropped = [c for c in mock_add.call_args_list if c.args[0]._name == "spans_dropped"]
    assert [c.args[1] for c in dropped] == [1] * 250
    assert all(dict(c.args[0]._tags)["reason"] == "trace_processor" for c in dropped)


def test_changing_tracer_sampler_changes_tracesamplingprocessor_sampler(tracer):
    """Changing the tracer sampler should change the sampling processor's sampler"""
    # get processor
    sampling_processor = tracer._span_aggregator.sampling_processor
    assert sampling_processor.sampler is tracer._sampler

    new_sampler = mock.Mock()
    tracer._sampler = new_sampler

    assert sampling_processor.sampler is new_sampler


def test_single_span_sampling_processor(tracer):
    """Test that single span sampling tags are applied to spans that should get sampled"""
    rule_1 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=1.0, max_per_second=-1)
    rules = [rule_1]
    sampling_processor = TraceSamplingProcessor(False, rules, False)
    sampling_processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, sampling_processor)

    span = traced_function(tracer)

    assert_span_sampling_decision_tags(span)


def test_single_span_sampling_processor_match_second_rule(tracer):
    """Test that single span sampling rule is applied if the first rule does not match, but a later one does"""

    rule_1 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=1.0, max_per_second=-1)
    rule_2 = SpanSamplingRule(service="test_service2", name="test_name2", sample_rate=1.0, max_per_second=-1)
    rules = [rule_1, rule_2]
    processor = TraceSamplingProcessor(False, rules, False)
    processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, processor)

    span = traced_function(tracer, name="test_name2", service="test_service2")

    assert_span_sampling_decision_tags(span)


def test_single_span_sampling_processor_rule_order_drop(tracer):
    """Test that single span sampling rules are applied in an order and
    will only be applied if earlier rules have not been
    """

    rule_1 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=0, max_per_second=-1)
    rule_2 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=1.0, max_per_second=-1)
    rules = [rule_1, rule_2]
    processor = TraceSamplingProcessor(False, rules, False)
    processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, processor)

    span = traced_function(tracer)

    assert_span_sampling_decision_tags(span, sample_rate=None, mechanism=None, limit=None)


def test_single_span_sampling_processor_rule_order_keep(tracer):
    """Test that single span sampling rules are applied in an order
    and will not be applied if an earlier rule has been
    """

    rule_1 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=1.0, max_per_second=-1)
    rule_2 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=0, max_per_second=-1)
    rules = [rule_1, rule_2]
    processor = TraceSamplingProcessor(False, rules, False)
    processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, processor)

    span = traced_function(tracer)

    assert_span_sampling_decision_tags(span)


@pytest.mark.parametrize(
    "span_sample_rate_rule, expected_span_sample_rate_tag, mechanism, trace_sampling_priority",
    [
        (0, None, None, AUTO_KEEP),  # Span sample rate is 0, but the tracer is going to keep it
        (0, None, None, USER_KEEP),  # Span sample rate is 0, but the user is going to keep it
        (0, None, None, AUTO_REJECT),  # The tracer will try to drop the span, the span sampling rule will not keep it
        (0, None, None, USER_REJECT),  # The user will try to drop the span, the span sampling rule will not keep it
        # The tracer will try to drop the span, but span sampling will keep it
        (1, 1, SamplingMechanism.SPAN_SAMPLING_RULE, AUTO_REJECT),
        # The user will try to drop the span, but span sampling will keep it
        (1, 1, SamplingMechanism.SPAN_SAMPLING_RULE, USER_REJECT),
        # Span sample rate is 1, but the tracer is going to keep it so span sampling tags will not be applied
        (1, None, None, AUTO_KEEP),
        # Span sample rate is 1, but the user is going to keep it so span sampling tags will not be applied
        (1, None, None, USER_KEEP),
    ],
)
def test_single_span_sampling_processor_w_tracer_sampling(
    tracer, span_sample_rate_rule, expected_span_sample_rate_tag, mechanism, trace_sampling_priority
):
    """Test how the single span sampler interacts with the trace sampler"""

    rule_1 = SpanSamplingRule(
        service="test_service", name="test_name", sample_rate=span_sample_rate_rule, max_per_second=-1
    )
    rules = [rule_1]
    processor = TraceSamplingProcessor(False, rules, False)
    processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, processor)

    span = traced_function(tracer, trace_sampling_priority=trace_sampling_priority)

    assert_span_sampling_decision_tags(
        span,
        sample_rate=expected_span_sample_rate_tag,
        mechanism=mechanism,
        trace_sampling_priority=trace_sampling_priority,
    )


def test_single_span_sampling_processor_w_tracer_sampling_after_processing(tracer):
    """Since the root span has MANUAL_KEEP_KEY set and the child span has not yet run through
    the TraceSamplingProcessor, the child span will have the manual keep in its context and therefore skip single span
    sampling. This leads to span sampling rates matching the reality of what span sampling
    is responsible for sampling.
    """
    rule_1 = SpanSamplingRule(name="child", sample_rate=1.0, max_per_second=-1)
    rules = [rule_1]
    processor = TraceSamplingProcessor(False, rules, False)
    processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, processor)
    root = tracer.trace("root")

    # When trace sampling marks it as a drop
    root.context.sampling_priority = AUTO_REJECT
    assert root.context.sampling_priority <= 0

    # Child is checked against the span sampling rules, and then is kept
    child = tracer.trace("child")
    child.finish()
    tracer.flush()

    # The trace is updated to be a keep, but we already span sampled child
    root._override_sampling_decision(USER_KEEP)
    root.finish()
    assert_span_sampling_decision_tags(child, None, None, None)
    assert child.context.sampling_priority == USER_KEEP


def test_single_span_sampling_processor_no_rules(tracer):
    """Test that single span sampling rules aren't applied if a span is already going to be sampled by trace sampler"""

    span = traced_function(tracer, trace_sampling_priority=AUTO_KEEP)

    assert_span_sampling_decision_tags(
        span,
        sample_rate=None,
        mechanism=None,
        limit=None,
        trace_sampling_priority=AUTO_KEEP,
    )


def test_single_span_sampling_processor_w_stats_computation(tracer):
    """Test that span processor does not modify the sampling priority when stats computation is enabled"""
    rule_1 = SpanSamplingRule(service="test_service", name="test_name", sample_rate=1.0, max_per_second=-1)
    rules = [rule_1]
    processor = TraceSamplingProcessor(True, rules, False)
    processor.sampler.rules = [TraceSamplingRule(sample_rate=0.0)]
    switch_out_trace_sampling_processor(tracer, processor)

    span = traced_function(tracer)

    assert_span_sampling_decision_tags(span, trace_sampling_priority=AUTO_REJECT)


def traced_function(tracer, name="test_name", service="test_service", trace_sampling_priority=0):
    with tracer.trace(name) as span:
        # If the trace sampler samples the trace, then we shouldn't add the span sampling tags
        span.context.sampling_priority = trace_sampling_priority

        span.service = service
    return span


def assert_span_sampling_decision_tags(
    span, sample_rate=1.0, mechanism=SamplingMechanism.SPAN_SAMPLING_RULE, limit=None, trace_sampling_priority=None
):
    assert span.get_metric(_SINGLE_SPAN_SAMPLING_RATE) == sample_rate
    assert span.get_metric(_SINGLE_SPAN_SAMPLING_MECHANISM) == mechanism
    assert span.get_metric(_SINGLE_SPAN_SAMPLING_MAX_PER_SEC) == limit

    if trace_sampling_priority is not None:
        assert span.get_metric(_SAMPLING_PRIORITY_KEY) == trace_sampling_priority


def switch_out_trace_sampling_processor(tracer, sampling_processor):
    tracer._span_aggregator.sampling_processor = sampling_processor


def test_endpoint_call_counter_processor():
    """ProfilingSpanProcessor collects information about endpoints for profiling"""
    spanA = Span("spanA", resource="a", span_type=SpanTypes.WEB)
    spanA._local_root = spanA
    spanB = Span("spanB", resource="b", span_type=SpanTypes.WEB)
    spanB._local_root = spanB
    spanNonWeb = Span("spanNonWeb", resource="c", span_type=SpanTypes.WORKER)
    spanNonLocalRoot = Span("spanNonLocalRoot", resource="d")

    processor = EndpointCallCounterProcessor()
    processor.enable()

    processor.on_span_finish(spanA)
    processor.on_span_finish(spanA)
    processor.on_span_finish(spanB)
    processor.on_span_finish(spanNonWeb)
    processor.on_span_finish(spanNonLocalRoot)

    assert processor.reset()[0] == {"a": 2, "b": 1}
    # Make sure data has been cleared
    assert processor.reset()[0] == {}


def test_endpoint_call_counter_processor_disabled():
    """ProfilingSpanProcessor is disabled by default"""
    spanA = Span("spanA", resource="a", span_type=SpanTypes.WEB)
    spanA._local_root = spanA

    processor = EndpointCallCounterProcessor()

    processor.on_span_finish(spanA)

    assert processor.reset()[0] == {}


def test_endpoint_call_counter_processor_disable():
    """Disabling the processor drops what it counted and stops counting"""
    spanA = Span("spanA", resource="a", span_type=SpanTypes.WEB)
    spanA._local_root = spanA

    processor = EndpointCallCounterProcessor()
    processor.enable()
    processor.on_span_finish(spanA)

    processor.disable()
    processor.on_span_finish(spanA)

    assert processor.reset() == ({}, {})


def test_endpoint_call_counter_processor_real_tracer(tracer):
    tracer._endpoint_call_counter_span_processor.enable()

    with tracer.trace("parent", service="top_level_test_service", resource="a", span_type=SpanTypes.WEB):
        with tracer.trace("child", service="top_level_test_service2"):
            # Non root spans are ignores
            with tracer.trace("parent", service="top_level_test_service", resource="ignored", span_type=SpanTypes.WEB):
                pass

    with tracer.trace("parent", service="top_level_test_service", resource="a", span_type=SpanTypes.WEB):
        pass

    with tracer.trace("parent", service="top_level_test_service", resource="b", span_type=SpanTypes.WEB):
        pass

    # Non web spans are ignored
    with tracer.trace("parent", service="top_level_test_service", resource="ignored", span_type=SpanTypes.HTTP):
        pass

    assert tracer._endpoint_call_counter_span_processor.reset()[0] == {"a": 2, "b": 1}


def test_trace_tag_processor_adds_chunk_root_tags(tracer):
    with tracer.trace("parent") as parent:
        with tracer.trace("child") as child:
            pass

    # test that parent span gets required chunk root span tags and child does not get language tag
    assert parent.get_tag("language") == "python"
    assert child.get_tag("language") is None


def test_trace_tag_processor_no_language_tag_otel_semantics_enabled(tracer):
    # When DD_TRACE_OTEL_SEMANTICS_ENABLED=true, TraceTagsProcessor must NOT set the "language" tag
    with mock.patch.object(ddtrace.config, "_otel_trace_semantics_enabled", True):
        with tracer.trace("parent") as parent:
            pass

    assert parent.get_tag("language") is None


def test_register_unregister_span_processor(tracer):
    class TestProcessor(SpanProcessor):
        def on_span_start(self, span):
            span.set_tag("on_start", "ok")

        def on_span_finish(self, span):
            span.set_tag("on_finish", "ok")

    tp = TestProcessor()
    tp.register()

    with tracer.trace("test") as span:
        assert span.get_tag("on_start") == "ok"
    assert span.get_tag("on_finish") == "ok"

    tp.unregister()

    with tracer.trace("test") as span:
        assert span.get_tag("on_start") is None
    assert span.get_tag("on_finish") is None


@pytest.mark.parametrize("agentless", [False, True])
def test_configure_agentless_writer_releases_an_unstarted_exporter(agentless):
    """Swapping away from a writer that never started must still release its native exporter.

    A writer that never started, e.g. in sync mode, has its exporter built in __init__, so stop()
    raises ServiceStatusError and the periodic-thread teardown is a no-op -- without an explicit
    release, every enable/disable cycle would leak an exporter and its telemetry subscription.
    """
    from ddtrace._trace.processor import SpanAggregator

    tags = {"team": "core", "region": "us1", "workers": 7, 1: "invalid-key"}
    with (
        override_global_config(dict(_trace_agentless_enabled=agentless, _dd_api_key="an-api-key")),
        # Keep the writers from starting, as in sync mode.
        mock.patch("ddtrace.internal.writer.writer.start_writer"),
    ):
        aggregator = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=1, tracer_tags=tags)
        old_writer = aggregator.writer
        assert old_writer.agentless is agentless
        assert old_writer.status is ServiceStatus.STOPPED, "writer should not have started yet"

        try:
            with mock.patch.object(type(old_writer), "shutdown_exporter", autospec=True) as shutdown:
                assert aggregator.configure_agentless_writer(not agentless) is True

            assert shutdown.called, "the unstarted writer's exporter was never released"
            assert aggregator.writer.agentless is not agentless
            assert aggregator.writer._resource_attributes == {"team": "core", "region": "us1"}
        finally:
            try:
                aggregator.writer.stop()
            except ServiceStatusError:
                pass


def test_resource_tags_update_during_writer_recreation():
    writer = NativeWriter(
        "http://localhost:8126", otlp_endpoint="http://localhost:4318/v1/traces", resource_attributes={"team": "core"}
    )
    with mock.patch("ddtrace._trace.processor.create_trace_writer", return_value=writer):
        aggregator = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=1)
    recreate = writer._recreate

    def update_during_recreation(*args, **kwargs):
        replacement = recreate(*args, **kwargs)
        aggregator._set_resource_attributes({"team": "updated"})
        return replacement

    try:
        with mock.patch.object(writer, "_recreate", side_effect=update_during_recreation):
            aggregator.reset()
        assert aggregator.writer is not writer
        assert aggregator.writer._resource_attributes == {"team": "updated"}
    finally:
        aggregator.writer.shutdown_exporter()


@pytest.mark.parametrize("otlp_endpoint", [None, "http://localhost:4318/v1/traces"])
def test_resource_tags_update_does_not_wait_for_export(otlp_endpoint):
    writer = NativeWriter("http://localhost:8126", otlp_endpoint=otlp_endpoint, resource_attributes={"team": "core"})
    with mock.patch("ddtrace._trace.processor.create_trace_writer", return_value=writer):
        aggregator = SpanAggregator(partial_flush_enabled=False, partial_flush_min_spans=1)
    update = Thread(target=aggregator._set_resource_attributes, args=({"team": "updated"},))
    try:
        with writer._exporter_lock:
            update.start()
            update.join(timeout=2)
            assert not update.is_alive(), "Tag updates waited for the exporter while holding the aggregation lock"
        assert writer._resource_attributes == {"team": "updated"}
    finally:
        update.join(timeout=2)
        writer.shutdown_exporter()
