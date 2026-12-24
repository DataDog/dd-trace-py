import asyncio
import os
import sys
import threading
import time

import anyio
import fastapi
from fastapi.testclient import TestClient
import httpx
import pytest
import starlette
from starlette.background import BackgroundTask

import ddtrace
from ddtrace.constants import USER_KEEP
from ddtrace.contrib.internal.anyio.patch import patch as anyio_patch
from ddtrace.contrib.internal.anyio.patch import unpatch as anyio_unpatch
from ddtrace.contrib.internal.starlette.patch import patch as patch_starlette
from ddtrace.contrib.internal.starlette.patch import unpatch as unpatch_starlette
from ddtrace.internal.utils.version import parse_version
from ddtrace.propagation import http as http_propagation
from tests.conftest import DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME
from tests.contrib.otel_http_server import OTEL_SERVER_ENV
from tests.contrib.utils import assert_web_and_inferred_aws_api_gateway_span_data
from tests.utils import override_config
from tests.utils import override_global_config
from tests.utils import override_http_config
from tests.utils import snapshot


if sys.platform == "linux":
    from tests.tracer.test_otel_thread_context import _published_context

    def _worker_state():
        return threading.get_ident(), _published_context()


def assert_serialize_span(serialize_span):
    assert serialize_span.service == "fastapi"
    assert serialize_span.name == "fastapi.serialize_response"
    assert serialize_span.error == 0


def _trace_context_ids(tracer):
    context = tracer.current_trace_context()
    if context is None:
        return None
    return context.trace_id, context.span_id


@pytest.mark.parametrize("streaming", [False, True])
def test_mounted_apps_finish_child_before_parent(fastapi_tracer, streaming):
    requests, finished = [], []
    root, middle, leaf = fastapi.FastAPI(), fastapi.FastAPI(), fastapi.FastAPI()

    @leaf.get("/")
    async def endpoint(request: fastapi.Request):
        requests.extend(request.scope["datadog"]["request_spans"])
        for span in requests:
            span._on_finish_callbacks.append(finished.append)
        if streaming:

            async def chunks():
                yield b"ok"

            return starlette.responses.StreamingResponse(chunks())

        async def background():
            assert all(span.finished for span in requests)

        return starlette.responses.PlainTextResponse("ok", background=BackgroundTask(background))

    middle.mount("/leaf", leaf)
    root.mount("/middle", middle)
    with TestClient(root) as client:
        assert client.get("/middle/leaf/").text == "ok"

    assert len(requests) == 3
    assert finished == requests[::-1]


@pytest.mark.skipif(
    parse_version(starlette.__version__) < parse_version("0.15.0"),
    reason="Starlette < 0.15 uses run_in_executor instead of AnyIO workers",
)
@pytest.mark.skipif(sys.platform != "linux", reason="OTel thread context is only published on Linux")
def test_sync_handlers_publish_and_clear_native_thread_context(fastapi_tracer, otel_thread_context):
    """Sync handlers publish request context and clear it when a worker becomes idle."""
    handler_states = []
    application = fastapi.FastAPI()

    def record_handler_state():
        handler_states.append((threading.get_ident(), _trace_context_ids(fastapi_tracer), _published_context()))

    @application.get("/success")
    def successful_handler():
        record_handler_state()
        return {"ok": True}

    @application.get("/failure")
    def failing_handler():
        record_handler_state()
        raise RuntimeError("handler failure")

    was_patched = getattr(anyio, "_datadog_patch", False)
    ddtrace.patch(anyio=True)
    try:
        with TestClient(application) as client:
            assert client.get("/success").status_code == 200
            assert client.portal is not None
            # AIDEV-NOTE: Disable entry publication so probing cannot hide stale native context.
            anyio_unpatch()
            idle_after_success = client.portal.call(anyio.to_thread.run_sync, _worker_state)
            anyio_patch()
            with pytest.raises(RuntimeError, match="handler failure"):
                client.get("/failure")
            anyio_unpatch()
            idle_after_failure = client.portal.call(anyio.to_thread.run_sync, _worker_state)
    finally:
        anyio_unpatch()
        if was_patched:
            anyio_patch()

    assert len(handler_states) == 2
    for _, active_context, published_context in handler_states:
        assert active_context is not None
        assert published_context is not None
        assert published_context[:2] == active_context
    assert handler_states[0][1] != handler_states[1][1]
    assert handler_states[0][0] == handler_states[1][0] == idle_after_success[0] == idle_after_failure[0]
    assert idle_after_success[1] is None
    assert idle_after_failure[1] is None


def test_read_homepage(client, tracer, test_spans):
    response = client.get("/", headers={"sleep": "False"})
    assert response.status_code == 200
    assert response.json() == {"Homepage Read": "Success"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert serialize_span.service == "fastapi"
    assert serialize_span.name == "fastapi.serialize_response"
    assert serialize_span.error == 0


def test_read_item_success(client, tracer, test_spans):
    response = client.get("/items/foo", headers={"X-Token": "DataDog"})
    assert response.status_code == 200
    assert response.json() == {"id": "foo", "name": "Foo", "description": "This item's description is foo."}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /items/{item_id}"

    assert request_span.get_tag("http.route") == "/items/{item_id}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/items/foo"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_read_item_bad_token(client, tracer, test_spans):
    response = client.get("/items/bar", headers={"X-Token": "DataDoge"})
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid X-Token header"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /items/{item_id}"
    assert request_span.get_tag("http.route") == "/items/{item_id}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/items/bar"
    assert request_span.get_tag("http.status_code") == "401"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


def test_read_item_nonexistent_item(client, tracer, test_spans):
    response = client.get("/items/foobar", headers={"X-Token": "DataDog"})
    assert response.status_code == 404
    assert response.json() == {"detail": "Item not found"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /items/{item_id}"
    assert request_span.get_tag("http.route") == "/items/{item_id}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/items/foobar"
    assert request_span.get_tag("http.status_code") == "404"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


def test_read_item_query_string(client, tracer, test_spans):
    with override_http_config("fastapi", dict(trace_query_string=True)):
        response = client.get("/items/foo?q=query", headers={"X-Token": "DataDog"})

    assert response.status_code == 200
    assert response.json() == {"id": "foo", "name": "Foo", "description": "This item's description is foo."}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /items/{item_id}"
    assert request_span.get_tag("http.route") == "/items/{item_id}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/items/foo?q=query"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") == "q=query"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_200_multi_query_string(client, tracer, test_spans):
    with override_http_config("fastapi", dict(trace_query_string=True)):
        r = client.get("/items/foo?name=Foo&q=query", headers={"X-Token": "DataDog"})

    assert r.status_code == 200
    assert r.json() == {"id": "foo", "name": "Foo", "description": "This item's description is foo."}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /items/{item_id}"
    assert request_span.get_tag("http.route") == "/items/{item_id}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/items/foo?name=Foo&q=query"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") == "name=Foo&q=query"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_create_item_success(client, tracer, test_spans):
    _id = "aawlieufghai3w4uhfg"
    response = client.post(
        "/items/",
        headers={"X-Token": "DataDog"},
        json={"id": _id, "name": "Foo Bar", "description": "The Foo Bartenders"},
    )
    assert response.status_code == 200
    assert response.json() == {"id": _id, "name": "Foo Bar", "description": "The Foo Bartenders"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]

    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "POST /items/"
    assert request_span.get_tag("http.route") == "/items/"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "POST"
    assert request_span.get_tag("http.url") == "http://testserver/items/"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_create_item_bad_token(client, tracer, test_spans):
    _id = "iughq8374yfg"
    response = client.post(
        "/items/",
        headers={"X-Token": "DataDoged"},
        json={"id": _id, "name": "Foo Bar", "description": "The Foo Bartenders"},
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid X-Token header"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]

    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "POST /items/"
    assert request_span.get_tag("http.route") == "/items/"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "POST"
    assert request_span.get_tag("http.url") == "http://testserver/items/"
    assert request_span.get_tag("http.status_code") == "401"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


def test_create_item_duplicate_item(client, tracer, test_spans):
    response = client.post(
        "/items/",
        headers={"X-Token": "DataDog"},
        json={"id": "foo", "name": "Foo", "description": "Duplicate Foo Item"},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "Item already exists"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]

    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "POST /items/"
    assert request_span.get_tag("http.route") == "/items/"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "POST"
    assert request_span.get_tag("http.url") == "http://testserver/items/"
    assert request_span.get_tag("http.status_code") == "400"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


@pytest.mark.subprocess(env=dict(DD_ASGI_OBFUSCATE_404_RESOURCE="true"))
def test_invalid_path_with_obfuscation_enabled():
    """
    Test that 404 responses are obfuscated when DD_ASGI_OBFUSCATE_404_RESOURCE is enabled
    """
    import asyncio

    from fastapi import FastAPI
    import httpx

    from ddtrace.contrib.internal.fastapi.patch import patch
    from tests.utils import snapshot_context

    patch()
    app = FastAPI()

    @app.get("/")
    def read_root():
        return {"Homepage Read": "Success"}

    async def test():
        token = "tests.contrib.fastapi.test_fastapi.test_invalid_path_with_obfuscation_enabled"
        with snapshot_context(wait_for_num_traces=1, token=token):
            async with httpx.AsyncClient(app=app, base_url="http://testserver") as client:
                response = await client.get("/invalid_path")
                assert response.status_code == 404
                assert response.json() == {"detail": "Not Found"}

    asyncio.run(test())


def test_invalid_path(client, tracer, test_spans):
    response = client.get("/invalid_path")
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /invalid_path"
    assert request_span.get_tag("http.route") is None
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/invalid_path"
    assert request_span.get_tag("http.status_code") == "404"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


@snapshot(ignores=["meta.error.stack"])
def test_500_error_raised(snapshot_client):
    with pytest.raises(RuntimeError):
        snapshot_client.get("/500")


def test_streaming_response(client, tracer, test_spans):
    response = client.get("/stream")
    assert response.status_code == 200
    assert response.text.endswith("streaming")

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /stream"
    assert request_span.get_tag("http.route") == "/stream"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/stream"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


def test_file_response(client, tracer, test_spans):
    response = client.get("/file", headers={"X-Token": "DataDog"})
    assert response.status_code == 200
    assert response.text == "Datadog says hello!"

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 1
    request_span = spans[0][0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /file"
    assert request_span.get_tag("http.route") == "/file"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/file"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"


def test_path_param_aggregate(client, tracer, test_spans):
    response = client.get("/users/testUserID", headers={"X-Token": "DataDog"})
    assert response.status_code == 200
    assert response.json() == {"userid": "testUserID", "name": "Test User"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /users/{userid:str}"
    assert request_span.get_tag("http.route") == "/users/{userid:str}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/testUserID"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_mid_path_param_aggregate(client, tracer, test_spans):
    r = client.get("/users/testUserID/info", headers={"X-Token": "DataDog"})

    assert r.status_code == 200
    assert r.json() == {"User Info": "Here"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /users/{userid:str}/info"
    assert request_span.get_tag("http.route") == "/users/{userid:str}/info"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/testUserID/info"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_multi_path_param_aggregate(client, tracer, test_spans):
    response = client.get("/users/testUserID/name", headers={"X-Token": "DataDog"})

    assert response.status_code == 200
    assert response.json() == {"User Attribute": "Test User"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /users/{userid:str}/{attribute:str}"
    assert request_span.get_tag("http.route") == "/users/{userid:str}/{attribute:str}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/testUserID/name"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


def test_cors_preflight_span_resource_uses_route_pattern(tracer, test_spans):
    from fastapi.middleware.cors import CORSMiddleware

    app = fastapi.FastAPI()

    @app.get("/items/{item_id}")
    async def get_item(item_id: str):
        return {"item_id": item_id}

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://testclient.local"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    with TestClient(app) as test_client:
        response = test_client.options(
            "/items/foo",
            headers={
                "Origin": "http://testclient.local",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.status_code == 200
    request_span = next(test_spans.filter_spans(name="fastapi.request"))
    assert request_span.resource == "OPTIONS /items/{item_id}", (
        f"Expected route pattern 'OPTIONS /items/{{item_id}}' but got {request_span.resource!r}"
    )
    assert request_span.get_tag("http.route") == "/items/{item_id}", (
        f"Expected http.route tag '/items/{{item_id}}', got {request_span.get_tag('http.route')!r}"
    )


def test_cors_preflight_route_match_cache_with_fastapi_only_patching(tracer, test_spans, monkeypatch):
    """With only FastAPI patched, the stock Starlette matchers are still captured, so the route cache is used."""
    from fastapi.middleware.cors import CORSMiddleware

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    unpatch_starlette()
    monkeypatch.setattr(starlette_patch_module, "_starlette_stock_matches", None)
    monkeypatch.setattr(starlette_patch_module, "_fastapi_stock_matches", None)

    walks = []
    original_fn = starlette_patch_module._find_matching_route_path_and_stop

    def counting_fn(routes, scope, prefix=""):
        walks.append(scope["path"])
        return original_fn(routes, scope, prefix)

    monkeypatch.setattr(starlette_patch_module, "_find_matching_route_path_and_stop", counting_fn)

    app = fastapi.FastAPI()

    @app.get("/items/{item_id}")
    async def get_item(item_id: str):
        return {"item_id": item_id}

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://testclient.local"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    headers = {"Origin": "http://testclient.local", "Access-Control-Request-Method": "GET"}
    with TestClient(app) as test_client:
        for _ in range(3):
            assert test_client.options("/items/1", headers=headers).status_code == 200

    assert walks == ["/items/1"]
    resources = [span.resource for span in test_spans.filter_spans(name="fastapi.request")]
    assert resources == ["OPTIONS /items/{item_id}"] * 3


@pytest.mark.parametrize("warm_first", [False, True])
@pytest.mark.parametrize("use_wrapt", [False, True])
def test_cors_preflight_route_match_not_cached_when_starlette_route_matches_is_replaced(
    tracer, test_spans, monkeypatch, use_wrapt, warm_first
):
    """APIRoute.matches calls Route.matches, so replacing Route.matches turns caching off for FastAPI routes too."""
    from fastapi.middleware.cors import CORSMiddleware
    from starlette.routing import Match
    from starlette.routing import Route
    import wrapt

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    # Record the stock matchers now. If this test is the first to need them, they would
    # be captured after Route.matches is replaced, and caching would stay off for good.
    starlette_patch_module._known_route_matches()

    stock_matches = Route.matches

    def header_matches(self, scope):
        if self.path == "/items/{item_id}" and (b"x-version", b"2") not in scope.get("headers", []):
            return Match.NONE, {}
        return stock_matches(self, scope)

    def header_matches_wrapper(wrapped, instance, args, kwargs):
        return header_matches(instance, *args, **kwargs)

    # Without the documentation pages, every route is an APIRoute.
    app = fastapi.FastAPI(openapi_url=None)

    @app.get("/items/{item_id}")
    async def get_item(item_id: str):
        return {"item_id": item_id}

    @app.get("/{rest:path}")
    async def get_rest(rest: str):
        return {"rest": rest}

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://testclient.local"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    headers = {"Origin": "http://testclient.local", "Access-Control-Request-Method": "GET"}
    with TestClient(app) as test_client:
        if warm_first:
            test_client.options("/items/1", headers=headers)
        replacement = wrapt.FunctionWrapper(stock_matches, header_matches_wrapper) if use_wrapt else header_matches
        monkeypatch.setattr(Route, "matches", replacement)
        test_client.options("/items/1", headers=dict(headers, **{"x-version": "2"}))
        test_client.options("/items/1", headers=headers)

    resources = [span.resource for span in test_spans.filter_spans(name="fastapi.request")]
    assert resources[-2:] == ["OPTIONS /items/{item_id}", "OPTIONS /{rest:path}"]


@pytest.mark.parametrize("catch_all_location", ["none", "app", "router"])
def test_included_router_resource_with_catch_all(fastapi_tracer, test_spans, catch_all_location):
    """A fallback route must not replace the route that actually handled the request."""
    app = fastapi.FastAPI()
    api = fastapi.APIRouter()

    @api.get("/items/{item_id}")
    async def get_item(item_id: int):
        return {"id": item_id}

    async def catch_all(full_path: str):
        raise fastapi.HTTPException(status_code=404)

    app.include_router(api)
    if catch_all_location == "app":
        app.add_api_route("/{full_path:path}", catch_all, methods=["GET"], include_in_schema=False)
    elif catch_all_location == "router":
        fallback = fastapi.APIRouter()
        fallback.add_api_route("/{full_path:path}", catch_all, methods=["GET"], include_in_schema=False)
        app.include_router(fallback)

    with TestClient(app) as client:
        response = client.get("/items/1")

    assert response.status_code == 200
    assert response.json() == {"id": 1}
    request_spans = list(test_spans.filter_spans(name="fastapi.request"))
    assert len(request_spans) == 1
    request_span = request_spans[0]
    assert (request_span.resource, request_span.get_tag("http.route")) == (
        "GET /items/{item_id}",
        "/items/{item_id}",
    )


@pytest.mark.skipif(
    parse_version(fastapi.__version__) < parse_version("0.137.0"),
    reason="Older FastAPI versions do not preserve mounts when including routers",
)
@pytest.mark.parametrize("prefix", ["", "/api"])
@pytest.mark.parametrize("included_subapp_route", [False, True])
def test_included_router_mounted_app_resource_names(fastapi_tracer, test_spans, prefix, included_subapp_route):
    """Both mounted request spans must receive templates, including lazy sub-app routes."""
    subapp = fastapi.FastAPI()
    subrouter = fastapi.APIRouter()

    @subrouter.get("/items/{item_id}")
    async def get_item(item_id: int):
        return {"id": item_id}

    if included_subapp_route:
        subapp.include_router(subrouter, prefix="/v1")
    else:
        subapp.add_api_route("/items/{item_id}", get_item)
    subpath = "/v1" if included_subapp_route else ""
    router = fastapi.APIRouter()
    router.mount("/sub", subapp)
    app = fastapi.FastAPI()
    app.include_router(router, prefix=prefix)

    with TestClient(app) as client:
        response = client.get(f"{prefix}/sub{subpath}/items/1")

    assert response.status_code == 200
    assert response.json() == {"id": 1}
    request_spans = list(test_spans.filter_spans(name="fastapi.request"))
    assert len(request_spans) == 2
    for span in request_spans:
        assert span.resource == f"GET {subpath}/items/{{item_id}}"
        assert span.get_tag("http.route") == f"{subpath}/items/{{item_id}}"


def test_nested_include_router_resource_names(fastapi_tracer, test_spans):
    """Regression test for FastAPI >= 0.137 lazy _IncludedRouter breaking resource names."""
    from fastapi import APIRouter
    from fastapi import FastAPI

    items = APIRouter()

    @items.get("")
    def list_items():
        return []

    @items.get("/{item_id}")
    def get_item(item_id: str):
        return {"id": item_id}

    v1 = APIRouter()
    v1.include_router(items, prefix="/items")
    app = FastAPI()
    app.include_router(v1, prefix="/v1")

    with TestClient(app) as client:
        r = client.get("/v1/items")
        assert r.status_code == 200
        request_span = test_spans.pop_traces()[0][0]
        assert request_span.resource == "GET /v1/items"
        assert request_span.get_tag("http.route") == "/v1/items"

        r = client.get("/v1/items/42")
        assert r.status_code == 200
        request_span = test_spans.pop_traces()[0][0]
        assert request_span.resource == "GET /v1/items/{item_id}"
        assert request_span.get_tag("http.route") == "/v1/items/{item_id}"


def test_distributed_tracing(client, tracer, test_spans):
    headers = [
        (http_propagation.HTTP_HEADER_PARENT_ID, "5555"),
        (http_propagation.HTTP_HEADER_TRACE_ID, "9999"),
        ("sleep", "False"),
    ]
    response = client.get("http://testserver/", headers=dict(headers))

    assert response.status_code == 200
    assert response.json() == {"Homepage Read": "Success"}

    spans = test_spans.pop_traces()
    assert len(spans) == 1
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]
    assert request_span.service == "fastapi"
    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.parent_id == 5555
    assert request_span.trace_id == 9999
    assert request_span.get_tag("component") == "fastapi"
    assert request_span.get_tag("span.kind") == "server"

    assert_serialize_span(serialize_span)


@pytest.mark.asyncio
async def test_multiple_requests(fastapi_application, tracer, test_spans):
    with override_http_config("fastapi", dict(trace_query_string=True)):
        async with httpx.AsyncClient(app=fastapi_application) as client:
            responses = await asyncio.gather(
                client.get("http://testserver/", headers={"sleep": "True"}),
                client.get("http://testserver/", headers={"sleep": "False"}),
            )

    assert len(responses) == 2
    assert [r.status_code for r in responses] == [200] * 2
    assert [r.json() for r in responses] == [{"Homepage Read": "Sleep"}, {"Homepage Read": "Success"}]

    spans = test_spans.pop_traces()
    assert len(spans) == 2
    assert len(spans[0]) == 2
    assert len(spans[1]) == 2

    r1_span, s1_span = spans[0]
    assert r1_span.service == "fastapi"
    assert r1_span.name == "fastapi.request"
    assert r1_span.resource == "GET /"
    assert r1_span.get_tag("http.method") == "GET"
    assert r1_span.get_tag("http.url") == "http://testserver/"

    assert_serialize_span(s1_span)

    r2_span, s2_span = spans[1]
    assert r2_span.service == "fastapi"
    assert r2_span.name == "fastapi.request"
    assert r2_span.resource == "GET /"
    assert r2_span.get_tag("http.method") == "GET"
    assert r2_span.get_tag("http.url") == "http://testserver/"
    assert r1_span.trace_id != r2_span.trace_id

    assert_serialize_span(s2_span)


def test_service_can_be_overridden(client, tracer, test_spans):
    with override_config("fastapi", dict(service_name="test-override-service")):
        response = client.get("/", headers={"sleep": "False"})
        assert response.status_code == 200

    spans = test_spans.pop_traces()
    assert len(spans) > 0

    span = spans[0][0]
    assert span.service == "test-override-service"


def test_w_patch_starlette(client, tracer, test_spans):
    patch_starlette()
    try:
        response = client.get("/file", headers={"X-Token": "DataDog"})
        assert response.status_code == 200
        assert response.text == "Datadog says hello!"

        spans = test_spans.pop_traces()
        assert len(spans) == 1
        assert len(spans[0]) == 1
        request_span = spans[0][0]
        assert request_span.service == "fastapi"
        assert request_span.name == "fastapi.request"
        assert request_span.resource == "GET /file"
        assert request_span.get_tag("http.route") == "/file"
        assert request_span.error == 0
        assert request_span.get_tag("http.method") == "GET"
        assert request_span.get_tag("http.url") == "http://testserver/file"
        assert request_span.get_tag("http.query.string") is None
        assert request_span.get_tag("http.status_code") == "200"
        assert request_span.get_tag("component") == "fastapi"
        assert request_span.get_tag("span.kind") == "server"
    finally:
        unpatch_starlette()


@snapshot()
def test_subapp_snapshot(snapshot_client):
    response = snapshot_client.get("/sub-app/hello/foo")
    assert response.status_code == 200


@snapshot(token_override="tests.contrib.fastapi.test_fastapi.test_subapp_snapshot")
def test_subapp_w_starlette_patch_snapshot(snapshot_client):
    # Test that patching starlette doesn't affect the spans generated
    patch_starlette()
    try:
        response = snapshot_client.get("/sub-app/hello/foo")
        assert response.status_code == 200
    finally:
        unpatch_starlette()


@snapshot()
def test_table_query_snapshot(snapshot_client):
    r_post = snapshot_client.post(
        "/items/",
        headers={"X-Token": "DataDog"},
        json={"id": "test_id", "name": "Test Name", "description": "This request adds a new entry to the test db"},
    )
    assert r_post.status_code == 200
    assert r_post.json() == {
        "id": "test_id",
        "name": "Test Name",
        "description": "This request adds a new entry to the test db",
    }

    r_get = snapshot_client.get("/items/test_id", headers={"X-Token": "DataDog"})
    assert r_get.status_code == 200
    assert r_get.json() == {
        "id": "test_id",
        "name": "Test Name",
        "description": "This request adds a new entry to the test db",
    }


@pytest.mark.snapshot(ignores=["meta._dd.span_links", "metrics.websocket.message.length"])
def test_traced_websocket(snapshot_app):
    client = TestClient(snapshot_app)
    with override_config("fastapi", dict(trace_asgi_websocket_messages=True)):
        with client.websocket_connect("/ws") as websocket:
            initial_data = websocket.receive_json()
            assert initial_data == {"test": "Hello WebSocket"}, initial_data

            websocket.send_text("message")
            response = websocket.receive_text()
            assert response == "pong message"

            websocket.send_text("goodbye")
            farewell = websocket.receive_text()
            assert farewell == "bye"


@pytest.mark.snapshot(ignores=["meta._dd.span_links", "metrics.websocket.message.length"])
def test_websocket_only_sends(snapshot_app):
    client = TestClient(snapshot_app)
    with override_config("fastapi", dict(trace_asgi_websocket_messages=True)):
        with client.websocket_connect("/ws") as websocket:
            websocket.send_text("message1")
            websocket.send_text("message2")
            websocket.send_text("message3")
            websocket.send_text("goodbye")


@pytest.mark.snapshot(ignores=["meta._dd.span_links", "metrics.websocket.message.length", "meta._dd.p.dm"])
def test_websocket_tracing_sampling_not_inherited(snapshot_app):
    client = TestClient(snapshot_app)
    with override_config(
        "fastapi", dict(trace_asgi_websocket_messages=True, asgi_websocket_messages_inherit_sampling=False)
    ):
        with client.websocket_connect("/ws") as websocket:
            initial_data = websocket.receive_json()
            assert initial_data == {"test": "Hello WebSocket"}, initial_data

            websocket.send_text("message")
            response = websocket.receive_text()
            assert response == "pong message"

            websocket.send_text("goodbye")
            farewell = websocket.receive_text()
            assert farewell == "bye"


@pytest.mark.snapshot(ignores=["meta._dd.span_links", "metrics.websocket.message.length"])
def test_websocket_tracing_not_separate_traces(snapshot_app):
    client = TestClient(snapshot_app)
    with override_config(
        "fastapi",
        dict(
            trace_asgi_websocket_messages=True,
            websocket_messages_separate_traces=False,
            asgi_websocket_messages_inherit_sampling=False,
        ),
    ):
        with client.websocket_connect("/ws") as websocket:
            initial_data = websocket.receive_json()
            assert initial_data == {"test": "Hello WebSocket"}, initial_data

            websocket.send_text("message")
            response = websocket.receive_text()
            assert response == "pong message"

            websocket.send_text("goodbye")
            farewell = websocket.receive_text()
            assert farewell == "bye"


@pytest.mark.snapshot(ignores=["meta._dd.span_links", "metrics.websocket.message.length"])
def test_long_running_websocket_session(snapshot_app):
    client = TestClient(snapshot_app)

    with override_config("fastapi", dict(trace_asgi_websocket_messages=True)):
        with client.websocket_connect("/ws") as websocket:
            data = websocket.receive_json()
            assert data == {"test": "Hello WebSocket"}

            for i in range(5):
                websocket.send_text(f"ping {i}")
                response = websocket.receive_text()
                assert "pong" in response
                time.sleep(1)

            websocket.send_text("goodbye")
            farewell = websocket.receive_text()
            assert "bye" in farewell


def test_dont_trace_websocket_when_disabled(client, test_spans):
    initial_event_count = len(test_spans.pop_traces())
    with override_config("fastapi", dict(trace_asgi_websocket_messages=False)):
        with client.websocket_connect("/ws") as websocket:
            data = websocket.receive_json()
            assert data == {"test": "Hello WebSocket"}
            websocket.send_text("ping")
            spans = test_spans.pop_traces()
            assert len(spans) <= initial_event_count


@pytest.mark.snapshot(ignores=["meta._dd.span_links", "metrics.websocket.message.length"])
def test_websocket_context_propagation(snapshot_app):
    """Test trace context propagation."""
    client = TestClient(snapshot_app)
    headers = {
        "baggage": "user.id=123,account.id=456,session.id=789",
        "x-datadog-origin": "rum",
        "x-datadog-trace-id": "123456789",
        "x-datadog-parent-id": "987654321",
    }
    with override_config("fastapi", dict(trace_asgi_websocket_messages=True)):
        with client.websocket_connect("/ws", headers=headers) as websocket:
            initial_data = websocket.receive_json()
            assert initial_data == {"test": "Hello WebSocket"}

            for i in range(3):
                websocket.send_text(f"message {i}")
                response = websocket.receive_text()
                assert f"pong {i}" in response

            websocket.send_text("goodbye")
            farewell = websocket.receive_text()
            assert farewell == "bye"


@snapshot(ignores=["meta._dd.span_links"])
def test_background_task(snapshot_client_with_tracer, tracer, test_spans):
    """Tests if background tasks have been traced but excluded from span duration"""
    response = snapshot_client_with_tracer.get("/asynctask")
    assert response.status_code == 200
    assert response.json() == "task added"
    spans = test_spans.pop_traces()
    # Generates two traces
    assert len(spans) == 2
    assert len(spans[0]) == 2
    request_span, serialize_span = spans[0]

    assert request_span.name == "fastapi.request"
    assert request_span.resource == "GET /asynctask"
    # typical duration without background task should be in less than 10 ms
    # duration with background task will take approximately 1.1s
    assert request_span.duration < 1

    # Background task shound not be a child of the request span
    assert len(spans[1]) == 1
    background_span = spans[1][0]
    # background task should link to the request span
    assert background_span.parent_id is None
    [link, *others] = [link for link in background_span._get_links() if link.span_id == request_span.span_id]
    assert not others
    assert link.trace_id == request_span.trace_id
    assert link.span_id == request_span.span_id
    assert background_span.name == "fastapi.background_task"
    assert background_span.resource == "custom_task"


@pytest.mark.parametrize("host", ["hostserver", "hostserver:5454"])
def test_host_header(client, tracer, test_spans, host):
    """Tests if background tasks have been excluded from span duration"""
    r = client.get("/asynctask", headers={"host": host})
    assert r.status_code == 200

    assert test_spans.spans
    request_span = test_spans.spans[0]
    assert request_span.get_tag("http.url") == "http://%s/asynctask" % (host,)


@snapshot()
def test_tracing_in_middleware(snapshot_app_with_middleware):
    """Test if fastapi middlewares are traced"""
    with TestClient(snapshot_app_with_middleware) as test_client:
        r = test_client.get("/", headers={"sleep": "False"})
        assert r.status_code == 200


@pytest.mark.parametrize(
    "schema_tuples",
    [
        (None, None, "fastapi", "fastapi.request"),
        (None, "v0", "fastapi", "fastapi.request"),
        (None, "v1", DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME, "http.server.request"),
        ("mysvc", None, "mysvc", "fastapi.request"),
        ("mysvc", "v0", "mysvc", "fastapi.request"),
        ("mysvc", "v1", "mysvc", "http.server.request"),
    ],
)
@pytest.mark.snapshot(
    variants={
        "6_9": (0, 60) <= parse_version(fastapi.__version__) < (0, 90),
        "9": parse_version(fastapi.__version__) >= (0, 90),  # 0.90+ has an extra serialize step
    }
)
def test_schematization(ddtrace_run_python_code_in_subprocess, schema_tuples):
    service_override, schema_version, expected_service, expected_operation = schema_tuples
    code = """
import pytest
import sys

from tests.contrib.fastapi.conftest import snapshot_app
from tests.contrib.fastapi.conftest import snapshot_client

def test_read_homepage(snapshot_client):
    snapshot_client.get("/sub-app/hello/name")

if __name__ == "__main__":
    sys.exit(pytest.main(["-x", __file__]))
    """
    env = os.environ.copy()
    if service_override:
        env["DD_SERVICE"] = service_override
    if schema_version:
        env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = schema_version
    env["DD_TRACE_REQUESTS_ENABLED"] = "false"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, out.decode()


@pytest.mark.parametrize(
    "test",
    [
        {
            "endpoint": "/items/foo",
            "status_code": "200",
            "resource_suffix": "/items/{item_id}",
        },
        {"endpoint": "/500", "status_code": "500", "resource_suffix": "/500"},
    ],
)
@pytest.mark.parametrize(
    "test_headers",
    [
        {
            "type": "default",
            "headers": {
                "x-dd-proxy": "aws-apigateway",
                "x-dd-proxy-request-time-ms": "1736973768000",
                "x-dd-proxy-path": "/",
                "x-dd-proxy-httpmethod": "GET",
                "x-dd-proxy-domain-name": "local",
                "x-dd-proxy-stage": "stage",
                "X-Token": "DataDog",
            },
        },
        {
            "type": "distributed",
            "headers": {
                "x-dd-proxy": "aws-apigateway",
                "x-dd-proxy-request-time-ms": "1736973768000",
                "x-dd-proxy-path": "/",
                "x-dd-proxy-httpmethod": "GET",
                "x-dd-proxy-domain-name": "local",
                "x-dd-proxy-stage": "stage",
                "x-datadog-trace-id": "1",
                "x-datadog-parent-id": "2",
                "x-datadog-origin": "rum",
                "x-datadog-sampling-priority": "2",
                "X-Token": "DataDog",
            },
        },
    ],
)
@pytest.mark.parametrize("inferred_proxy_enabled", [True])
def test_inferred_spans_api_gateway(client, tracer, test_spans, test, inferred_proxy_enabled, test_headers):
    # When the inferred proxy feature is enabled, there should be an inferred span
    with override_global_config(dict(_inferred_proxy_services_enabled=inferred_proxy_enabled)):
        if test["status_code"] == "500":
            with pytest.raises(RuntimeError):
                client.get(test["endpoint"], headers=test_headers["headers"])
        else:
            client.get(test["endpoint"], headers=test_headers["headers"])

        if inferred_proxy_enabled:
            web_span = test_spans.find_span(name="fastapi.request")
            aws_gateway_span = test_spans.find_span(name="aws.apigateway")

            assert_web_and_inferred_aws_api_gateway_span_data(
                aws_gateway_span,
                web_span,
                web_span_name="fastapi.request",
                web_span_component="fastapi",
                web_span_service_name="fastapi",
                web_span_resource="GET " + test["resource_suffix"],
                api_gateway_service_name="local",
                api_gateway_resource="GET /",
                method="GET",
                status_code=test["status_code"],
                url="https://local/",
                start=1736973768,
                is_distributed=test_headers["type"] == "distributed",
                distributed_trace_id=1,
                distributed_parent_id=2,
                distributed_sampling_priority=USER_KEEP,
            )

        else:
            web_span = test_spans.find_span(name="fastapi.request")
            assert web_span._parent is None

            if test_headers["type"] == "distributed":
                assert web_span.trace_id == 1


def test_baggage_span_tagging_default(client, tracer, test_spans):
    response = client.get("/", headers={"baggage": "user.id=123,account.id=456,region=us-west"})

    assert response.status_code == 200

    spans = test_spans.pop_traces()
    # Assume the request span is the first span in the first trace.
    request_span = spans[0][0]

    assert request_span.get_tag("baggage.user.id") == "123"
    assert request_span.get_tag("baggage.account.id") == "456"
    # Since "region" is not in the default list, its baggage tag should not be present.
    assert request_span.get_tag("baggage.region") is None


def test_baggage_span_tagging_no_headers(client, tracer, test_spans):
    response = client.get("/", headers={})
    assert response.status_code == 200

    spans = test_spans.pop_traces()
    request_span = spans[0][0]

    # None of the baggage tags should be present.
    assert request_span.get_tag("baggage.user.id") is None
    assert request_span.get_tag("baggage.account.id") is None
    assert request_span.get_tag("baggage.session.id") is None


def test_baggage_span_tagging_empty_baggage(client, tracer, test_spans):
    response = client.get("/", headers={"baggage": ""})
    assert response.status_code == 200

    spans = test_spans.pop_traces()
    request_span = spans[0][0]

    # None of the baggage tags should be present.
    assert request_span.get_tag("baggage.user.id") is None
    assert request_span.get_tag("baggage.account.id") is None
    assert request_span.get_tag("baggage.session.id") is None


def test_baggage_span_tagging_baggage_api(client, tracer, test_spans):
    response = client.get("/", headers={"baggage": ""})
    assert response.status_code == 200

    spans = test_spans.pop_traces()
    request_span = spans[0][0]
    request_span.context.set_baggage_item("user.id", "123")
    # None of the baggage tags should be present since we only tag baggage during extraction from headers
    assert request_span.get_tag("baggage.account.id") is None
    assert request_span.get_tag("baggage.user.id") is None
    assert request_span.get_tag("baggage.session.id") is None


@pytest.mark.skipif(
    parse_version(starlette.__version__) < parse_version("0.24.0"),
    reason="Starlette < 0.24.0 has middleware initialization incompatible with copyreg.dispatch_table fix",
)
# cloudpickle serializes a module-level TypeVar (reachable from the app's lifespan annotations) as
# ``getattr(module, name)``. The integration registry fixture replaces ``builtins.getattr`` with a closure,
# which cloudpickle then cannot serialize, so this test must run with the real ``getattr``.
@pytest.mark.no_getattr_patch
def test_fastapi_app_is_picklable(tracer):
    """Validate FastAPI apps remain picklable after ddtrace instrumentation."""
    cloudpickle = pytest.importorskip("cloudpickle")

    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/test")
    def test_endpoint():
        return {"status": "ok"}

    # Should not raise NotImplementedError from wrapt.FunctionWrapper
    # This succeeds because _register_wrapt_pickle_reducers() was called during patch()
    pickled = cloudpickle.dumps(app)
    assert pickled is not None
    assert len(pickled) > 0


@pytest.mark.subprocess(env=OTEL_SERVER_ENV, ddtrace_run=True, err=None)
def test_otel_semantics_server_span_attributes():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tests.contrib.otel_http_server import TEST_HEADERS
    from tests.contrib.otel_http_server import assert_otel_server_span
    from tests.contrib.otel_http_server import with_peer_address
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    app = FastAPI()

    @app.get("/items/{item_id}")
    async def item(item_id: int):
        return {"item_id": item_id}

    with scoped_tracer() as tracer:
        spans = TracerSpanContainer(tracer)
        with TestClient(with_peer_address(app)) as client:
            response = client.get("/items/42?q=1", headers=TEST_HEADERS)
            assert response.status_code == 200
            span = next(span for span in spans.get_spans() if span.name == "fastapi.request")
            assert_otel_server_span(
                span,
                method="GET",
                status=200,
                path="/items/42",
                query="q=1",
                route="/items/{item_id}",
                resource="GET /items/{item_id}",
            )
