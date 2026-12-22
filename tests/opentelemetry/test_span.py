# Opentelemetry Tracer shim Unit Tests
import logging
from unittest.mock import patch

from opentelemetry.trace import Link
from opentelemetry.trace import SpanKind as OtelSpanKind
from opentelemetry.trace import set_span_in_context
from opentelemetry.trace.span import NonRecordingSpan
from opentelemetry.trace.span import SpanContext
from opentelemetry.trace.span import TraceFlags
from opentelemetry.trace.span import TraceState
from opentelemetry.trace.status import Status as OtelStatus
from opentelemetry.trace.status import StatusCode as OtelStatusCode
import pytest

from ddtrace import config
from ddtrace._trace.otel.sampling import _random_value
from ddtrace.constants import MANUAL_DROP_KEY
from ddtrace.internal.constants import W3C_TRACEPARENT_KEY
from ddtrace.internal.constants import W3C_TRACESTATE_KEY
from ddtrace.internal.opentelemetry.span import Span


@pytest.mark.snapshot(wait_for_num_traces=3)
def test_otel_span_attributes(oteltracer):
    with oteltracer.start_span("otel-string-tags") as span1:
        span1.set_attribute("service.name", "moons-service-str")
        span1.set_attribute("unicode_tag", "ustr")
        # b"bytes_tag" is ignored by dd_span.set_tag()
        span1.set_attribute(b"bytes_tag", b"bstr")
        span1.set_attribute(r"real_string_tag", r"rstr")
        span1.set_attributes({"tag1": "one", "tag2": "two", "tag3": "3"})

    with oteltracer.start_span("otel-numerical-tags") as span2:
        span2.set_attribute("service.name", "moons-service-num")
        span2.set_attribute("int_tag", 1)
        span2.set_attribute("float_tag", 2.111)
        span2.set_attributes({"tag1": 1, "tag2": 2, "tag3": 3.1415})
        span2.end()

    with oteltracer.start_span("otel-list-tags") as span:
        span.set_attribute("moon1", [1, 2, 3])
        span.set_attribute("moon", [True, 2, ["hello", 4, ["5", "6asda"]]])
        span.set_attribute("sunk", (1, 2, 3))
        span.set_attribute("teardrop68", {1, 2, 3})
        span.set_attribute("gamer421", frozenset({1, 2, 3}))

    # Attributes should not be set on a closed span
    for span in [span1, span2]:
        span.set_attribute("should_not_be_set", "attributes can not be added after a span is ended")


@pytest.mark.parametrize("semantics_enabled", [False, True])
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "key,value,tag,metric",
    [
        ("customer", "premium", "premium", None),
        ("customer", "\u2603", "\u2603", None),
        ("count", 2, None, 2),
        ("ratio", 0.5, None, 0.5),
        ("flag", True, None, 1),
        ("flag", False, None, 0),
        ("customer", b"premium", "premium", None),
        ("http.status_code", 201, "201", None),
    ],
)
def test_otel_scalar_attribute_compatibility(oteltracer, semantics_enabled, batch, key, value, tag, metric):
    with patch.object(config, "_otel_trace_semantics_enabled", semantics_enabled):
        with oteltracer.start_span("operation") as span:
            if batch:
                span.set_attributes({key: value})
            else:
                span.set_attribute(key, value)
            assert span._ddspan.get_tag(key) == tag
            assert span._ddspan.get_metric(key) == metric


@pytest.mark.snapshot(wait_for_num_traces=2)
def test_otel_span_events(oteltracer):
    with oteltracer.start_span("webpage.load") as span1:
        span1.add_event(
            "Web page unresponsive", {"error.code": "403", "unknown values": [1, ["h", "a", [False]]]}, 1714536311886
        )

    with oteltracer.start_span("web.response") as span2:
        # Pass explicit timestamp (µs) to ensure consistent snapshot values; OTel converts µs → ns (*1000)
        span2.add_event("Web page loaded", timestamp=1714537311986)
        span2.add_event(
            "Button changed color",
            {"colors": [112, 215, 70], "response.time": 134.3, "success": True},
            timestamp=1714537311986,
        )

    span1.add_event("Event on finished span, event will be ignored")
    span2.add_event("Event on finished span, event won't be added")


@pytest.mark.snapshot(wait_for_num_traces=1)
@pytest.mark.parametrize(
    "override",
    [
        ("operation.name", "operation-override"),
        ("service.name", "service-override"),
        ("resource.name", "resource-override"),
        ("span.type", "type-override"),
        ("http.response.status_code", 200),
    ],
)
def test_otel_span_attributes_overrides(oteltracer, override):
    otel, value = override
    with oteltracer.start_span(f"set-{otel}") as span:
        span.set_attribute(otel, value)


@pytest.mark.snapshot(wait_for_num_traces=5)
def test_otel_span_kind(oteltracer):
    with oteltracer.start_span("otel-client", kind=OtelSpanKind.CLIENT):
        pass
    with oteltracer.start_span("otel-server", kind=OtelSpanKind.SERVER):
        pass
    with oteltracer.start_span("otel-producer", kind=OtelSpanKind.PRODUCER):
        pass
    with oteltracer.start_span("otel-consumer", kind=OtelSpanKind.CONSUMER):
        pass
    with oteltracer.start_span("otel-internal", kind=OtelSpanKind.INTERNAL):
        pass


def test_otel_span_status_with_status_obj(oteltracer, caplog):
    with oteltracer.start_span("otel-unset") as unsetspan:
        unsetspan.set_status(OtelStatus(OtelStatusCode.UNSET, "is unset"))
        assert unsetspan._ddspan.error == 0
        assert "is unset" not in unsetspan._ddspan.get_tags().values()

    with oteltracer.start_span("otel-ok") as okspan:
        okspan.set_status(OtelStatus(OtelStatusCode.OK, "ok was set"))
        assert okspan._ddspan.error == 0
        assert "ok was set" not in okspan._ddspan.get_tags().values()

    with oteltracer.start_span("otel-error") as errspan:
        errspan.set_status(OtelStatus(OtelStatusCode.ERROR, "error message for otel span"))
        assert errspan._ddspan.error == 1
        assert errspan._ddspan.get_tag("error.message") in "error message for otel span"

    with oteltracer.start_span("otel-error-dup-description") as errspan_dup_des:
        with caplog.at_level(logging.DEBUG):
            errspan_dup_des.set_status(
                OtelStatus(OtelStatusCode.ERROR, "main otel err message"), "ot_duplicate_message"
            )
        assert errspan_dup_des._ddspan.error == 1
        assert errspan_dup_des._ddspan.get_tag("error.message") in "main otel err message"
        assert (
            "Conflicting descriptions detected. The following description will not be set "
            "on the otel-error-dup-description span: ot_duplicate_message. Ensure `Span.set_status(...)` "
            "is called with `(Status(status_code, description), None)` or `(status_code, description)`" in caplog.text
        )

    with oteltracer.start_span("set-status-on-otel-span") as span1:
        pass

    # can not update status on closed span
    assert span1._ddspan.error == 0
    span1.set_status(OtelStatus(OtelStatusCode.ERROR, "error message for otel span"))
    assert span1._ddspan.error == 0
    assert span1._ddspan.get_tag("error.message") is None


def test_otel_span_status_with_status_code(oteltracer):
    with oteltracer.start_span("otel-unset") as unsetspan:
        unsetspan.set_status(OtelStatusCode.UNSET, "is unset")
        assert unsetspan._ddspan.error == 0
        assert "is unset" not in unsetspan._ddspan.get_tags().values()

    with oteltracer.start_span("otel-ok") as okspan:
        okspan.set_status(OtelStatusCode.OK, "otel is okay")
        assert okspan._ddspan.error == 0
        assert "otel is okay" not in okspan._ddspan.get_tags().values()

    with oteltracer.start_span("otel-error") as errspan:
        errspan.set_status(OtelStatusCode.ERROR, "error message for otel span")
        assert errspan._ddspan.error == 1
        assert errspan._ddspan.get_tag("error.message") == "error message for otel span"

    with oteltracer.start_span("set-status-code-on-otel-span") as span2:
        pass
    # can not update status on closed span
    assert span2._ddspan.error == 0
    span2.set_status(OtelStatusCode.ERROR, "some otel error message")
    assert span2._ddspan.error == 0
    assert span2._ddspan.get_tag("error.message") is None


def test_set_status_error_with_description_overwrites_error_msg(oteltracer):
    """Non-compat mode: set_status(ERROR) with a description updates ERROR_MSG."""
    with oteltracer.start_span("otel-error-with-desc") as span:
        span.set_status(OtelStatusCode.ERROR, "first message")
        assert span._ddspan.get_tag("error.message") == "first message"
        span.set_status(OtelStatusCode.ERROR, "second message")
        assert span._ddspan.error == 1
        assert span._ddspan.get_tag("error.message") == "second message"


def test_set_status_error_without_description_does_not_overwrite_error_msg(oteltracer):
    """Non-compat mode: set_status(ERROR) without description leaves existing ERROR_MSG unchanged."""
    with oteltracer.start_span("otel-error-no-desc") as span:
        span.set_status(OtelStatusCode.ERROR, "original message")
        assert span._ddspan.get_tag("error.message") == "original message"
        # Second set_status with no description should NOT overwrite the existing error.message
        span.set_status(OtelStatusCode.ERROR)
        assert span._ddspan.error == 1
        assert span._ddspan.get_tag("error.message") == "original message"


def test_set_status_error_with_description_in_compat_mode_overwrites_error_msg(oteltracer):
    """Compat mode: set_status(ERROR) with description updates ERROR_MSG to that description."""
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("otel-error-compat-desc") as span:
            span.set_status(OtelStatusCode.ERROR, "first message")
            assert span._ddspan.get_tag("error.message") == "first message"
            span.set_status(OtelStatusCode.ERROR, "second message")
            assert span._ddspan.error == 1
            assert span._ddspan.get_tag("error.message") == "second message"


def test_set_status_error_without_description_in_compat_mode_removes_error_msg(oteltracer):
    """Compat mode: set_status(ERROR) without description removes ERROR_MSG even if previously set."""
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("otel-error-compat-no-desc") as span:
            span.set_status(OtelStatusCode.ERROR, "original message")
            assert span._ddspan.get_tag("error.message") == "original message"
            # Second set_status with no description should REMOVE error.message in compat mode
            span.set_status(OtelStatusCode.ERROR)
            assert span._ddspan.error == 1
            assert span._ddspan.get_tag("error.message") is None


def test_otel_add_event(oteltracer):
    with oteltracer.start_span("otel-client") as client:
        client.add_event("no op event", dict(), 1671826913)
        client.add_event("no op event", {"hi": "monkey"}, None)
    assert client._ddspan.error == 0


def test_otel_update_span_name(oteltracer):
    with oteltracer.start_span("otel-server") as server:
        assert server._ddspan.name == "otel-server"
        server.update_name("renamed-otel-server")
    assert server._ddspan.resource == "renamed-otel-server"


def test_otel_span_is_recording(oteltracer):
    with oteltracer.start_span("otel1") as span:
        assert span.is_recording() is True
    assert span.is_recording() is False


def test_otel_span_end(oteltracer):
    start_time_ns = 1680522337 * 1e9
    duration_sec = 11
    end_time_ns = start_time_ns + duration_sec * 1e9

    span = oteltracer.start_span("otel1", start_time=start_time_ns)
    span.end(end_time_ns)
    assert span._ddspan.duration == duration_sec
    # Span.end() should be set once, all subsecquent calls should be noops
    span.end()
    span.end(end_time_ns + 1_0000_000)
    span.end(end_time_ns + 100_0000_000)
    assert span._ddspan.duration == duration_sec


def test_otel_span_exception_handling(oteltracer):
    with pytest.raises(Exception, match="Sorry Friend, I failed you"):
        with oteltracer.start_span("otel1") as span:
            raise Exception("Sorry Friend, I failed you")

    assert span._ddspan.error == 1
    assert span._ddspan._get_str_attribute("error.message") == "Sorry Friend, I failed you"
    assert span._ddspan._get_str_attribute("error.type") == "builtins.Exception"
    assert span._ddspan._get_str_attribute("error.stack") is not None


def test_otel_get_span_context(oteltracer):
    otelspan = oteltracer.start_span("otel-server")
    otelspan.end()

    span_context = otelspan.get_span_context()
    assert span_context.trace_id == otelspan._ddspan.trace_id
    assert span_context.span_id == otelspan._ddspan.span_id
    # A ddtrace.opentelemetry._span can never be remote.
    # opentelemetry.trace.NonRecordingSpan is used to represent a "remote span".
    assert span_context.is_remote is False
    # By default ddtrace set sampled=True for all spans
    assert span_context.trace_flags == TraceFlags.SAMPLED
    # Default tracestate values set on all Datadog Spans
    assert (
        span_context.trace_state.to_header()
        == f"dd=p:{span_context.span_id:016x};s:1;t.dm:-0,ot=rv:{_random_value(span_context.trace_id):014x};th:0"
    )


def test_otel_get_span_context_with_multiple_tracesates(oteltracer):
    otelspan = oteltracer.start_span("otel-server")
    otelspan._ddspan.context._meta["_dd.p.congo"] = "t61rcWkgMzE"
    otelspan._ddspan.context._meta["_dd.p.some_val"] = "tehehe"
    otelspan.end()

    span_context = otelspan.get_span_context()
    assert span_context.trace_state.to_header() == (
        f"dd=p:{span_context.span_id:016x};s:1;t.dm:-0;t.congo:t61rcWkgMzE;"
        f"t.some_val:tehehe,ot=rv:{_random_value(span_context.trace_id):014x};th:0"
    )


def test_otel_get_span_context_with_default_trace_state(oteltracer):
    with oteltracer.start_span("otel-server") as otelspan:
        otelspan.set_attribute(MANUAL_DROP_KEY, "")

        span_context = otelspan.get_span_context()
        assert span_context.trace_flags == TraceFlags.DEFAULT


@pytest.mark.parametrize(("sampling_priority", "expected_flags"), [(0, 0x2), (1, 0x3)])
@pytest.mark.parametrize(("version", "future_fields"), [("00", ""), ("01", "-what-the-future-looks-like")])
def test_otel_get_span_context_preserves_inherited_random_trace_id_flag(
    oteltracer, sampling_priority, expected_flags, version, future_fields
):
    otelspan = oteltracer.start_span("otel-server")
    context = otelspan._ddspan.context
    context.sampling_priority = sampling_priority
    context._meta[W3C_TRACEPARENT_KEY] = f"{version}-{context.trace_id:032x}-{context.span_id:016x}-03{future_fields}"
    context._meta[W3C_TRACESTATE_KEY] = "ot=th:8"

    span_context = otelspan.get_span_context()

    assert span_context.trace_flags == TraceFlags(expected_flags)
    assert "ot=th:8" in span_context.trace_state.to_header()


def test_otel_child_span_context_reflects_root_sampling_decision(oteltracer):
    """A child span surfaces the sampling decision made on its local root.

    A child span's Datadog context is built lazily as a copy of its parent's that shares the
    trace-level ``_metrics`` (where sampling priority lives) by reference. get_span_context()
    makes the sampling decision on the local root the first time it is read; because the child
    shares that ``_metrics`` dict, the decision is visible through the child's context. Assert
    the child reports a consistent, non-None sampling decision matching the root.
    """
    with oteltracer.start_as_current_span("otel-root") as root_span:
        with oteltracer.start_as_current_span("otel-child") as child_span:
            # Read the child first: this samples the local root and records the decision in the
            # trace-level metrics shared with the child's lazily-built context.
            child_context = child_span.get_span_context()
            root_context = root_span.get_span_context()

            assert child_context.trace_id == root_context.trace_id
            # A concrete (non-None) sampling decision is visible through the child's context.
            assert child_span._ddspan.context.sampling_priority is not None
            # The child and root agree on the sampling decision (shared trace-level metrics).
            assert child_context.trace_flags == root_context.trace_flags
            assert child_context.trace_flags == TraceFlags.SAMPLED


@pytest.mark.parametrize("trace_flags", [TraceFlags.SAMPLED, TraceFlags.DEFAULT])
@pytest.mark.parametrize("trace_state", [TraceState.from_header(["rojo=00f067aa0ba902b7,congo=t61rcWkgMzE"]), None])
def test_otel_span_with_remote_parent(oteltracer, trace_flags, trace_state):
    remote_context = SpanContext(12345, 67890, True, trace_flags, trace_state)
    remote_span = NonRecordingSpan(remote_context)

    with oteltracer.start_as_current_span("otel-span", context=set_span_in_context(remote_span)) as child_span:
        child_context = child_span.get_span_context()
        assert child_context.trace_id == remote_context.trace_id
        assert child_span._ddspan.parent_id == remote_context.span_id
        assert child_context.is_remote is False  # parent_context.is_remote is True
        assert child_context.trace_flags == remote_context.trace_flags
        assert remote_context.trace_state.to_header() in child_context.trace_state.to_header()


def test_otel_span_interoperability(oteltracer):
    """Ensures that opentelemetry spans can be converted to ddtrace spans"""
    # Start an otel span
    with oteltracer.start_span(
        "test-span-interop",
        links=[Link(SpanContext(1, 2, False, None, None))],
        kind=OtelSpanKind.CLIENT,
        attributes={"start_span_tag": "start_span_val"},
        start_time=1713118129,
        record_exception=False,
        set_status_on_exception=False,
    ) as otel_span_og:
        # Creates a new otel span from the underlying datadog span
        otel_span_clone = Span(otel_span_og._ddspan)
        # Ensure all properties are consistent
        assert otel_span_clone.__dict__ == otel_span_og.__dict__


def test_otel_span_attribute_remapping_default(oteltracer):
    """DD_TRACE_OTEL_SEMANTICS_ENABLED=false (default): OTel attributes are remapped to DD names."""
    with oteltracer.start_span("test-remapping") as span:
        span.set_attribute("http.response.status_code", 200)
        assert span._ddspan.get_tag("http.status_code") == "200"
        assert span._ddspan.get_tag("http.response.status_code") is None


def test_otel_span_attribute_remapping_disabled_with_otel_trace_semantics(oteltracer):
    """DD_TRACE_OTEL_SEMANTICS_ENABLED=true: OTel attributes are stored as-is without remapping."""
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("test-no-remapping") as span:
            span.set_attribute("http.response.status_code", 200)
            # int values are stored as metrics under the original OTel key (not remapped to http.status_code)
            assert span._ddspan.get_metrics().get("http.response.status_code") == 200
            assert span._ddspan.get_tag("http.status_code") is None


def test_otel_record_exception_suppresses_dd_tags_with_otel_trace_semantics(oteltracer):
    """DD_TRACE_OTEL_SEMANTICS_ENABLED=true: record_exception does not set DD error tags on the span."""
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("test-exc-compat") as span:
            try:
                raise ValueError("test error")
            except ValueError as exc:
                span.record_exception(exc)
            assert span._ddspan.get_tag("error.message") is None
            assert span._ddspan.get_tag("error.type") is None
            assert span._ddspan.get_tag("error.stack") is None


def test_otel_record_exception_adds_stacktrace_to_event_with_otel_trace_semantics(oteltracer):
    """DD_TRACE_OTEL_SEMANTICS_ENABLED=true: record_exception always adds exception.stacktrace to the span event."""
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("test-exc-stacktrace-compat") as span:
            try:
                raise ValueError("test error")
            except ValueError as exc:
                span.record_exception(exc)
            events = span._ddspan._get_events()
            assert len(events) == 1
            assert "exception.stacktrace" in events[0].attributes


class _OuterClass:
    class _NestedError(Exception):
        pass


def test_otel_record_exception_type_formatting(oteltracer):
    """exception.type uses module.__name__ (no qualname) when semantics disabled,
    and module.__qualname__ (skipping 'builtins') when semantics enabled.

    The distinction matters for nested exception classes:
      __name__     = '_NestedError'          (simple name only)
      __qualname__ = '_OuterClass._NestedError'  (includes outer class)
    """
    nested_exc_cls = _OuterClass._NestedError

    # Scenario 1: semantics disabled — uses __name__, so nested class outer is omitted
    with patch.object(config, "_otel_trace_semantics_enabled", False):
        with oteltracer.start_span("test-exc-type-compat") as span:
            try:
                raise nested_exc_cls("nested error")
            except nested_exc_cls as exc:
                span.record_exception(exc)
            events = span._ddspan._get_events()
            # __name__ = '_NestedError', NOT '_OuterClass._NestedError'
            assert events[0].attributes["exception.type"] == f"{nested_exc_cls.__module__}._NestedError"

    # Scenario 2: semantics enabled — builtin exception omits 'builtins.' prefix
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("test-exc-type-otel-builtin") as span:
            try:
                raise ValueError("builtin error")
            except ValueError as exc:
                span.record_exception(exc)
            events = span._ddspan._get_events()
            assert events[0].attributes["exception.type"] == "ValueError"

    # Scenario 3: semantics enabled — uses __qualname__, so nested class outer is included
    with patch.object(config, "_otel_trace_semantics_enabled", True):
        with oteltracer.start_span("test-exc-type-otel-nested") as span:
            try:
                raise nested_exc_cls("nested error")
            except nested_exc_cls as exc:
                span.record_exception(exc)
            events = span._ddspan._get_events()
            # __qualname__ = '_OuterClass._NestedError'
            assert events[0].attributes["exception.type"] == f"{nested_exc_cls.__module__}._OuterClass._NestedError"
