import pytest


_CONTEXT_ENV = {
    "OTEL_PYTHON_CONTEXT": "ddcontextvars_context",
    "DD_TRACE_OTEL_ENABLED": "true",
    "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true",
    "DD_TRACE_ENABLED": "false",
    "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
}


@pytest.mark.subprocess(env=_CONTEXT_ENV, err=None)
def test_otel_context_scope_and_completion():
    from opentelemetry import context
    from opentelemetry import trace

    from ddtrace.opentelemetry import TracerProvider
    from ddtrace.trace import tracer as native

    tracer = TracerProvider().get_tracer(__name__)
    a = tracer.start_span("A")
    b = tracer.start_span("B", context=context.Context())
    assert native.current_span() is None

    token_a = context.attach(trace.set_span_in_context(a))
    token_b = context.attach(trace.set_span_in_context(b))
    context.detach(token_b)
    assert trace.get_current_span().get_span_context() == a.get_span_context()

    with trace.use_span(b, end_on_exit=False):
        assert native.current_span() is b._ddspan
    assert native.current_span() is a._ddspan

    empty = context.attach(context.Context())
    assert not trace.get_current_span().get_span_context().is_valid
    assert native.current_span() is None
    root = tracer.start_span("root")
    assert root._ddspan.parent_id is None
    root.end()
    context.detach(empty)

    a.end()
    assert native.current_span() is a._ddspan
    assert trace.get_current_span().get_span_context() == a.get_span_context()
    child = tracer.start_span("after-end")
    assert child._ddspan.parent_id == a._ddspan.span_id
    child.end()
    with native.trace("native-child") as child:
        assert child.parent_id == a._ddspan.span_id
    assert native.current_span() is a._ddspan
    context.detach(token_a)
    assert native.current_span() is None
    b.end()


@pytest.mark.subprocess(env=_CONTEXT_ENV, err=None)
def test_otel_context_values_and_baggage():
    from opentelemetry import baggage
    from opentelemetry import context
    from opentelemetry import trace

    from ddtrace.opentelemetry import TracerProvider
    from ddtrace.trace import tracer as native

    key = "test-business-value"
    outer = baggage.set_baggage("tenant", "outer", context.set_value(key, "request-A", context.Context()))
    token = context.attach(outer)
    assert context.get_value(key) == "request-A"
    assert baggage.get_baggage("tenant") == "outer"
    assert not trace.get_current_span().get_span_context().is_valid
    with native.trace("baggage-only") as span:
        assert span.context.get_baggage_item("tenant") == "outer"

    tracer = TracerProvider().get_tracer(__name__)
    with tracer.start_as_current_span("A") as a:
        saved = a._ddspan.context.get_all_baggage_items().copy()
        inner = context.attach(baggage.set_baggage("tenant", "inner"))
        assert baggage.get_baggage("tenant") == "inner"
        with native.trace("child") as span:
            assert span.context.get_baggage_item("tenant") == "inner"
        context.detach(inner)
        assert baggage.get_baggage("tenant") == "outer"
        assert a._ddspan.context.get_all_baggage_items() == saved
    context.detach(token)
    assert context.get_value(key) is None
    assert baggage.get_baggage("tenant") is None


@pytest.mark.subprocess(env=_CONTEXT_ENV, err=None)
def test_otel_context_roundtrip_and_explicit_parent():
    from opentelemetry import context
    from opentelemetry import trace
    from opentelemetry.trace import NonRecordingSpan
    from opentelemetry.trace import SpanContext
    from opentelemetry.trace import TraceFlags
    from opentelemetry.trace import TraceState

    from ddtrace.opentelemetry import TracerProvider

    tracer = TracerProvider().get_tracer(__name__)
    with tracer.start_as_current_span("ambient") as ambient:
        for remote in (False, True):
            sc = SpanContext(
                0x1234567890ABCDEF1234567890ABCDEF,
                0x1234567890ABCDEF,
                remote,
                TraceFlags(3),
                TraceState([("vendor", "value")]),
            )
            explicit = trace.set_span_in_context(NonRecordingSpan(sc), context.Context())
            token = context.attach(explicit)
            assert trace.get_current_span().get_span_context() == sc
            with tracer.start_span("child", context=explicit) as child:
                assert child._ddspan.trace_id == sc.trace_id
                assert child._ddspan.parent_id == sc.span_id
                assert child._ddspan.context._is_remote is False
            context.detach(token)
            assert trace.get_current_span().get_span_context() == ambient.get_span_context()
        with tracer.start_span("root", context=context.Context()) as root:
            assert root._ddspan.parent_id is None
            assert root._ddspan.trace_id != ambient._ddspan.trace_id


@pytest.mark.subprocess(env=_CONTEXT_ENV, err=None)
def test_otel_context_exception_and_task_isolation():
    import asyncio

    from opentelemetry import baggage
    from opentelemetry import context
    from opentelemetry import trace

    from ddtrace.opentelemetry import TracerProvider

    tracer = TracerProvider().get_tracer(__name__)

    async def run():
        with tracer.start_as_current_span("caller") as caller:
            try:
                with tracer.start_as_current_span("failed"):
                    raise ValueError("expected")
            except ValueError:
                pass
            assert trace.get_current_span().get_span_context() == caller.get_span_context()

            entered = asyncio.Event()
            blocked = asyncio.Event()

            async def work():
                token = context.attach(baggage.set_baggage("tenant", "worker"))
                try:
                    with tracer.start_as_current_span("worker"):
                        entered.set()
                        await blocked.wait()
                finally:
                    context.detach(token)

            task = asyncio.create_task(work())
            await asyncio.wait_for(entered.wait(), 5)
            assert baggage.get_baggage("tenant") is None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert trace.get_current_span().get_span_context() == caller.get_span_context()

    asyncio.run(run())


@pytest.mark.subprocess(
    env={
        "OTEL_PYTHON_CONTEXT": "ddcontextvars_context",
        "DD_TRACE_OTEL_ENABLED": "true",
        "DD_TRACE_ENABLED": "false",
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
        "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    },
    parametrize={"SEMANTICS_STATE": ["unset", "false"]},
    err=None,
)
def test_otel_context_legacy_compatibility():
    import os

    if os.environ["SEMANTICS_STATE"] == "unset":
        os.environ.pop("DD_TRACE_OTEL_SEMANTICS_ENABLED", None)
    else:
        os.environ["DD_TRACE_OTEL_SEMANTICS_ENABLED"] = "false"

    from opentelemetry import context
    from opentelemetry import trace

    from ddtrace.internal.opentelemetry.context import DDRuntimeContext
    from ddtrace.opentelemetry import TracerProvider
    from ddtrace.trace import tracer as native

    context.get_current()
    assert type(context._RUNTIME_CONTEXT) is DDRuntimeContext
    tracer = TracerProvider().get_tracer(__name__)
    a = tracer.start_span("A")
    b = tracer.start_span("B", context=context.Context())
    token_a = context.attach(trace.set_span_in_context(a))
    token_b = context.attach(trace.set_span_in_context(b))
    context.detach(token_b)
    assert native.current_span() is b._ddspan
    context.detach(token_a)
    b.end()
    a.end()
