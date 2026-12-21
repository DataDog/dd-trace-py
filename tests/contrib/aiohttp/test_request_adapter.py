"""The shared blocking protocol applied to a real aiohttp application.

The middleware below is test-only wiring for the asynchronous adapter; aiohttp's
integration does not use it.
"""

import asyncio
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from types import SimpleNamespace
from typing import Any
from typing import Optional
from typing import cast

from aiohttp import web
import pytest

from ddtrace.contrib._events.web_framework import WebFrameworkBlockResponseEvent
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib._events.web_framework import WebFrameworkRequestInspectEvent
from ddtrace.contrib._events.web_framework import WebFrameworkResponseInspectEvent
from ddtrace.contrib.internal.web_framework import RequestInspectionDetails
from ddtrace.contrib.internal.web_framework import async_blocking_execute_adapter
from ddtrace.contrib.internal.web_framework import run_web_framework_request_async
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.integration import IntegrationConfig


def request_details(kwargs: Mapping[str, Any]) -> RequestInspectionDetails:
    # aiohttp has no request global and passes the request positionally, so the middleware
    # hands it to the adapter by keyword.
    request = kwargs["request"]
    return RequestInspectionDetails(
        peer_ip=request.remote,
        cookies=dict(request.cookies),
        path_params=dict(request.match_info),
    )


def complete(event: WebFrameworkRequestEvent, result: Any, error: Optional[BaseException]) -> None:
    # aiohttp's HTTP exceptions are responses too.
    outcome = result if result is not None else error
    if isinstance(outcome, web.StreamResponse):
        event.response_status_code = outcome.status
        event.response_headers = dict(outcome.headers)
    else:
        event.response_status_code = None
        event.response_headers = {}


execute = async_blocking_execute_adapter(
    request_details=request_details,
    is_response_object=lambda outcome: isinstance(outcome, web.StreamResponse),
    # An aiohttp response holds no resource before it is prepared, so there is nothing to close.
    extract_body=lambda response: None,
    build_response=lambda status, headers, body: web.Response(status=status, headers=headers, body=body),
)

integration_config = IntegrationConfig(Config(), "aiohttp", _default_service="aiohttp")


@web.middleware
async def shared_blocking(request: web.Request, handler: Any) -> web.StreamResponse:
    def prepare() -> WebFrameworkRequestEvent:
        return WebFrameworkRequestEvent(
            http_operation="aiohttp.request",
            component="aiohttp",
            integration_config=integration_config,
            service="aiohttp",
            request_method=request.method,
            request_url=str(request.url),
            request_headers=cast(MutableMapping[str, str], request.headers),
            query=request.rel_url.raw_query_string,
            headers_case_sensitive=True,
        )

    # Either the handler's response or the blocked response built by build_response.
    response = await run_web_framework_request_async(
        lambda request: handler(request), (), {"request": request}, prepare=prepare, complete=complete, execute=execute
    )
    return cast(web.StreamResponse, response)


@pytest.fixture
def inspection() -> Iterator[tuple[dict[str, Any], list[Any]]]:
    policy: dict[str, Any] = {}
    seen: list[Any] = []

    class Observer(Subscriber):
        auto_register = False
        event_names = (
            WebFrameworkRequestInspectEvent.event_name,
            WebFrameworkResponseInspectEvent.event_name,
            WebFrameworkBlockResponseEvent.event_name,
        )

        @classmethod
        def on_event(cls, event_instance: Any) -> None:
            if isinstance(event_instance, WebFrameworkBlockResponseEvent):
                event_instance.response = policy.get("replacement")
            elif isinstance(event_instance, WebFrameworkRequestInspectEvent):
                seen.append(
                    (
                        "request",
                        event_instance.peer_ip,
                        dict(event_instance.cookies),
                        dict(event_instance.path_params),
                    )
                )
                if policy.get("phase") == "request":
                    raise BlockingException(SimpleNamespace(status_code=403))
            elif isinstance(event_instance, WebFrameworkResponseInspectEvent):
                seen.append(("response", event_instance.request_event.response_status_code))
                if policy.get("phase") == "response":
                    raise BlockingException(SimpleNamespace(status_code=403))

    Observer.register()
    try:
        yield policy, seen
    finally:
        Observer.unregister()


def make_app(calls: list[str]) -> web.Application:
    async def item(request: web.Request) -> web.Response:
        calls.append("item")
        await asyncio.sleep(0)
        return web.Response(text=f"item {request.match_info['item_id']}")

    async def missing(request: web.Request) -> web.Response:
        calls.append("missing")
        raise web.HTTPNotFound()

    app = web.Application(middlewares=[shared_blocking])
    app.router.add_get("/items/{item_id}", item)
    app.router.add_get("/missing", missing)
    return app


async def test_unblocked_request_reaches_handler_with_inspection_data(aiohttp_client: Any, inspection: Any) -> None:
    _, seen = inspection
    calls: list[str] = []
    client = await aiohttp_client(make_app(calls))
    response = await client.get("/items/42", cookies={"session": "abc"})
    assert response.status == 200
    assert await response.text() == "item 42"
    assert calls == ["item"]
    assert seen == [("request", "127.0.0.1", {"session": "abc"}, {"item_id": "42"}), ("response", 200)]


@pytest.mark.parametrize("phase", ["request", "response"])
async def test_block_replaces_aiohttp_response(aiohttp_client: Any, inspection: Any, phase: str) -> None:
    policy, _ = inspection
    policy.update(phase=phase, replacement=(403, {"Content-Type": "text/plain"}, b"blocked"))
    calls: list[str] = []
    client = await aiohttp_client(make_app(calls))
    response = await client.get("/items/42")
    assert response.status == 403
    assert await response.text() == "blocked"
    assert calls == ([] if phase == "request" else ["item"])


async def test_block_replaces_aiohttp_http_exception(aiohttp_client: Any, inspection: Any) -> None:
    # aiohttp raises HTTP exceptions as responses; a response-phase block still replaces them.
    policy, seen = inspection
    policy.update(phase="response", replacement=(403, {"Content-Type": "text/plain"}, b"blocked"))
    calls: list[str] = []
    client = await aiohttp_client(make_app(calls))
    response = await client.get("/missing")
    assert response.status == 403
    assert await response.text() == "blocked"
    assert calls == ["missing"]
    assert seen[-1] == ("response", 404)
