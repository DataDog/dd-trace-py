import asyncio
from collections.abc import Awaitable
from contextlib import nullcontext
from functools import partial
import logging
import os
import random
from typing import Any
from typing import Callable
from typing import TypedDict
from unittest import mock

from asgiref.testing import ApplicationCommunicator
import httpx
import pytest

from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_TYPE
from ddtrace.constants import USER_KEEP
from ddtrace.contrib._events.web_framework import WebFrameworkEvents
from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
from ddtrace.contrib.internal.asgi.middleware import _parse_response_cookies
from ddtrace.contrib.internal.asgi.middleware import span_from_scope
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.span_bus import store_span_on_context
from ddtrace.propagation import http as http_propagation
from ddtrace.trace import tracer
from tests.conftest import DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME
from tests.contrib.otel_http_server import OTEL_SERVER_ENV
from tests.contrib.utils import assert_web_and_inferred_aws_api_gateway_span_data
from tests.utils import override_config
from tests.utils import override_global_config
from tests.utils import override_http_config


@pytest.fixture(
    params=[
        {},
        {"server": None},
        {"server": ("dev", 8000)},
        {"server": ("dev", None)},
        {"http_version": "1.0", "asgi": {}},
        {"http_version": "1.0", "asgi": {"version": "3.2"}},
        {
            "http_version": "1.0",
            "asgi": {
                "spec_version": "2.1",
            },
        },
        {
            "http_version": "1.0",
            "asgi": {
                "version": "3.2",
                "spec_version": "2.1",
            },
        },
    ]
)
def scope(request):
    s = {
        "client": ("127.0.0.1", 32767),
        "headers": [],
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "scheme": "http",
        "server": ("127.0.0.1", 80),
        "type": "http",
    }
    s.update(request.param)
    return {k: v for (k, v) in s.items() if v is not None}


async def basic_app(scope, receive, send):
    assert scope["type"] == "http"
    message = await receive()
    if message.get("type") == "http.request":
        await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
        query_string = scope.get("query_string")
        if query_string and query_string == b"sleep=true":
            await asyncio.sleep(random.random())
            await send({"type": "http.response.body", "body": b"sleep"})
        else:
            await send({"type": "http.response.body", "body": b"*"})


async def error_app(scope, receive, send):
    raise RuntimeError("Test")


async def error_handled_app(scope, receive, send):
    message = await receive()
    if message.get("type") == "http.request":
        await send({"type": "http.response.start", "status": 500, "headers": [[b"Content-Type", b"text/plain"]]})
        await send({"type": "http.response.body", "body": b"*"})


def double_callable_app(scope):
    """
    A double-callable application for legacy ASGI 2.0 support
    """
    return partial(basic_app, scope)


async def tasks_app_without_more_body(scope, receive, send):
    """
    An app that does something in the background after the response is sent without having more data to send.
    "more_body" with a true value is used in the asgi spec to indicate that there is more data to send.
    """
    assert scope["type"] == "http"
    message = await receive()
    if message.get("type") == "http.request":
        await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
        await send({"type": "http.response.body", "body": b"*"})
        await asyncio.sleep(1)


async def tasks_app_with_more_body(scope, receive, send):
    """
    An app that does something in the background but has a more_body response that starts off as true,
    but then turns to false.
    "more_body" with a true value is used in the asgi spec to indicate that there is more data to send.
    """
    assert scope["type"] == "http"
    message = await receive()
    request_span = scope["datadog"]["request_spans"][0]
    if message.get("type") == "http.request":
        # assert that the request span hasn't finished at the start of a response
        await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
        assert not request_span.finished

        # assert that the request span hasn't finished while more_body is True
        await send({"type": "http.response.body", "body": b"*", "more_body": True})
        assert not request_span.finished

        # assert that the span has finished after more_body is False
        await send({"type": "http.response.body", "body": b"*", "more_body": False})
        assert request_span.finished
        await asyncio.sleep(1)


def _check_span_tags(scope, span):
    assert span.get_tag("http.method") == scope["method"]
    server = scope.get("server")
    expected_http_url = (
        "http://{}{}".format(server[0], f":{server[1]}/" if server[1] != 80 else "/") if server else None
    )
    assert expected_http_url or span.get_tag("http.url") == expected_http_url
    assert (
        scope.get("query_string") is None
        or scope.get("query_string") == b""
        or span.get_tag("http.query.string") == scope["query_string"]
    )
    assert scope.get("http_version") is None or span.get_tag("http.version") == scope["http_version"]
    assert (
        scope.get("asgi") is None
        or scope["asgi"].get("version") is None
        or span.get_tag("asgi.version") == scope["asgi"]["version"]
    )
    assert (
        scope.get("asgi") is None
        or scope["asgi"].get("spec_version") is None
        or span.get_tag("asgi.spec_version") == scope["asgi"]["spec_version"]
    )


@pytest.mark.parametrize(
    "method,path,root_path,want_path",
    [
        ("POST", "/run", "/aws/lambda-microvms/runtime/v1", "/aws/lambda-microvms/runtime/v1/run"),
        ("POST", "/aws/lambda-microvms/runtime/v1/run", "", "/aws/lambda-microvms/runtime/v1/run"),
        (
            "POST",
            "/aws/lambda-microvms/runtime/v1/run",
            "/aws/lambda-microvms/runtime/v1",
            "/aws/lambda-microvms/runtime/v1/run",
        ),
        ("GET", "/run", "/aws/lambda-microvms/runtime/v1", "/aws/lambda-microvms/runtime/v1/run"),
        ("POST", "/other", "/aws/lambda-microvms/runtime/v1", "/aws/lambda-microvms/runtime/v1/other"),
    ],
)
@pytest.mark.asyncio
async def test_asgi_dispatches_web_request_starting(scope, method, path, root_path, want_path):
    scope.update({"method": method, "path": path, "root_path": root_path})
    app = TraceMiddleware(basic_app)
    instance = ApplicationCommunicator(app, scope)
    request_starting_calls = []

    def record_request_starting(request_method, request_path):
        request_starting_calls.append((request_method, request_path))

    core.on(WebFrameworkEvents.WEB_REQUEST_STARTING.value, record_request_starting)
    try:
        await instance.send_input({"type": "http.request", "body": b""})
        await instance.receive_output(1)
        await instance.receive_output(1)
    finally:
        core.reset_listeners(WebFrameworkEvents.WEB_REQUEST_STARTING.value, record_request_starting)

    assert request_starting_calls == [(method, want_path)]


@pytest.mark.asyncio
async def test_web_request_starting_dispatch_precedes_span_creation(scope):
    events = []
    original_start_span = tracer.start_span

    def record_request_starting(*args, **kwargs):
        events.append("request_starting")

    def record_span_creation(*args, **kwargs):
        events.append("span")
        return original_start_span(*args, **kwargs)

    app = TraceMiddleware(basic_app)
    instance = ApplicationCommunicator(app, scope)

    core.on(WebFrameworkEvents.WEB_REQUEST_STARTING.value, record_request_starting)
    try:
        with mock.patch.object(tracer, "start_span", side_effect=record_span_creation):
            await instance.send_input({"type": "http.request", "body": b""})
            await instance.receive_output(1)
            await instance.receive_output(1)
    finally:
        core.reset_listeners(WebFrameworkEvents.WEB_REQUEST_STARTING.value, record_request_starting)

    assert events.index("request_starting") < events.index("span")


@pytest.mark.asyncio
async def test_web_request_starting_dispatch_precedes_distributed_header_activation(scope):
    # A MicroVM /run refresh detaches the active context from this event, so the request's own
    # distributed context must not be active yet, matching WSGI.
    active_at_request_starting = []

    def record_request_starting(*args, **kwargs):
        active_at_request_starting.append(tracer.current_trace_context())

    scope["headers"] = [(b"x-datadog-trace-id", b"1234"), (b"x-datadog-parent-id", b"5678")]
    app = TraceMiddleware(basic_app)
    instance = ApplicationCommunicator(app, scope)

    core.on(WebFrameworkEvents.WEB_REQUEST_STARTING.value, record_request_starting)
    try:
        await instance.send_input({"type": "http.request", "body": b""})
        await instance.receive_output(1)
        await instance.receive_output(1)
    finally:
        core.reset_listeners(WebFrameworkEvents.WEB_REQUEST_STARTING.value, record_request_starting)

    assert active_at_request_starting == [None]


async def test_microvm_run_hook_refreshes_identity(scope):
    from ddtrace.internal import _runtime_id
    from ddtrace.internal import runtime

    event_name = WebFrameworkEvents.WEB_REQUEST_STARTING.value
    app = TraceMiddleware(basic_app)
    scope.update({"method": "POST", "path": "/run", "root_path": "/aws/lambda-microvms/runtime/v1"})
    # The middleware stores its spans in scope["datadog"], and a scope that has it is treated as a
    # sub-app that skips the request-start event. Give each request its own copy.
    base_scope = dict(scope)
    dispatched = []

    def record_request_starting(method, path):
        dispatched.append((method, path))

    _runtime_id._IDENTITY_REFRESH_HOOK_REFRESHED.clear()
    core.reset_listeners(event_name, runtime.maybe_refresh_identity)
    core.on(event_name, record_request_starting)

    try:
        with mock.patch.object(_runtime_id, "in_aws_lambda_microvm", return_value=True):
            core.on(event_name, runtime.maybe_refresh_identity)
            runtime_id = runtime.get_runtime_id()

            instance = ApplicationCommunicator(app, dict(base_scope))
            await instance.send_input({"type": "http.request", "body": b""})
            await instance.receive_output(1)
            await instance.receive_output(1)

            refreshed_runtime_id = runtime.get_runtime_id()
            assert refreshed_runtime_id != runtime_id

            instance = ApplicationCommunicator(app, dict(base_scope))
            await instance.send_input({"type": "http.request", "body": b""})
            await instance.receive_output(1)
            await instance.receive_output(1)

            # Both requests dispatched the event, so the once-per-process guard kept the ID.
            assert len(dispatched) == 2
            assert runtime.get_runtime_id() == refreshed_runtime_id
    finally:
        core.reset_listeners(event_name, runtime.maybe_refresh_identity)
        core.reset_listeners(event_name, record_request_starting)
        _runtime_id._IDENTITY_REFRESH_HOOK_REFRESHED.clear()


@pytest.mark.asyncio
async def test_basic_asgi(scope, test_spans):
    app = TraceMiddleware(basic_app)
    instance = ApplicationCommunicator(app, scope)
    await instance.send_input({"type": "http.request", "body": b""})
    response_start = await instance.receive_output(1)
    assert response_start == {
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"Content-Type", b"text/plain"]],
    }
    response_body = await instance.receive_output(1)
    assert response_body == {
        "type": "http.response.body",
        "body": b"*",
    }

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    assert request_span.error == 0
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "asgi"
    assert request_span.get_tag("span.kind") == "server"
    _check_span_tags(scope, request_span)


def test_otel_semantics_does_not_replace_resource_with_404(tracer):
    from ddtrace._trace.otel.http.resource import INSTRUMENTATION_HTTP_RESOURCE
    from ddtrace.ext import SpanTypes

    middleware = TraceMiddleware(basic_app)
    ctx = core.ExecutionContext("asgi.request.test")
    with (
        tracer.start_span("asgi.request", resource="GET /items/{id}", span_type=SpanTypes.WEB, activate=False) as span,
        override_global_config(dict(_otel_trace_semantics_enabled=True)),
        override_config("asgi", dict(obfuscate_404_resource=True)),
    ):
        span._set_ctx_item(INSTRUMENTATION_HTTP_RESOURCE, span.resource)
        store_span_on_context(ctx, span)
        middleware._handle_http_response(
            {"type": "http.response.start", "status": 404},
            ctx,
            "GET",
            {},
        )

        assert span.resource == "GET /items/{id}"


@pytest.mark.asyncio
async def test_basic_asgi_sets_ip_tags_from_peer_ip(scope, test_spans):
    """Regression test checking that, in the absence of proxy headers, IP tags are set from peer IP."""
    with override_global_config(dict(_asm_enabled=False, _retrieve_client_ip=True)):
        app = TraceMiddleware(basic_app)
        instance = ApplicationCommunicator(app, scope)
        await instance.send_input({"type": "http.request", "body": b""})
        response_start = await instance.receive_output(1)
        assert response_start
        response_body = await instance.receive_output(1)
        assert response_body

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    # Before the fix in PR dd-trace-py#17411, these tags would be missing in this test.
    assert request_span.get_tag("network.client.ip") == "127.0.0.1"
    assert request_span.get_tag("http.client_ip") == "127.0.0.1"


@pytest.mark.parametrize("schema_version", [None, "v0", "v1"])
def test_span_attribute_schema_operation_name(ddtrace_run_python_code_in_subprocess, schema_version):
    expected_span_name = {None: "asgi.request", "v0": "asgi.request", "v1": "http.server.request"}[schema_version]
    code = f"""
import pytest
from tests.conftest import *
from tests.contrib.asgi.test_asgi import basic_app
from tests.contrib.asgi.test_asgi import scope
from asgiref.testing import ApplicationCommunicator
from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
from ddtrace.contrib.internal.asgi.middleware import span_from_scope


@pytest.mark.asyncio
async def test(scope, test_spans):
    app = TraceMiddleware(basic_app)
    instance = ApplicationCommunicator(app, scope)
    await instance.send_input({{"type": "http.request", "body": b""}})
    response_start = await instance.receive_output(1)
    assert response_start == {{
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"Content-Type", b"text/plain"]],
    }}
    response_body = await instance.receive_output(1)
    assert response_body == {{
        "type": "http.response.body",
        "body": b"*",
    }}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "{expected_span_name}"

if __name__ == "__main__":
    import sys
    sys.exit(pytest.main(["-x", __file__]))
    """
    env = os.environ.copy()
    if schema_version:
        env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = schema_version
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, (err, out)
    assert err == b"", f"STDOUT\n{out.decode()}\nSTDERR\n{err.decode()}"


@pytest.mark.parametrize(
    "schema_version, global_service_name",
    [(None, None), (None, "mysvc"), ("v0", None), ("v0", "mysvc"), ("v1", None), ("v1", "mysvc")],
)
@pytest.mark.snapshot()
def test_span_attribute_schema_service_name(ddtrace_run_python_code_in_subprocess, schema_version, global_service_name):
    inferred_base_service = DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME
    expected_service_name = global_service_name or inferred_base_service
    code = f"""
import pytest
from tests.conftest import *
from tests.contrib.asgi.test_asgi import basic_app
from tests.contrib.asgi.test_asgi import scope
from asgiref.testing import ApplicationCommunicator
from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
from ddtrace.contrib.internal.asgi.middleware import span_from_scope

@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [{{}}], indirect=True)
async def test(scope, test_spans):
    app = TraceMiddleware(basic_app)
    instance = ApplicationCommunicator(app, scope)
    await instance.send_input({{"type": "http.request", "body": b""}})
    response_start = await instance.receive_output(1)
    assert response_start == {{
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"Content-Type", b"text/plain"]],
    }}
    response_body = await instance.receive_output(1)
    assert response_body == {{
        "type": "http.response.body",
        "body": b"*",
    }}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    service = "{expected_service_name}"
    assert request_span.service == (service or None)

if __name__ == "__main__":
    import sys
    sys.exit(pytest.main(["-x", __file__]))
    """
    env = os.environ.copy()
    if global_service_name:
        env["DD_SERVICE"] = global_service_name
    if schema_version:
        env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = schema_version
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, (err, out)
    assert err == b""


@pytest.mark.asyncio
async def test_double_callable_asgi(scope, test_spans):
    app = TraceMiddleware(double_callable_app)
    instance = ApplicationCommunicator(app, scope)
    await instance.send_input({"type": "http.request", "body": b""})
    response_start = await instance.receive_output(1)
    assert response_start == {
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"Content-Type", b"text/plain"]],
    }
    response_body = await instance.receive_output(1)
    assert response_body == {
        "type": "http.response.body",
        "body": b"*",
    }

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    assert request_span.error == 0
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "asgi"
    assert request_span.get_tag("span.kind") == "server"
    _check_span_tags(scope, request_span)


@pytest.mark.asyncio
async def test_query_string(scope, test_spans):
    with override_http_config("asgi", dict(trace_query_string=True)):
        app = TraceMiddleware(basic_app)
        scope["query_string"] = "foo=bar"
        instance = ApplicationCommunicator(app, scope)
        await instance.send_input({"type": "http.request", "body": b""})
        response_start = await instance.receive_output(1)
        assert response_start == {
            "type": "http.response.start",
            "status": 200,
            "headers": [[b"Content-Type", b"text/plain"]],
        }
        response_body = await instance.receive_output(1)
        assert response_body == {
            "type": "http.response.body",
            "body": b"*",
        }

        spans = test_spans.pop_traces()
        assert len(spans) == 1
        assert len(spans[0]) == 1
        request_span = spans[0][0]
        assert request_span.name == "asgi.request"
        assert request_span.span_type == "web"
        assert request_span.error == 0
        assert request_span.get_tag("http.status_code") == "200"
        assert request_span.get_tag("component") == "asgi"
        assert request_span.get_tag("span.kind") == "server"
        _check_span_tags(scope, request_span)


@pytest.mark.asyncio
async def test_otel_semantics_preserves_query_without_datadog_query_tracing(scope, test_spans):
    scope["query_string"] = b"q=public"
    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        app = TraceMiddleware(basic_app)
        instance = ApplicationCommunicator(app, scope)
        await instance.send_input({"type": "http.request", "body": b""})
        await instance.receive_output(1)
        await instance.receive_output(1)

    request_span = test_spans.pop_traces()[0][0]
    assert request_span.get_tag("url.query") == "q=public"


@pytest.mark.asyncio
async def test_cancelled_websocket_receive_is_not_an_error(test_spans):
    """Servers cancel a pending receive when they shut down."""

    async def app(scope, receive, send):
        await send({"type": "websocket.accept"})
        with pytest.raises(asyncio.CancelledError):
            await receive()

    scope = {"type": "websocket", "scheme": "ws", "path": "/live", "headers": [], "client": ("127.0.0.1", 32767)}
    with override_config("asgi", {"trace_asgi_websocket_messages": True}):
        receive = mock.AsyncMock(side_effect=asyncio.CancelledError)
        await TraceMiddleware(app)(scope, receive, mock.AsyncMock())

    (span,) = (span for span in test_spans.pop() if span.name == "websocket.receive")
    assert span.error == 0
    assert span.get_tag(ERROR_TYPE) is None


@pytest.mark.asyncio
async def test_websocket_receive_ends_before_the_application_answers(test_spans):
    """The answer belongs to the trace of the received message, whose span only lasts until receive() returns."""
    active = []

    async def app(scope, receive, send):
        await send({"type": "websocket.accept"})
        await receive()
        active.append(tracer.current_span())
        await send({"type": "websocket.send", "text": "answer"})

    scope = {"type": "websocket", "scheme": "ws", "path": "/live", "headers": [], "client": ("127.0.0.1", 32767)}
    config = {"trace_asgi_websocket_messages": True, "websocket_messages_separate_traces": True}
    with override_config("asgi", config):
        receive = mock.AsyncMock(return_value={"type": "websocket.receive", "text": "question"})
        await TraceMiddleware(app)(scope, receive, mock.AsyncMock())

    spans = {span.name: span for span in test_spans.pop()}
    received, sent = spans["websocket.receive"], spans["websocket.send"]
    assert active == [None]
    assert received.start_ns + received.duration_ns <= sent.start_ns
    assert (sent.trace_id, sent.parent_id) == (received.trace_id, received.span_id)
    assert received.trace_id != spans["asgi.request"].trace_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [{"type": "websocket.accept"}, {"type": "websocket.close", "code": 1000, "reason": ""}],
)
async def test_websocket_send_propagates_transport_error_without_retry(message, caplog, test_spans):
    sent = []

    async def app(scope, receive, send):
        assert await receive() == {"type": "websocket.connect"}
        await send(message)

    async def receive():
        return {"type": "websocket.connect"}

    async def send(event):
        sent.append(event)
        raise OSError("client disconnected")

    scope = {"type": "websocket", "scheme": "ws", "path": "/live", "headers": [], "client": ("127.0.0.1", 32767)}
    with override_config("asgi", {"trace_asgi_websocket_messages": True}):
        with pytest.raises(OSError, match="client disconnected"):
            await TraceMiddleware(app)(scope, receive, send)

    assert sent == [message]
    assert "failed to extract response headers" not in caplog.text


@pytest.mark.asyncio
async def test_asgi_error(scope, test_spans):
    app = TraceMiddleware(error_app)
    instance = ApplicationCommunicator(app, scope)
    with pytest.raises(RuntimeError):
        await instance.send_input({"type": "http.request", "body": b""})
        await instance.receive_output(1)

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    assert request_span.error == 1
    assert request_span.get_tag("http.status_code") == "500"
    assert request_span.get_tag(ERROR_MSG) == "Test"
    assert request_span.get_tag("error.type") == "builtins.RuntimeError"
    assert request_span.get_tag("component") == "asgi"
    assert request_span.get_tag("span.kind") == "server"
    assert 'raise RuntimeError("Test")' in request_span.get_tag("error.stack")
    _check_span_tags(scope, request_span)


@pytest.mark.asyncio
async def test_asgi_500(scope, test_spans):
    app = TraceMiddleware(error_handled_app)
    instance = ApplicationCommunicator(app, scope)

    await instance.send_input({"type": "http.request", "body": b""})
    await instance.receive_output(1)

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    assert request_span.error == 1
    assert request_span.get_tag("http.status_code") == "500"
    assert request_span.get_tag("component") == "asgi"
    assert request_span.get_tag("span.kind") == "server"


@pytest.mark.asyncio
async def test_asgi_error_custom(scope, test_spans):
    def custom_handle_exception_span(exc, span):
        span._set_attribute("http.status_code", 501)

    app = TraceMiddleware(error_app, handle_exception_span=custom_handle_exception_span)
    instance = ApplicationCommunicator(app, scope)
    with pytest.raises(RuntimeError):
        await instance.send_input({"type": "http.request", "body": b""})
        await instance.receive_output(1)

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    assert request_span.error == 1
    assert request_span.get_tag("http.status_code") == "501"
    assert request_span.get_tag(ERROR_MSG) == "Test"
    assert request_span.get_tag("error.type") == "builtins.RuntimeError"
    assert request_span.get_tag("component") == "asgi"
    assert request_span.get_tag("span.kind") == "server"
    assert 'raise RuntimeError("Test")' in request_span.get_tag("error.stack")
    _check_span_tags(scope, request_span)


@pytest.mark.asyncio
async def test_distributed_tracing(scope, test_spans):
    app = TraceMiddleware(basic_app)
    headers = [
        (http_propagation.HTTP_HEADER_PARENT_ID.encode(), b"1234"),
        (http_propagation.HTTP_HEADER_TRACE_ID.encode(), b"5678"),
    ]
    scope["headers"] = headers
    instance = ApplicationCommunicator(app, scope)
    await instance.send_input({"type": "http.request", "body": b""})
    response_start = await instance.receive_output(1)
    assert response_start == {
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"Content-Type", b"text/plain"]],
    }
    response_body = await instance.receive_output(1)
    assert response_body == {
        "type": "http.response.body",
        "body": b"*",
    }

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    assert request_span.parent_id == 1234
    assert request_span.trace_id == 5678
    assert request_span.error == 0
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "asgi"
    assert request_span.get_tag("span.kind") == "server"
    _check_span_tags(scope, request_span)


@pytest.mark.asyncio
async def test_multiple_requests(test_spans):
    with override_http_config("asgi", dict(trace_query_string=True)):
        app = TraceMiddleware(basic_app)
        async with httpx.AsyncClient(app=app) as client:
            responses = await asyncio.gather(
                client.get("http://testserver/", params={"sleep": True}),
                client.get("http://testserver/", params={"sleep": True}),
            )

    assert len(responses) == 2
    assert [r.status_code for r in responses] == [200] * 2
    assert [r.text for r in responses] == ["sleep"] * 2

    spans = test_spans.pop_traces()
    assert len(spans) == 2
    assert len(spans[0]) == 1
    assert len(spans[1]) == 1

    r1_span = spans[0][0]
    assert r1_span.name == "asgi.request"
    assert r1_span.span_type == "web"
    assert r1_span.get_tag("http.method") == "GET"
    assert r1_span.get_tag("http.url") == "http://testserver/?sleep=true"
    assert r1_span.get_tag("http.query.string") == "sleep=true"
    assert r1_span.get_tag("component") == "asgi"
    assert r1_span.get_tag("span.kind") == "server"

    r2_span = spans[0][0]
    assert r2_span.name == "asgi.request"
    assert r2_span.span_type == "web"
    assert r2_span.get_tag("http.method") == "GET"
    assert r2_span.get_tag("http.url") == "http://testserver/?sleep=true"
    assert r2_span.get_tag("http.query.string") == "sleep=true"
    assert r2_span.get_tag("component") == "asgi"
    assert r2_span.get_tag("span.kind") == "server"


@pytest.mark.asyncio
async def test_bad_headers(scope):
    """
    When headers can't be decoded
        The middleware should not raise
    """

    app = TraceMiddleware(basic_app)
    headers = [(bytes.fromhex("c0"), "test")]
    scope["headers"] = headers

    instance = ApplicationCommunicator(app, scope)
    await instance.send_input({"type": "http.request", "body": b""})
    response_start = await instance.receive_output(1)
    assert response_start == {
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"Content-Type", b"text/plain"]],
    }
    response_body = await instance.receive_output(1)
    assert response_body == {
        "type": "http.response.body",
        "body": b"*",
    }


@pytest.mark.asyncio
async def test_get_asgi_span(tracer):
    async def test_app(scope, receive, send):
        message = await receive()
        if message.get("type") == "http.request":
            asgi_span = span_from_scope(scope)
            assert asgi_span is not None
            assert asgi_span.name == "asgi.request"
            await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
            await send({"type": "http.response.body", "body": b""})

    app = TraceMiddleware(test_app)
    async with httpx.AsyncClient(app=app) as client:
        response = await client.get("http://testserver/")
        assert response.status_code == 200

    with override_http_config("asgi", dict(trace_query_string=True)):
        app = TraceMiddleware(test_app)
        async with httpx.AsyncClient(app=app) as client:
            response = await client.get("http://testserver/")
            assert response.status_code == 200

    async def test_app_that_generates_multiple_request_spans(scope, receive, send):
        message = await receive()
        if message.get("type") == "http.request":
            assert len(scope["datadog"]["request_spans"]) == 2
            asgi_span = span_from_scope(scope)
            assert asgi_span is not None
            assert asgi_span.name == "asgi.request"
            assert asgi_span == scope["datadog"]["request_spans"][0]
            assert asgi_span.resource == "span 1 resource"
            assert scope["datadog"]["request_spans"][1].resource == "span 2 resource"
            await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
            await send({"type": "http.response.body", "body": b""})

    def span1_modifier(span, scope):
        span.resource = "span 1 resource"

    def span2_modifier(span, scope):
        span.resource = "span 2 resource"

    # We double wrap this app so that it generates multiple request spans per hit
    app = TraceMiddleware(
        TraceMiddleware(test_app_that_generates_multiple_request_spans, span_modifier=span2_modifier),
        span_modifier=span1_modifier,
    )

    async with httpx.AsyncClient(app=app) as client:
        response = await client.get("http://testserver/")
        assert response.status_code == 200

    async def test_app(scope, receive, send):
        message = await receive()
        if message.get("type") == "http.request":
            root = tracer.current_root_span()
            assert root.name == "root"
            asgi_span = span_from_scope(scope)
            assert asgi_span is not None
            assert asgi_span.name == "asgi.request"
            await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
            await send({"type": "http.response.body", "body": b""})

    app = TraceMiddleware(test_app)
    async with httpx.AsyncClient(app=app) as client:
        with tracer.trace("root"):
            response = await client.get("http://testserver/")
            assert response.status_code == 200

    async def test_app_no_middleware(scope, receive, send):
        message = await receive()
        if message.get("type") == "http.request":
            asgi_span = span_from_scope(scope)
            assert asgi_span is None
            await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
            await send({"type": "http.response.body", "body": b""})

    async with httpx.AsyncClient(app=test_app_no_middleware) as client:
        response = await client.get("http://testserver/")
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_tasks_asgi_without_more_body(scope, test_spans):
    """
    When an application doesn't have more_body calls and does background tasks,
    the asgi span only captures the time it took for a user to get a response, not the time
    it took for other tasks in the background.
    """
    app = TraceMiddleware(tasks_app_without_more_body)
    async with httpx.AsyncClient(app=app) as client:
        response = await client.get("http://testserver/")
        assert response.status_code == 200

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    # typical duration without background task should be in less than 10 ms
    # duration with background task will take approximately 1.1s
    assert request_span.duration < 1


@pytest.mark.asyncio
async def test_request_parse_response_cookies(caplog):
    """
    Regression test https://github.com/DataDog/dd-trace-py/issues/11818
    """

    async def tasks_cookies(scope, receive, send):
        message = await receive()
        if message.get("type") == "http.request":
            await send({"type": "http.response.start", "status": 200, "headers": [[b"set-cookie", b"test_cookie"]]})
            await send({"type": "http.response.body", "body": b"*"})
            await asyncio.sleep(1)

    with caplog.at_level(logging.DEBUG):
        app = TraceMiddleware(tasks_cookies)
        async with httpx.AsyncClient(app=app) as client:
            response = await client.get("http://testserver/")
            assert response.status_code == 200

    assert "failed to extract response cookies" not in caplog.text


@pytest.mark.parametrize(
    "headers,expected_result",
    [
        ({}, {}),
        ({"cookie": "cookie1=value1"}, {}),
        ({"header-1": ""}, {}),
        ({"Set-cookie": "cookie1=value1"}, {}),
        ({"set-Cookie": "cookie1=value1"}, {}),
        ({"SET-cookie": "cookie1=value1"}, {}),
        ({"set-cookie": "a"}, {}),
        ({"set-cookie": "1234"}, {}),
        ({"set-cookie": "cookie1=value1"}, {"cookie1": "value1"}),
        ({"set-cookie": "cookie2=value1=value2"}, {"cookie2": "value1=value2"}),
        ({"set-cookie": "cookie3=="}, {"cookie3": "="}),
    ],
)
def test__parse_response_cookies(headers, expected_result, caplog):
    with caplog.at_level(logging.DEBUG):
        result = _parse_response_cookies(headers)

    assert "failed to extract response cookies" not in caplog.text
    assert result == expected_result


@pytest.mark.asyncio
async def test_tasks_asgi_with_more_body(scope, test_spans):
    """
    When an application does have more_body calls and does background tasks,
    the asgi span only captures the time it took for a user to get a response, not the time
    it took for other tasks in the background.
    """
    app = TraceMiddleware(tasks_app_with_more_body)
    async with httpx.AsyncClient(app=app) as client:
        response = await client.get("http://testserver/")
        assert response.status_code == 200

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.name == "asgi.request"
    assert request_span.span_type == "web"
    # typical duration without background task should be in less than 10 ms
    # duration with background task will take approximately 1.1s
    assert request_span.duration < 1


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["hostserver", "hostserver:5454"])
async def test_host_header(scope, test_spans, host):
    app = TraceMiddleware(basic_app)
    async with httpx.AsyncClient(app=app) as client:
        response = await client.get("http://testserver/", headers={"host": host})
        assert response.status_code == 200

        assert test_spans.spans
        request_span = test_spans.spans[0]
        assert request_span.get_tag("http.url") == "http://%s/" % (host,)


@pytest.mark.asyncio
async def test_response_headers(scope, test_spans):
    with override_http_config("asgi", {"trace_headers": ["content-type"]}):
        app = TraceMiddleware(basic_app)
        async with httpx.AsyncClient(app=app) as client:
            response = await client.get("http://testserver/")
            assert response.status_code == 200

            assert test_spans.spans
            request_span = test_spans.spans[0]
            assert "http.response.headers.content-type" in request_span.get_tags().keys()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "app_type",
    [
        {"testapp": basic_app, "status_code": "200"},
        {"testapp": error_app, "status_code": "500"},
        {"testapp": error_handled_app, "status_code": "500"},
    ],
)
@pytest.mark.parametrize("inferred_proxy_enabled", [False, True])
async def test_inferred_spans_api_gateway_default(scope, test_spans, app_type, inferred_proxy_enabled):
    app = TraceMiddleware(app_type["testapp"])
    default_headers = [
        ("x-dd-proxy", "aws-apigateway"),
        ("x-dd-proxy-request-time-ms", "1736973768000"),
        ("x-dd-proxy-path", "/"),
        ("x-dd-proxy-httpmethod", "GET"),
        ("x-dd-proxy-domain-name", "local"),
        ("x-dd-proxy-stage", "stage"),
    ]

    distributed_headers = [
        ("x-dd-proxy", "aws-apigateway"),
        ("x-dd-proxy-request-time-ms", "1736973768000"),
        ("x-dd-proxy-path", "/"),
        ("x-dd-proxy-httpmethod", "GET"),
        ("x-dd-proxy-domain-name", "local"),
        ("x-dd-proxy-stage", "stage"),
        ("x-datadog-trace-id", "1"),
        ("x-datadog-parent-id", "2"),
        ("x-datadog-origin", "rum"),
        ("x-datadog-sampling-priority", "2"),
    ]

    for headers in [default_headers, distributed_headers]:
        scope["headers"] = headers

        # When the inferred proxy feature is enabled, there should be an inferred span
        with override_global_config(dict(_inferred_proxy_services_enabled=inferred_proxy_enabled)):
            test_spans.reset()
            instance = ApplicationCommunicator(app, scope)

            if app_type["testapp"] == error_app:
                with pytest.raises(RuntimeError):
                    await instance.send_input({"type": "http.request", "body": b""})
                    await instance.receive_output(1)
            else:
                await instance.send_input({"type": "http.request", "body": b""})
                await instance.receive_output(1)

            web_span = test_spans.find_span(name="asgi.request")
            if inferred_proxy_enabled is False:
                assert web_span._parent is None

                if headers == distributed_headers:
                    web_span.assert_matches(
                        name="asgi.request",
                        trace_id=1,
                        parent_id=2,
                        metrics={
                            _SAMPLING_PRIORITY_KEY: USER_KEEP,
                        },
                    )
            else:
                aws_gateway_span = test_spans.find_span(name="aws.apigateway")

                assert_web_and_inferred_aws_api_gateway_span_data(
                    aws_gateway_span,
                    web_span,
                    web_span_name="asgi.request",
                    web_span_component="asgi",
                    web_span_service_name="tests.contrib.asgi",
                    web_span_resource="GET /",
                    api_gateway_service_name="local",
                    api_gateway_resource="GET /",
                    method="GET",
                    status_code=app_type["status_code"],
                    url="https://local/",
                    start=1736973768,
                    is_distributed=headers == distributed_headers,
                    distributed_trace_id=1,
                    distributed_parent_id=2,
                    distributed_sampling_priority=USER_KEEP,
                )


class _HTTPScope(TypedDict):
    client: tuple[str, int]
    headers: list[tuple[bytes, bytes]]
    method: str
    path: str
    query_string: bytes
    scheme: str
    server: tuple[str, int]
    type: str


def _http_scope() -> _HTTPScope:
    return {
        "client": ("127.0.0.1", 32767),
        "headers": [],
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "scheme": "http",
        "server": ("127.0.0.1", 80),
        "type": "http",
    }


async def _send_complete_http_response(
    receive: Callable[[], Awaitable[dict[str, Any]]],
    send: Callable[[dict[str, Any]], Awaitable[None]],
    body: bytes = b"*",
) -> None:
    message = await receive()
    if message.get("type") == "http.request":
        await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
        await send({"type": "http.response.body", "body": body})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome, exc_type",
    [
        ("response", None),
        ("early", RuntimeError),
        ("early", asyncio.CancelledError),
        ("blocked", None),
        ("blocked_active", None),
        ("child_error", None),
        ("late", RuntimeError),
        ("late", asyncio.CancelledError),
        ("callback_error", None),
        ("handled_exception", None),
    ],
)
async def test_nested_request_spans_finish_inside_out(tracer, monkeypatch, request, outcome, exc_type):
    requests, finished, response_times, finished_errors = [], [], [], []

    def block_response(event):
        event.blocking_exception = BlockingException({"type": "auto", "status_code": 403})

    def record_finish(span):
        finished.append(span)
        finished_errors.append(span.get_tag(ERROR_TYPE))

    async def app(scope, receive, send):
        requests.extend(scope["datadog"]["request_spans"])
        for span in requests:
            span._on_finish_callbacks.insert(0, record_finish)
        if outcome == "early":
            raise exc_type("request failed")
        response_times.extend(requests[-1].start_ns / 1e9 + offset for offset in (1, 2, 3))
        monkeypatch.setattr(
            "ddtrace.contrib.internal.asgi.middleware.Time", mock.Mock(time=mock.Mock(side_effect=response_times))
        )
        if outcome in ("blocked", "blocked_active"):
            blocked = {"type": "auto", "status_code": 403}
            if outcome == "blocked_active":
                request.addfinalizer(lambda: core.reset_listeners(WebResponseBodyEvent.event_name, block_response))
                core.on(WebResponseBodyEvent.event_name, block_response)
            raise BlockingException(blocked)
        if outcome in ("late", "child_error", "callback_error", "handled_exception"):
            requests[-1].error = 1
        if outcome == "callback_error":
            requests[0]._on_finish_callbacks.append(mock.Mock(side_effect=RuntimeError("finish failed")))
        await _send_complete_http_response(receive, send)
        if outcome == "late":
            raise exc_type("cleanup failed")

    middleware = TraceMiddleware(TraceMiddleware(TraceMiddleware(app)))
    receive = mock.AsyncMock(return_value={"type": "http.request", "body": b""})
    send = mock.AsyncMock()
    scope = _http_scope()
    if outcome == "handled_exception":
        try:
            raise RuntimeError("already handled")
        except RuntimeError:
            await middleware(scope, receive, send)
    else:
        with pytest.raises(exc_type) if exc_type else nullcontext():
            await middleware(scope, receive, send)
    if not exc_type:
        assert send.call_args_list[0].args[0]["status"] == (403 if outcome.startswith("blocked") else 200)

    assert len(requests) == 3
    assert finished == requests[::-1]
    assert all(child._parent is parent for parent, child in zip(requests, requests[1:]))
    assert not scope["datadog"]["request_spans"]
    assert not scope["datadog"]["request_contexts"]
    assert not tracer._span_aggregator._traces
    if exc_type:
        assert all(error and error.endswith(exc_type.__name__) for error in finished_errors)
    elif outcome == "handled_exception":
        assert not any(finished_errors)
    if outcome not in ("early", "blocked_active"):
        queued = requests if outcome in ("response", "blocked") else requests[:-1]
        for span, end_time in zip(queued, response_times):
            assert span.start_ns + span.duration_ns == int(end_time * 1e9)


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", ["http.response.start", "http.response.body"])
async def test_cancelled_block_response_is_an_error(test_spans, message_type):
    """An outer layer that also blocks cancels the nested layers while they send their block response."""

    async def app(scope, receive, send):
        raise BlockingException({"type": "auto", "status_code": 403})

    async def send(message):
        if message["type"] == message_type:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await TraceMiddleware(app)(_http_scope(), mock.AsyncMock(), send)

    (span,) = test_spans.pop()
    assert span.error == 1
    assert span.get_tag(ERROR_TYPE) == "asyncio.exceptions.CancelledError"


@pytest.mark.asyncio
async def test_unfinished_llm_child_not_finished_when_request_completes(test_spans):
    """An ASGI request must never force-finish LLM spans it did not open.

    An agent can intentionally outlive the HTTP request that started it, and
    the middleware cannot tell that apart from an abandoned stream. Abandoned
    streams are reclaimed by TracedStream.__del__ / the generator `finally`
    instead -- see tests/llmobs/test_stream_handler.py.
    """
    llm_span = None

    async def app(scope, receive, send):
        nonlocal llm_span
        llm_span = tracer.trace("openai.request", resource="chat_completion.call", span_type=SpanTypes.LLM)
        await _send_complete_http_response(receive, send)

    instance = ApplicationCommunicator(TraceMiddleware(app), _http_scope())
    await instance.send_input({"type": "http.request", "body": b""})
    await instance.receive_output(1)
    await instance.receive_output(1)

    assert llm_span is not None
    assert llm_span.duration_ns is None
    assert test_spans.pop_traces() == []
    llm_span.finish()


@pytest.mark.asyncio
async def test_background_llm_span_outliving_request_stays_nested(test_spans):
    """Regression test for #20392: an agent spawned during a request and still
    running after the response must keep its span open, and work it starts
    afterwards must stay nested under it rather than becoming a new root trace.
    """
    agent_span = None
    child_parent_id = None
    child_trace_id = None
    agent_done = asyncio.Event()

    async def background_agent():
        nonlocal agent_span, child_parent_id, child_trace_id
        agent_span = tracer.trace("agent", resource="agent", span_type=SpanTypes.LLM)
        try:
            await asyncio.sleep(0.05)
            child = tracer.trace("llm.call", resource="llm", span_type=SpanTypes.LLM)
            child_parent_id = child.parent_id
            child_trace_id = child.trace_id
            child.finish()
        finally:
            agent_span.finish()
            agent_done.set()

    async def app(scope, receive, send):
        asyncio.ensure_future(background_agent())
        await asyncio.sleep(0)  # let the agent span start inside the request
        await _send_complete_http_response(receive, send)

    instance = ApplicationCommunicator(TraceMiddleware(app), _http_scope())
    await instance.send_input({"type": "http.request", "body": b""})
    await instance.receive_output(1)
    await instance.receive_output(1)

    # The response is sent but the agent is still working.
    assert agent_span is not None
    assert agent_span.duration_ns is None

    await asyncio.wait_for(agent_done.wait(), 5)

    # Work started after the response stays under the agent, in the same trace.
    assert child_parent_id == agent_span.span_id
    assert child_trace_id == agent_span.trace_id


@pytest.mark.asyncio
async def test_unfinished_non_llm_child_not_finished_when_request_completes(test_spans):
    """Fire-and-forget / background spans must stay open after the request ends."""
    worker_span = None

    async def app(scope, receive, send):
        nonlocal worker_span
        worker_span = tracer.trace("background.job", span_type="worker")
        await _send_complete_http_response(receive, send)

    instance = ApplicationCommunicator(TraceMiddleware(app), _http_scope())
    await instance.send_input({"type": "http.request", "body": b""})
    await instance.receive_output(1)
    await instance.receive_output(1)

    assert worker_span is not None
    assert worker_span.duration_ns is None
    assert test_spans.pop_traces() == []
    worker_span.finish()


@pytest.mark.subprocess(env=OTEL_SERVER_ENV)
def test_otel_semantics_server_span_attributes():
    import asyncio

    from asgiref.testing import ApplicationCommunicator

    from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
    from tests.contrib.otel_http_server import TEST_CLIENT_ADDRESS
    from tests.contrib.otel_http_server import TEST_USER_AGENT
    from tests.contrib.otel_http_server import assert_otel_server_span
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [[b"Content-Type", b"text/plain"]]})
        await send({"type": "http.response.body", "body": b"*"})

    async def request(spans, path, query=b""):
        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "query_string": query,
            "scheme": "http",
            "server": ("127.0.0.1", 8080),
            "client": ("127.0.0.1", 32767),
            "headers": [
                [b"user-agent", TEST_USER_AGENT.encode()],
                [b"x-forwarded-for", TEST_CLIENT_ADDRESS.encode()],
            ],
        }
        communicator = ApplicationCommunicator(TraceMiddleware(app), scope)
        await communicator.send_input({"type": "http.request", "body": b""})
        await communicator.receive_output(1)
        await communicator.receive_output(1)
        await communicator.wait()
        return spans.get_root_span()

    async def run():
        with scoped_tracer() as tracer:
            spans = TracerSpanContainer(tracer)

            # A generic ASGI app has no route, so the resource is the method alone.
            span = await request(spans, "/ok", query=b"q=1")
            assert_otel_server_span(span, method="GET", status=200, path="/ok", query="q=1", resource="GET")
            assert span.get_metric("server.port") == 8080

    asyncio.run(run())
