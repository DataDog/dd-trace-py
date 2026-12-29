import asyncio
import contextvars
import threading
from unittest import mock

import pytest

from ddtrace import config
from ddtrace._trace import trace_handlers
from ddtrace._trace.subscribers import http_client
from ddtrace._trace.subscribers import web_framework
from ddtrace._trace.subscribers.http_client import _http_propagation_suppressed
from ddtrace.contrib._events.http_client import HttpClientRequestEvent
from ddtrace.contrib.asgi import TraceMiddleware
from ddtrace.contrib.wsgi import DDWSGIMiddleware
from ddtrace.internal import core
from ddtrace.internal.datastreams import http
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.trace import tracer
from tests.datastreams.utils import HEADER
from tests.datastreams.utils import PARENT
from tests.datastreams.utils import encode_header
from tests.datastreams.utils import header_hash
from tests.datastreams.utils import record_http_checkpoints
from tests.utils import override_global_config


HANDSHAKE = {"Upgrade": "WebSocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "x"}


def environ(headers=None):
    env = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.url_scheme": "http",
    }
    for name, value in (headers or {}).items():
        env["HTTP_" + name.upper().replace("-", "_")] = value
    return env


def wsgi_request(handler, headers=None):
    def app(env, start_response):
        handler()
        start_response("200 OK", [])
        return [b"ok"]

    response = DDWSGIMiddleware(app)(environ(headers), lambda *args: None)
    list(response)
    response.close()


def asgi_scope(headers=None, type_="http"):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return {"type": type_, "method": "GET", "path": "/", "query_string": b"", "headers": raw_headers}


async def asgi_receive():
    return {"type": "http.request", "body": b""}


async def asgi_send(message):
    pass


async def asgi_respond(send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def asgi_app(handler):
    async def app(scope, receive, send):
        await handler()
        if scope["type"] == "http":
            await asgi_respond(send)

    return TraceMiddleware(app)


async def asgi_request(handler, headers=None):
    await asgi_app(handler)(asgi_scope(headers), asgi_receive, asgi_send)


def client_context(headers, distributed_tracing=True):
    return core.context_with_event(
        HttpClientRequestEvent(
            http_operation="test.request",
            component="test",
            integration_config=IntegrationConfig(config, "test", distributed_tracing=distributed_tracing),
            request_method="GET",
            request_url="http://localhost/",
            request_headers=headers,
        )
    )


def call(headers=None):
    headers = {} if headers is None else headers
    with client_context(headers):
        pass
    return headers


def test_spans_have_the_pathway_hash(dsm):
    hashes = []

    def handler():
        hashes.append(tracer.current_root_span().get_tag("pathway.hash"))
        with client_context({}):
            hashes.append(tracer.current_span().get_tag("pathway.hash"))

    wsgi_request(handler)
    assert hashes == [str(dsm.http("in")[0].hash), str(dsm.http("out")[0].hash)]


def test_calls_and_messages_of_a_request_have_the_request_as_parent(dsm):
    sent = []

    def handler():
        sent.append(call())
        dsm.produce()
        sent.append(call())
        dsm.produce()

    wsgi_request(handler, {"dd-pathway-ctx-base64": HEADER})
    (request,) = dsm.http("in")
    assert [c.parent for c in dsm.http("out") + dsm.queue] == [request.hash] * 4
    assert [header_hash(h) for h in sent] == [c.hash for c in dsm.http("out")]
    assert [c.payload_size for c in dsm.http("out")] == [0, 0]


def test_client_with_header_propagation_off_is_not_recorded(dsm):
    headers = {}
    with client_context(headers, distributed_tracing=False):
        pass
    assert headers == {}
    assert dsm.checkpoints == []


def test_calls_are_not_recorded_when_no_header_is_injected(dsm):
    sent = []

    def handler():
        sent.append(call())
        dsm.produce()

    with override_global_config({"_propagation_style_inject": []}):
        wsgi_request(handler, {"dd-pathway-ctx-base64": HEADER})
    assert sent == [{}]
    assert dsm.http("out") == []
    assert [c.parent for c in dsm.http("in")] == [PARENT]
    assert [c.parent for c in dsm.queue] == [dsm.http("in")[0].hash]


@pytest.mark.parametrize("style", ["datadog", "tracecontext", "baggage"])
def test_calls_are_recorded_with_every_header_style(dsm, style):
    with override_global_config({"_propagation_style_inject": [style]}):
        headers = call()
    assert header_hash(headers) == dsm.http("out")[0].hash


def test_nested_client_library_is_not_recorded(dsm):
    token = _http_propagation_suppressed.set(True)
    try:
        assert call() == {}
    finally:
        _http_propagation_suppressed.reset(token)
    assert dsm.checkpoints == []


def test_nothing_is_recorded_when_tracing_is_disabled(dsm):
    with mock.patch.object(tracer, "enabled", False):
        asyncio.run(asgi_request(mock.AsyncMock()))
        assert "dd-pathway-ctx-base64" not in call()
    assert dsm.checkpoints == []


def test_app_stacked_middlewares_and_forwards_count_once(dsm):
    def inner():
        wsgi_request(lambda: call(), {"dd-pathway-ctx-base64": encode_header(hash_value=5)})

    async def mounting(scope, receive, send):
        await mounted(scope, receive, send)
        inner()

    mounted = asgi_app(mock.AsyncMock())
    asyncio.run(TraceMiddleware(mounting)(asgi_scope({"dd-pathway-ctx-base64": HEADER}), asgi_receive, asgi_send))
    (request,) = dsm.http("in")
    assert request.parent == PARENT
    assert [c.parent for c in dsm.http("out")] == [request.hash]


def test_request_an_app_sends_to_itself_through_a_client_counts(dsm):
    def handler():
        headers = {}
        with client_context(headers):
            wsgi_request(call, headers)
        call()

    wsgi_request(handler)
    outer, inner = dsm.http("in")
    to_itself, from_inner, from_outer = dsm.http("out")
    assert inner.parent == to_itself.hash
    assert from_inner.parent == inner.hash
    assert to_itself.parent == from_outer.parent == outer.hash


def test_pipelined_requests_count_separately(dsm):
    contexts = []

    async def handler():
        contexts.append(contextvars.copy_context())

    async def serve():
        await asgi_request(handler, {"dd-pathway-ctx-base64": HEADER})
        await asyncio.get_running_loop().create_task(asgi_request(handler), context=contexts[0])

    if not hasattr(asyncio, "TaskGroup"):
        pytest.skip("create_task(context=) needs Python 3.11")
    asyncio.run(serve())
    assert [c.parent for c in dsm.http("in")] == [PARENT, 0]


def assert_request_ended(dsm):
    assert http._current_request.get() is None
    assert dsm.processor.active_pathway() is None
    contextvars.copy_context().run(dsm.produce)
    assert dsm.queue[-1].parent == 0


def test_request_ends_after_a_streamed_response(dsm):
    def app(env, start_response):
        start_response("200 OK", [])
        yield b"a"
        call()
        yield b"b"

    response = DDWSGIMiddleware(app)(environ(), lambda *args: None)
    assert list(response) == [b"a", b"b"]
    response.close()
    assert dsm.http("out")[0].parent == dsm.http("in")[0].hash
    assert_request_ended(dsm)


def test_request_ends_when_the_client_disconnects(dsm):
    def app(env, start_response):
        start_response("200 OK", [])
        yield b"a"
        raise AssertionError("not reached")

    response = DDWSGIMiddleware(app)(environ(), lambda *args: None)
    next(iter(response))
    response.close()
    assert_request_ended(dsm)


def test_request_ends_when_the_app_raises(dsm):
    def handler():
        raise ValueError

    with pytest.raises(ValueError):
        wsgi_request(handler)
    assert_request_ended(dsm)

    async def async_handler():
        raise ValueError

    async def serve():
        with pytest.raises(ValueError):
            await asgi_request(async_handler)
        assert_request_ended(dsm)

    asyncio.run(serve())
    assert len(dsm.http("in")) == 2


def test_request_ends_when_its_response_is_closed_on_another_thread(dsm):
    def app(env, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    def serve():
        response = DDWSGIMiddleware(app)(environ(), lambda *args: None)
        thread = threading.Thread(target=response.close)
        thread.start()
        thread.join()
        assert dsm.processor.active_pathway() is None

    contextvars.Context().run(serve)


def test_ending_a_request_late_does_not_touch_the_next_one(dsm):
    def app(env, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    first = contextvars.Context().run(DDWSGIMiddleware(app), environ(), lambda *args: None)

    def handler():
        first.close()
        call()

    contextvars.Context().run(wsgi_request, handler, {"dd-pathway-ctx-base64": HEADER})
    assert dsm.http("out")[0].parent == dsm.http("in")[1].hash


def test_request_ends_when_its_task_is_cancelled(dsm):
    async def serve():
        started = asyncio.Event()

        async def handler():
            started.set()
            await asyncio.sleep(60)

        contexts = []

        async def request():
            try:
                await asgi_request(handler)
            finally:
                contexts.append(contextvars.copy_context())

        task = asyncio.create_task(request())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        contexts[0].run(assert_request_ended, dsm)

    asyncio.run(serve())


def test_background_work_of_the_response_belongs_to_the_request(dsm):
    async def app(scope, receive, send):
        await asgi_respond(send)
        call()

    async def serve():
        await TraceMiddleware(app)(asgi_scope(), asgi_receive, asgi_send)
        assert_request_ended(dsm)

    asyncio.run(serve())
    assert dsm.http("out")[0].parent == dsm.http("in")[0].hash


def test_task_that_outlives_the_request_starts_its_own_pathway(dsm):
    async def serve():
        ended = asyncio.Event()

        async def background():
            call()
            await ended.wait()
            call()
            dsm.produce()
            wsgi_request(lambda: None)

        tasks = []

        async def handler():
            tasks.append(asyncio.create_task(background()))
            await asyncio.sleep(0)

        await asgi_request(handler)
        ended.set()
        await tasks[0]

    asyncio.run(serve())
    during, after = dsm.http("out")
    assert during.parent == dsm.http("in")[0].hash
    assert after.parent == dsm.queue[0].parent == 0
    assert len(dsm.http("in")) == 2


def test_message_being_handled_survives_a_request_closed_on_another_thread(dsm):
    def app(env, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    def handle_message():
        dsm.consume()
        response = DDWSGIMiddleware(app)(environ(), lambda *args: None)
        thread = threading.Thread(target=response.close)
        thread.start()
        thread.join()
        dsm.produce()

    contextvars.Context().run(handle_message)
    consumed, produced = dsm.queue
    assert produced.parent == consumed.hash


def queue_scenario(dsm, clock, call, request, websocket):
    def step(seconds, operation, *args):
        clock.now += seconds
        operation(*args)

    step(1, call)
    step(2, dsm.produce)
    step(3, call)
    step(4, dsm.produce)
    step(5, request)
    step(6, dsm.consume)
    step(7, call)
    step(8, call)
    step(9, dsm.produce)
    step(10, call)
    step(11, dsm.produce)
    step(12, request)
    step(13, dsm.produce)
    websocket(lambda: step(3600, dsm.produce))
    websocket(lambda: [step(20, dsm.consume), step(21, call), step(22, dsm.produce)])
    step(23, dsm.produce)


def test_http_does_not_change_queue_checkpoints(clock):
    def nothing(*args):
        pass

    def run_handler(handler):
        handler()

    def asgi_websocket(handler):
        async def app():
            handler()

        coroutine = asgi_app(app)(asgi_scope(type_="websocket"), asgi_receive, asgi_send)
        with pytest.raises(StopIteration):
            coroutine.send(None)

    def wsgi_websocket(handler):
        wsgi_request(handler, HANDSHAKE)

    start = clock.now
    with record_http_checkpoints() as without_http:
        queue_scenario(without_http, clock, nothing, nothing, run_handler)
    assert len(without_http.checkpoints) == 10

    for websocket in (asgi_websocket, wsgi_websocket):
        clock.now = start
        with record_http_checkpoints() as with_http:
            queue_scenario(with_http, clock, call, lambda: wsgi_request(call, {"x": "1"}), websocket)
        assert len(with_http.http("in")) == 2
        assert len(with_http.http("out")) == 8
        assert with_http.queue == without_http.queue


@pytest.mark.parametrize(
    "identifier", ["azure.functions.patched_route_request", "django.traced_get_response", "tornado.request"]
)
def test_server_contexts_started_by_the_generic_handler(dsm, identifier):
    with core.context_with_data(identifier, span_name="request", distributed_headers={"Dd-Pathway-Ctx-Base64": HEADER}):
        call()
    (request,) = dsm.http("in")
    assert request.parent == PARENT
    assert dsm.http("out")[0].parent == request.hash
    assert_request_ended(dsm)


def test_nothing_is_published_without_listeners():
    assert not core.has_listeners("http.server.span.started")
    with (
        mock.patch.object(web_framework, "publish_server_span") as web_request,
        mock.patch.object(trace_handlers, "publish_server_span") as other_request,
        mock.patch.object(http_client, "publish_client_span") as client_call,
    ):
        wsgi_request(call)
        asyncio.run(asgi_request(mock.AsyncMock()))
    for publish in (web_request, other_request, client_call):
        publish.assert_not_called()


async def call_once():
    call()


def test_request_another_framework_hands_to_an_asgi_app_counts_once():
    with record_http_checkpoints() as dsm:
        with core.context_with_data("azure.functions.patched_route_request", span_name="request"):
            asyncio.run(asgi_request(call_once))
    (request,) = dsm.http("in")
    assert [c.parent for c in dsm.http("out")] == [request.hash]


def test_request_that_starts_in_the_context_of_a_running_one_counts():
    async def serve():
        contexts, release = [], asyncio.Event()

        async def first():
            contexts.append(contextvars.copy_context())
            await release.wait()

        running = asyncio.create_task(asgi_request(first))
        while not contexts:
            await asyncio.sleep(0)
        await contexts[0].run(asyncio.get_running_loop().create_task, asgi_request(call_once))
        release.set()
        await running

    with record_http_checkpoints() as dsm:
        asyncio.run(serve())
    assert len(dsm.http("in")) == 2


def test_separate_request_within_an_asgi_app_that_another_framework_called_counts():
    async def handler():
        await asgi_request(call_once)
        call()

    headers = {"dd-pathway-ctx-base64": HEADER}
    with record_http_checkpoints() as dsm:
        with core.context_with_data(
            "azure.functions.patched_route_request", span_name="request", distributed_headers=headers
        ):
            asyncio.run(asgi_request(handler, headers))
    assert [c.parent for c in dsm.http("in")] == [PARENT, 0]
    first, second = dsm.http("in")
    assert [c.parent for c in dsm.http("out")] == [second.hash, first.hash]
