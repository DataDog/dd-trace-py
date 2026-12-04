import pytest


_HTTP_ENV = {
    "DD_TRACE_ENABLED": "false",
    "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
    "OTEL_PYTHON_CONTEXT": "ddcontextvars_context",
}


@pytest.mark.subprocess(
    env=_HTTP_ENV,
    parametrize={"SEMANTICS_STATE": ["unset", "false", "true"]},
    err=None,
)
def test_http_client_execution_scope():
    import asyncio
    import os

    state = os.environ["SEMANTICS_STATE"]
    os.environ.pop("DD_TRACE_OTEL_SEMANTICS_ENABLED", None)
    if state != "unset":
        os.environ["DD_TRACE_OTEL_SEMANTICS_ENABLED"] = state

    import httpx

    from ddtrace.contrib.internal.httpx.patch import patch
    from ddtrace.propagation.http import HTTPPropagator
    from ddtrace.trace import tracer

    patch()
    observed = []
    leaked = []

    def transport(request):
        client = tracer.current_span()
        observed.append(client)
        injected = HTTPPropagator.extract(dict(request.headers))
        assert injected.trace_id == client.trace_id
        assert injected.span_id == client.span_id
        if request.url.path == "/error":
            raise httpx.ConnectError("connection failed", request=request)
        if request.url.path == "/callback":
            leaked.append(tracer.trace("unfinished-callback"))
        return httpx.Response(200, content=b"ok")

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        for path in ("/", "/error", "/callback"):
            tracer.context_provider.activate(None)
            with tracer.trace("caller") as caller:
                try:
                    client.get("http://example.test" + path)
                except httpx.ConnectError:
                    pass
                assert observed[-1].parent_id == caller.span_id
                assert observed[-1].finished
                if path != "/callback" or state == "true":
                    assert tracer.current_span() is caller
                else:
                    assert tracer.current_span() is leaked[-1]
                for span in leaked:
                    span.finish()
                leaked.clear()

    async def run():
        async def async_transport(request):
            if request.url.path == "/cancel":
                observed.append(tracer.current_span())
                raise asyncio.CancelledError()
            return transport(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(async_transport)) as client:
            for path in ("/", "/error", "/cancel", "/callback"):
                tracer.context_provider.activate(None)
                with tracer.trace("caller") as caller:
                    try:
                        await client.get("http://example.test" + path)
                    except (httpx.ConnectError, asyncio.CancelledError):
                        pass
                    assert observed[-1].parent_id == caller.span_id
                    assert observed[-1].finished
                    if path != "/callback" or state == "true":
                        assert tracer.current_span() is caller
                    else:
                        assert tracer.current_span() is leaked[-1]
                    for span in leaked:
                        span.finish()
                    leaked.clear()

    asyncio.run(run())


@pytest.mark.subprocess(
    env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true", "DD_TRACE_OTEL_ENABLED": "true"},
    err=None,
)
def test_http_client_otel_parent_and_stream_scope():
    import httpx
    from opentelemetry import baggage
    from opentelemetry import context
    from opentelemetry import trace

    from ddtrace.contrib.internal.httpx.patch import patch
    from ddtrace.opentelemetry import TracerProvider
    from ddtrace.propagation.http import HTTPPropagator
    from ddtrace.trace import tracer

    patch()
    observed = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            observed.append(tracer.current_span())
            yield b"ok"

    def transport(request):
        client = tracer.current_span()
        observed.append(client)
        injected = HTTPPropagator.extract(dict(request.headers))
        assert injected.span_id == client.span_id
        assert client.context.get_baggage_item("tenant") == "caller"
        return httpx.Response(200, stream=Body())

    otel = TracerProvider().get_tracer(__name__)
    token = context.attach(baggage.set_baggage("tenant", "caller"))
    try:
        with otel.start_as_current_span("caller") as caller:
            caller.end()
            with httpx.Client(transport=httpx.MockTransport(transport)) as client:
                with client.stream("GET", "http://example.test") as response:
                    client_span = observed[-1]
                    assert client_span.parent_id == caller._ddspan.span_id
                    assert client_span.finished
                    assert tracer.current_span() is caller._ddspan
                    assert response.read() == b"ok"
                    assert observed[-1] is caller._ddspan
                assert trace.get_current_span().get_span_context() == caller.get_span_context()
                assert baggage.get_baggage("tenant") == "caller"
    finally:
        context.detach(token)
