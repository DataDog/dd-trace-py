"""End-to-end check of the asynchronous shared blocking adapter in a traced aiohttp app.

Requests go through aiohttp's trace middleware, the real WAF and the AppSec shared
subscriber. The shared adapter runs in test-only middleware inside the trace middleware;
aiohttp's integration does not use it.

- adopted: aiohttp's own AppSec request and response inspection is removed, as if the
  integration had moved to the shared adapter. Every block must come from the shared path.
- coexisting: aiohttp's own AppSec path stays installed. Blocks must still produce a
  blocked response, whichever path serves it.
"""

import asyncio
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from types import SimpleNamespace
from typing import Any
from typing import Optional
from typing import cast

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from ddtrace import config
from ddtrace.appsec._constants import APPSEC
from ddtrace.appsec._contrib import aiohttp as aiohttp_appsec

# The function behind ddtrace.appsec.trace_utils.block_request; that module's re-export is
# implicit, which mypy rejects.
from ddtrace.appsec._trace_utils import block_request
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib.internal.aiohttp.middlewares import REQUEST_CONFIG_KEY
from ddtrace.contrib.internal.aiohttp.middlewares import trace_app
from ddtrace.contrib.internal.web_framework import RequestInspectionDetails
from ddtrace.contrib.internal.web_framework import async_blocking_execute_adapter
from ddtrace.contrib.internal.web_framework import run_web_framework_request_async
from ddtrace.internal import core
from ddtrace.internal.settings.asm import config as asm_config
from tests.appsec import rules
from tests.utils import override_global_config
from tests.utils import scoped_tracer


# Marks responses built by the shared adapter, so tests can tell which path served a block.
BLOCKED_BY = "X-Blocked-By"
SHARED_ADAPTER = "shared-adapter"
SCANNER_HEADERS = {"User-Agent": "dd-test-scanner-log-block"}
# aiohttp's own AppSec inspection, removed in the adopted mode.
AIOHTTP_INSPECTION = (
    ("aiohttp.request.start", aiohttp_appsec._on_request_start),
    ("aiohttp.request.response", aiohttp_appsec._on_response),
)


def request_details(kwargs: Mapping[str, Any]) -> RequestInspectionDetails:
    request = kwargs["request"]
    return RequestInspectionDetails(
        peer_ip=request.remote,
        cookies=dict(request.cookies),
        path_params=dict(request.match_info),
    )


def complete(event: WebFrameworkRequestEvent, result: Any, error: Optional[BaseException]) -> None:
    outcome = result if result is not None else error
    if isinstance(outcome, web.StreamResponse):
        event.response_status_code = outcome.status
        event.response_headers = dict(outcome.headers)
    else:
        event.response_status_code = None
        event.response_headers = {}


def build_response(status: int, headers: Mapping[str, str], body: bytes) -> web.Response:
    return web.Response(status=status, headers={**headers, BLOCKED_BY: SHARED_ADAPTER}, body=body)


execute = async_blocking_execute_adapter(
    request_details=request_details,
    is_response_object=lambda outcome: isinstance(outcome, web.StreamResponse),
    extract_body=lambda response: None,
    build_response=build_response,
)


@web.middleware
async def shared_blocking(request: web.Request, handler: Any) -> web.StreamResponse:
    def prepare() -> WebFrameworkRequestEvent:
        return WebFrameworkRequestEvent(
            http_operation="aiohttp.shared_adapter",
            component=config.aiohttp.integration_name,
            integration_config=config.aiohttp,
            # Same service as the trace middleware's span, so AppSec reports on that entry span.
            service=request[REQUEST_CONFIG_KEY]["service"],
            request_method=request.method,
            request_url=str(request.url),
            request_headers=cast(MutableMapping[str, str], request.headers),
            query=request.rel_url.raw_query_string,
            headers_case_sensitive=True,
        )

    response = await run_web_framework_request_async(
        lambda request: handler(request), (), {"request": request}, prepare=prepare, complete=complete, execute=execute
    )
    return cast(web.StreamResponse, response)


def make_app(calls: list[str]) -> web.Application:
    async def ok(request: web.Request) -> web.Response:
        calls.append("ok")
        await asyncio.sleep(0)
        return web.Response(text="ok")

    async def not_found(request: web.Request) -> web.Response:
        calls.append("not_found")
        await asyncio.sleep(0)
        return web.Response(status=404, text="missing")

    async def sdk_block(request: web.Request) -> web.Response:
        calls.append("sdk_block")
        # The blocking section must survive the task switch.
        await asyncio.sleep(0)
        block_request()
        return web.Response(text="not blocked")

    app = web.Application(middlewares=[shared_blocking])
    app.router.add_get("/ok", ok)
    app.router.add_get("/not_found", not_found)
    app.router.add_get("/sdk_block", sdk_block)
    trace_app(app)
    return app


@pytest.fixture(params=["adopted", "coexisting"])
def mode(request: Any) -> Iterator[str]:
    removed = request.param == "adopted"
    if removed:
        for event_name, handler in AIOHTTP_INSPECTION:
            core.reset_listeners(event_name, handler)
    try:
        yield request.param
    finally:
        if removed:
            for event_name, handler in AIOHTTP_INSPECTION:
                core.on(event_name, handler)


@pytest.fixture
def interface() -> Iterator[SimpleNamespace]:
    """A traced app on a running test server; the shared conftest reads spans from ``interface.tracer``."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    calls: list[str] = []
    with scoped_tracer() as tracer:
        server = TestServer(make_app(calls), host="localhost")
        loop.run_until_complete(server.start_server())
        try:
            yield SimpleNamespace(tracer=tracer, loop=loop, server=server, calls=calls)
        finally:
            loop.run_until_complete(server.close())
            loop.close()
            asyncio.set_event_loop(None)


def serve(
    interface: SimpleNamespace,
    path: str,
    rule_file: Optional[str] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> tuple[int, Mapping[str, str], str]:
    """Send one request with AppSec enabled; return the status, headers and body."""
    settings: dict[str, Any] = {"_asm_enabled": True}
    if rule_file is not None:
        settings["_asm_static_rule_file"] = rule_file

    async def fetch() -> tuple[int, Mapping[str, str], str]:
        async with aiohttp.ClientSession() as session:
            async with session.get(interface.server.make_url(path), headers=headers) as response:
                return response.status, dict(response.headers), await response.text()

    with override_global_config(settings):
        interface.tracer._recreate()
        assert asm_config._asm_libddwaf_available
        return cast(tuple[int, Mapping[str, str], str], interface.loop.run_until_complete(fetch()))


def assert_blocked(
    mode: str, status: int, headers: Mapping[str, str], get_entry_span_tag: Any, waf_block: bool = True
) -> None:
    assert status == 403
    assert get_entry_span_tag("http.status_code") == "403"
    if waf_block:
        # Set from WAF results; an SDK block has none.
        assert get_entry_span_tag(APPSEC.BLOCKED) == "true"
    if mode == "adopted":
        assert headers.get(BLOCKED_BY) == SHARED_ADAPTER


def test_unblocked_request_reaches_handler(mode: str, interface: SimpleNamespace) -> None:
    status, headers, body = serve(interface, "/ok")
    assert status == 200
    assert body == "ok"
    assert BLOCKED_BY not in headers
    assert interface.calls == ["ok"]


def test_request_phase_block(mode: str, interface: SimpleNamespace, get_entry_span_tag: Any) -> None:
    status, headers, _ = serve(interface, "/ok", headers=SCANNER_HEADERS)
    assert_blocked(mode, status, headers, get_entry_span_tag)
    assert interface.calls == []


def test_response_phase_block(mode: str, interface: SimpleNamespace, get_entry_span_tag: Any) -> None:
    status, headers, _ = serve(interface, "/not_found", rule_file=rules.RULES_SRB_RESPONSE)
    assert_blocked(mode, status, headers, get_entry_span_tag)
    assert interface.calls == ["not_found"]


def test_sdk_block_after_await(mode: str, interface: SimpleNamespace, get_entry_span_tag: Any) -> None:
    status, headers, _ = serve(interface, "/sdk_block")
    assert_blocked(mode, status, headers, get_entry_span_tag, waf_block=False)
    assert interface.calls == ["sdk_block"]
