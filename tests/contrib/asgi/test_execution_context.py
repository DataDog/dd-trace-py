import pytest


_HTTP_ENV = {
    "DD_TRACE_ENABLED": "false",
    "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
}


@pytest.mark.subprocess(
    env=_HTTP_ENV,
    parametrize={"SEMANTICS_STATE": ["unset", "false", "true"]},
    err=None,
)
def test_http_server_execution_scope():
    import asyncio
    import os

    state = os.environ["SEMANTICS_STATE"]
    os.environ.pop("DD_TRACE_OTEL_SEMANTICS_ENABLED", None)
    if state != "unset":
        os.environ["DD_TRACE_OTEL_SEMANTICS_ENABLED"] = state

    from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
    from ddtrace.trace import tracer

    async def run():
        observed = []

        async def app(scope, receive, send):
            observed.append(tracer.current_span())
            if scope["path"] == "/error":
                raise RuntimeError("handler failed")
            if scope["path"] == "/cancel":
                raise asyncio.CancelledError()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            pass

        for headers in (
            [(b"x-datadog-trace-id", b"123"), (b"x-datadog-parent-id", b"456")],
            [],
            [(b"traceparent", b"invalid")],
        ):
            for path in ("/", "/error", "/cancel"):
                tracer.context_provider.activate(None)
                with tracer.trace("caller") as caller:
                    scope = {
                        "type": "http",
                        "method": "GET",
                        "path": path,
                        "headers": headers,
                        "scheme": "http",
                        "server": ("localhost", 80),
                        "query_string": b"",
                        "http_version": "1.1",
                    }
                    try:
                        await TraceMiddleware(app)(scope, receive, send)
                    except (RuntimeError, asyncio.CancelledError):
                        pass
                    server = observed[-1]
                    if headers and headers[0][0] == b"x-datadog-trace-id":
                        assert server.trace_id == 123 and server.parent_id == 456
                    elif state == "true":
                        assert server.parent_id is None
                    else:
                        assert server.parent_id == caller.span_id
                    if state == "true":
                        assert tracer.current_span() is caller
                        with tracer.trace("after-request") as after:
                            assert after.parent_id == caller.span_id

        tracer.context_provider.activate(None)
        with tracer.trace("caller") as caller:
            headers = [(b"traceparent", f"00-{caller.trace_id:032x}-{789:016x}-01".encode())]
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": headers,
                "scheme": "http",
                "server": ("localhost", 80),
                "query_string": b"",
                "http_version": "1.1",
            }
            await TraceMiddleware(TraceMiddleware(app))(scope, receive, send)
            inner = observed[-1]
            if state == "true":
                assert inner._parent.parent_id == 789
                assert inner.parent_id == inner._parent.span_id
                assert tracer.current_span() is caller

    asyncio.run(run())


@pytest.mark.subprocess(env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_wsgi_stream_execution_scope():
    from wsgiref.util import setup_testing_defaults

    from ddtrace.contrib.internal.wsgi.wsgi import DDWSGIMiddleware
    from ddtrace.trace import tracer

    seen = []

    def app(environ, start_response):
        seen.append(tracer.current_span())
        start_response("200 OK", [])

        def body():
            seen.append(tracer.current_span())
            yield b"first"
            seen.append(tracer.current_span())
            yield b"second"

        return body()

    environ = {}
    setup_testing_defaults(environ)
    environ.update(HTTP_X_DATADOG_TRACE_ID="123", HTTP_X_DATADOG_PARENT_ID="456")
    with tracer.trace("caller") as caller:
        response = DDWSGIMiddleware(app)(environ, lambda *args: None)
        assert tracer.current_span() is caller
        assert seen[0]._parent.parent_id == 456
        assert next(response) == b"first"
        response_span = seen[-1]
        assert response_span.name == "wsgi.response"
        assert not response_span.finished
        assert tracer.current_span() is caller
        assert next(response) == b"second"
        assert seen[-1] is response_span
        assert tracer.current_span() is caller
        response.close()
        assert response_span.finished
        assert response_span._parent.finished
        assert tracer.current_span() is caller


@pytest.mark.subprocess(env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_shared_web_request_execution_scope():
    from ddtrace._trace.web_framework import WebFrameworkRequestEvent
    from ddtrace.contrib.internal.asgi import middleware
    from ddtrace.internal import core
    from ddtrace.internal.span_bus import span_from_context
    from ddtrace.trace import tracer

    headers = {"x-datadog-trace-id": "123", "x-datadog-parent-id": "456"}
    with tracer.trace("caller") as caller:
        event = WebFrameworkRequestEvent(
            http_operation="asgi.request",
            component="asgi",
            integration_config=middleware.config.asgi,
            headers_case_sensitive=False,
            request_headers=headers,
            request_method="GET",
            request_url="http://localhost/",
            activate_distributed_headers=True,
        )
        with core.context_with_event(event) as ctx:
            server = span_from_context(ctx)
            assert server.parent_id == 456
            with core.context_with_event(event) as inner:
                assert span_from_context(inner).parent_id == server.span_id
            assert tracer.current_span() is server
        assert tracer.current_span() is caller


@pytest.mark.subprocess(
    env={
        **_HTTP_ENV,
        "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true",
        "DD_TRACE_OTEL_ENABLED": "true",
        "OTEL_PYTHON_CONTEXT": "ddcontextvars_context",
    },
    err=None,
)
def test_asgi_otel_caller_execution_scope():
    import asyncio

    from opentelemetry import baggage
    from opentelemetry import context
    from opentelemetry import trace

    from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
    from ddtrace.opentelemetry import TracerProvider
    from ddtrace.trace import tracer

    async def app(scope, receive, send):
        server = tracer.current_span()
        assert trace.get_current_span().get_span_context().span_id == server.span_id
        assert server.parent_id == 456
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        pass

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "scheme": "http",
        "server": ("localhost", 80),
        "http_version": "1.1",
        "headers": [(b"x-datadog-trace-id", b"123"), (b"x-datadog-parent-id", b"456")],
    }
    key = "caller-value"
    token = context.attach(baggage.set_baggage("tenant", "caller", context.set_value(key, "preserved")))
    try:
        with TracerProvider().get_tracer(__name__).start_as_current_span("caller") as caller:
            asyncio.run(TraceMiddleware(app)(scope, receive, send))
            assert tracer.current_span() is caller._ddspan
            assert trace.get_current_span().get_span_context() == caller.get_span_context()
            assert context.get_value(key) == "preserved"
            assert baggage.get_baggage("tenant") == "caller"
    finally:
        context.detach(token)


@pytest.mark.subprocess(env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_http_server_client_execution_scope():
    import asyncio

    import httpx

    from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
    from ddtrace.contrib.internal.httpx.patch import patch
    from ddtrace.propagation.http import HTTPPropagator
    from ddtrace.trace import tracer

    patch()
    clients = []

    async def transport(request):
        client = tracer.current_span()
        clients.append(client)
        assert HTTPPropagator.extract(dict(request.headers)).span_id == client.span_id
        return httpx.Response(200)

    async def app(scope, receive, send):
        server = tracer.current_span()
        assert server.parent_id == 456
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            await client.get("http://outbound.test")
        assert clients[-1].parent_id == server.span_id
        assert tracer.current_span() is server
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        pass

    async def run():
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "scheme": "http",
            "server": ("localhost", 80),
            "http_version": "1.1",
            "headers": [(b"x-datadog-trace-id", b"123"), (b"x-datadog-parent-id", b"456")],
        }
        with tracer.trace("caller") as caller:
            await TraceMiddleware(app)(scope, receive, send)
            assert tracer.current_span() is caller
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
                await client.get("http://follow-on.test")
            assert clients[-1].parent_id == caller.span_id
            assert tracer.current_span() is caller

    asyncio.run(run())


@pytest.mark.subprocess(env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_deferred_web_request_scope_is_unchanged():
    from ddtrace._trace.web_framework import WebFrameworkRequestEvent
    from ddtrace.contrib.internal.asgi import middleware
    from ddtrace.internal import core
    from ddtrace.internal.span_bus import span_from_context
    from ddtrace.trace import tracer

    with tracer.trace("caller") as caller:
        event = WebFrameworkRequestEvent(
            http_operation="asgi.request",
            component="asgi",
            integration_config=middleware.config.asgi,
            headers_case_sensitive=False,
            request_headers={},
            request_method="GET",
            request_url="http://localhost/",
            activate_distributed_headers=True,
        )
        with core.context_with_event(event, dispatch_end_event=False) as ctx:
            server = span_from_context(ctx)
            assert ctx.get_item("_http_context_scope") is None
            assert server.parent_id == caller.span_id
        assert tracer.current_span() is server
        assert not server.finished
        ctx.dispatch_ended_event()
        assert server.finished
        assert tracer.current_span() is caller


@pytest.mark.subprocess(env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_fresh_web_request_reusing_headers():
    from ddtrace._trace.web_framework import WebFrameworkRequestEvent
    from ddtrace.contrib.internal.asgi import middleware
    from ddtrace.internal import core
    from ddtrace.internal.span_bus import span_from_context
    from ddtrace.trace import tracer

    headers = {"x-datadog-trace-id": "123", "x-datadog-parent-id": "456"}

    def event():
        return WebFrameworkRequestEvent(
            http_operation="asgi.request",
            component="asgi",
            integration_config=middleware.config.asgi,
            headers_case_sensitive=False,
            request_headers=headers,
            request_method="GET",
            request_url="http://localhost/",
            activate_distributed_headers=True,
        )

    with tracer.trace("caller") as caller:
        with core.context_with_event(event()) as outer:
            server = span_from_context(outer)
            assert server.parent_id == 456
            headers["x-datadog-parent-id"] = "789"
            with core.context_with_event(event()) as inner:
                assert span_from_context(inner).parent_id == 789
            assert tracer.current_span() is server
        assert tracer.current_span() is caller


@pytest.mark.subprocess(
    env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true", "OTEL_PYTHON_CONTEXT": "ddcontextvars_context"},
    err=None,
)
def test_wsgi_producer_context_survives_yields():
    from wsgiref.util import setup_testing_defaults

    from opentelemetry import baggage
    from opentelemetry import context

    from ddtrace.contrib.internal.wsgi.wsgi import DDWSGIMiddleware
    from ddtrace.opentelemetry import TracerProvider
    from ddtrace.trace import tracer

    TracerProvider().get_tracer(__name__)
    observed = []
    key = "stream-value"

    def app(environ, start_response):
        start_response("200 OK", [])

        def body():
            response = tracer.current_span()
            with tracer.trace("producer") as child:
                token = context.attach(baggage.set_baggage("tenant", "producer", context.set_value(key, "producer")))
                try:
                    observed.append((response, child))
                    yield b"first"
                    assert tracer.current_span() is child
                    assert context.get_value(key) == "producer"
                    assert baggage.get_baggage("tenant") == "producer"
                    yield b"second"
                finally:
                    assert tracer.current_span() is child
                    assert context.get_value(key) == "producer"
                    context.detach(token)

        return body()

    environ = {}
    setup_testing_defaults(environ)
    with tracer.trace("caller") as caller:
        token = context.attach(baggage.set_baggage("tenant", "caller", context.set_value(key, "caller")))
        try:
            response = DDWSGIMiddleware(app)(environ, lambda *args: None)
            assert next(response) == b"first"
            assert tracer.current_span() is caller
            assert context.get_value(key) == "caller"
            assert baggage.get_baggage("tenant") == "caller"
            assert next(response) == b"second"
            assert tracer.current_span() is caller
            with tracer.trace("other-consumer") as other:
                response.close()
                assert tracer.current_span() is other
                assert context.get_value(key) == "caller"
            response_span, child = observed[0]
            assert response_span.finished and child.finished
            assert response_span._parent.finished
        finally:
            context.detach(token)


@pytest.mark.subprocess(env={**_HTTP_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_wsgi_close_failure_finishes_owned_spans():
    from wsgiref.util import setup_testing_defaults

    from ddtrace.contrib.internal.wsgi.wsgi import DDWSGIMiddleware
    from ddtrace.trace import tracer

    observed = []

    def app(environ, start_response):
        start_response("200 OK", [])

        def body():
            observed.append(tracer.current_span())
            try:
                yield b"first"
            finally:
                raise RuntimeError("close failed")

        return body()

    environ = {}
    setup_testing_defaults(environ)
    with tracer.trace("caller") as caller:
        response = DDWSGIMiddleware(app)(environ, lambda *args: None)
        assert next(response) == b"first"
        try:
            response.close()
        except RuntimeError as error:
            assert str(error) == "close failed"
        else:
            raise AssertionError("close error was swallowed")
        assert observed[0].finished and observed[0].error == 1
        assert observed[0]._parent.finished
        assert tracer.current_span() is caller
