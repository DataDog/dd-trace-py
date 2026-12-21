import asyncio
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import cast
from unittest.mock import Mock
from unittest.mock import call

import pytest

from ddtrace.appsec import _asm_request_context as asm
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._contrib.web_framework.subscribers import AppSecWebFrameworkSubscriber
from ddtrace.appsec._utils import Block_config
from ddtrace.contrib._events.web_framework import WebFrameworkBlockResponseEvent
from ddtrace.contrib._events.web_framework import WebFrameworkEvents
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib._events.web_framework import WebFrameworkRequestInspectEvent
from ddtrace.contrib.internal.web_framework import RequestInspectionDetails
from ddtrace.contrib.internal.web_framework import async_blocking_execute_adapter
from ddtrace.contrib.internal.web_framework import blocking_execute_adapter
from ddtrace.contrib.internal.web_framework import run_web_framework_request
from ddtrace.contrib.internal.web_framework import run_web_framework_request_async
from ddtrace.internal import core
from ddtrace.internal.appsec import product_subscribers
from ddtrace.internal.constants import BLOCKING_SECTION_DEPTH_KEY
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.utils import Block_config as BlockConfigProtocol
from tests.appsec import rules
from tests.appsec.utils import asm_context
from tests.appsec.utils import get_triggers
from tests.appsec.utils import is_blocked


@dataclass
class Response:
    status: int
    headers: Mapping[str, str]
    body: Any


def complete(event: WebFrameworkRequestEvent, result: Any, error: Optional[BaseException]) -> None:
    event.response_status_code = result.status if isinstance(result, Response) else None
    event.response_headers = result.headers if isinstance(result, Response) else {}


execute = blocking_execute_adapter(
    request_details=lambda kwargs: RequestInspectionDetails("192.0.2.1", {"session": "abc"}, kwargs),
    is_response_object=lambda result: isinstance(result, Response),
    extract_body=lambda result: result.body,
    build_response=Response,
)


def request_event(component: str = "framework") -> WebFrameworkRequestEvent:
    return WebFrameworkRequestEvent(
        http_operation=f"{component}.request",
        component=component,
        integration_config=IntegrationConfig(Config(), component),
        service=None,
        request_method="GET",
        request_url="http://example.test/items/42?search=one&search=two&empty=",
        request_headers={"Accept": "text/html"},
        query="search=one&search=two&empty=",
        request_route="/items/{item_id}",
        headers_case_sensitive=True,
    )


def run(event: WebFrameworkRequestEvent, callback: Any) -> Any:
    return run_web_framework_request(
        callback, (), {"item_id": "42"}, prepare=lambda: event, complete=complete, execute=execute
    )


async_execute = async_blocking_execute_adapter(
    request_details=lambda kwargs: RequestInspectionDetails("192.0.2.1", {"session": "abc"}, kwargs),
    is_response_object=lambda result: isinstance(result, Response),
    extract_body=lambda result: result.body,
    build_response=Response,
)


def run_async(event: WebFrameworkRequestEvent, callback: Any) -> Any:
    # asyncio.run copies the current contextvars, so the handler task sees the active ASM context.
    return asyncio.run(
        run_web_framework_request_async(
            callback, (), {"item_id": "42"}, prepare=lambda: event, complete=complete, execute=async_execute
        )
    )


@pytest.fixture(autouse=True)
def restore_registration(tracer: Any) -> Iterator[None]:
    yield
    product_subscribers.unregister()
    if asm_config._asm_enabled:
        product_subscribers.register()


@pytest.mark.parametrize("component", ["flask", "bottle", "another_framework"])
@pytest.mark.parametrize("phase", ["request", "response", "sdk"])
def test_shared_blocking_for_any_framework(component: str, phase: str, monkeypatch: pytest.MonkeyPatch) -> None:
    event = request_event(component)
    body = Mock()
    response = Response(200, {"X-Application": "original"}, body)
    callback = Mock(return_value=response)
    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}):
        environment = asm.get_active_asm_context()
        assert environment is not None
        original_block = Block_config(status_code=429)
        calls = []

        def evaluate(*args: Any, **kwargs: Any) -> None:
            assert asm.get_active_asm_context() is environment
            status = asm.get_waf_address(SPAN_DATA_NAMES.RESPONSE_STATUS)
            calls.append(status)
            if (phase == "request" and status is None) or (phase == "response" and status == "200"):
                asm.set_blocked(original_block)

        monkeypatch.setattr(asm, "call_waf_callback", evaluate)
        if phase == "sdk":
            callback.side_effect = lambda **kwargs: asm.block_request()
        result = run(event, callback)
        assert result.status == event.response_status_code == (403 if phase == "sdk" else 429)
        assert "X-Application" not in result.headers
        assert result.headers["Content-Type"] == "text/html"
        assert int(result.headers["Content-Length"]) == len(result.body)
        assert asm.get_active_asm_context() is environment
        assert asm.get_waf_address(SPAN_DATA_NAMES.RESPONSE_STATUS) == str(result.status)
        assert asm.get_waf_address(SPAN_DATA_NAMES.REQUEST_QUERY) == {"search": ["one", "two"], "empty": [""]}
        assert asm.get_waf_address(SPAN_DATA_NAMES.REQUEST_COOKIES) == {"session": "abc"}
        assert asm.get_waf_address(SPAN_DATA_NAMES.REQUEST_PATH_PARAMS) == {"item_id": "42"}
        assert asm.get_ip() == "192.0.2.1"
        assert callback.call_count == int(phase != "request")
        assert body.mock_calls == ([] if phase != "response" else [call.close()])
        assert calls


@pytest.mark.parametrize("phase", ["request", "response"])
def test_shared_subscriber_uses_real_waf(phase: str) -> None:
    event = request_event()
    settings: dict[str, Any] = {"_asm_enabled": True, "_ep_enabled": False}
    if phase == "request":
        event.request_headers["User-Agent"] = "dd-test-scanner-log-block"
    else:
        settings["_asm_static_rule_file"] = rules.RULES_SRB_RESPONSE
    body = Mock()
    callback = Mock(return_value=Response(404, {}, body))
    with asm_context(config=settings) as span:
        result = run(event, callback)
        assert result.status == event.response_status_code == 403
        assert result.body
        assert asm.get_blocked() is not None
        assert callback.call_count == int(phase == "response")
        assert body.mock_calls == ([call.close()] if phase == "response" else [])
    assert is_blocked(span)
    assert get_triggers(span)


def test_outer_adapter_owns_response_inspection_with_real_waf() -> None:
    # The inner adapter's response is replaced by the outer one; the WAF must see the response the client gets.
    inner_response = Response(200, {}, b"inner")
    outer_body = Mock()
    depths = []

    def inner_callback(**kwargs: Any) -> Response:
        depths.append(core.find_item(BLOCKING_SECTION_DEPTH_KEY))
        return inner_response

    def outer_callback(**kwargs: Any) -> Response:
        depths.append(core.find_item(BLOCKING_SECTION_DEPTH_KEY))
        assert run(request_event(), inner_callback) is inner_response
        return Response(404, {}, outer_body)

    settings = {"_asm_enabled": True, "_ep_enabled": False, "_asm_static_rule_file": rules.RULES_SRB_RESPONSE}
    with asm_context(config=settings) as span:
        result = run(request_event(), outer_callback)
        assert result.status == 403
        assert outer_body.mock_calls == [call.close()]
        assert depths == [1, 2]
        # The section closes with its request context.
        assert core.find_item(BLOCKING_SECTION_DEPTH_KEY) is None
    assert is_blocked(span)


@pytest.mark.parametrize("block_type", ["json", "html", "none"])
def test_block_rendering_honors_configuration(block_type: str) -> None:
    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}):
        block = Block_config(type=block_type, status_code=307 if block_type == "none" else 451, location="/blocked")
        asm.set_blocked(block)
        # The legacy shared protocol's get() annotation excludes None; rendering reads only attributes.
        notification = WebFrameworkBlockResponseEvent(cast(BlockConfigProtocol, block))
        core.dispatch_event(notification)
        assert notification.response is not None
        status, headers, body = notification.response
        assert status == block.status_code
        assert int(headers["Content-Length"]) == len(body)
        if block_type == "none":
            assert body == b""
            assert headers["Location"] == "/blocked"
        else:
            assert headers["Content-Type"] == ("text/html" if block_type == "html" else "application/json")
            assert body


def test_inactive_appsec_does_not_inspect_or_replace_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asm_config, "_asm_enabled", False)
    AppSecWebFrameworkSubscriber.register()
    evaluate = Mock()
    monkeypatch.setattr(asm, "call_waf_callback", evaluate)
    body = Mock()
    response = Response(201, {"X-Application": "kept"}, body)
    event = request_event()
    assert run(event, Mock(return_value=response)) is response
    assert event.response_status_code == 201
    evaluate.assert_not_called()
    assert body.mock_calls == []


def test_configured_client_ip_header_rejection_is_kept() -> None:
    # The configured header is missing, so the peer address must not be used as the client IP.
    config = {"_asm_enabled": True, "_ep_enabled": False, "_client_ip_header": "X-Use-This"}
    with asm_context(config=config):
        run(request_event(), Mock(return_value=Response(200, {}, b"ok")))
        assert not asm.get_ip()


@pytest.mark.parametrize(
    "request_url",
    ["http://example.test/items/42", "http://example.test/items/42?search=one&search=two&empty="],
)
def test_raw_uri_includes_query(request_url: str) -> None:
    event = request_event()
    event.request_url = request_url
    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}):
        run(event, Mock(return_value=Response(200, {}, b"ok")))
        assert asm.get_waf_address(SPAN_DATA_NAMES.REQUEST_URI_RAW) == "/items/42?search=one&search=two&empty="


def test_shared_inspection_does_not_receive_bottle_inspection_event(monkeypatch: pytest.MonkeyPatch) -> None:
    # Bottle dispatches web.request.inspect with a bare request event that has no request_event attribute.
    assert WebFrameworkEvents.WEB_REQUEST_INSPECT.value not in AppSecWebFrameworkSubscriber.event_names
    evaluate = Mock()
    monkeypatch.setattr(asm, "call_waf_callback", evaluate)
    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}):
        core.dispatch(WebFrameworkEvents.WEB_REQUEST_INSPECT.value, (request_event("bottle"),))
    evaluate.assert_not_called()


def test_inspection_without_asm_context_does_not_run_waf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asm_config, "_asm_enabled", True)
    evaluate = Mock()
    monkeypatch.setattr(asm, "call_waf_callback", evaluate)
    AppSecWebFrameworkSubscriber.on_event(WebFrameworkRequestInspectEvent(request_event(), None, {}, {}))
    evaluate.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("exploit_prevention", [False, True])
def test_registration_is_owned_by_appsec(
    enabled: bool, exploit_prevention: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_subscribers.unregister()
    monkeypatch.setattr(asm_config, "_asm_enabled", enabled)
    monkeypatch.setattr(asm_config, "_ep_enabled", exploit_prevention)
    handler = Mock()
    monkeypatch.setattr(AppSecWebFrameworkSubscriber, "_event_handlers", (handler,))
    product_subscribers.register()
    product_subscribers.register()
    notification = WebFrameworkBlockResponseEvent(cast(BlockConfigProtocol, Block_config()))
    core.dispatch_event(notification)
    assert handler.call_count == int(enabled)
    AppSecWebFrameworkSubscriber.unregister()
    product_subscribers.register()
    core.dispatch_event(notification)
    assert handler.call_count == 2 * int(enabled)
    product_subscribers.unregister()
    core.dispatch_event(notification)
    assert handler.call_count == 2 * int(enabled)


def test_blocking_section_closes_when_adapter_returns() -> None:
    # The context outlives the section here, as it does when reused or copied into a task.
    previous = Mock()
    event = request_event()
    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}, block_request_callable=previous):
        with core.context_with_event(event):
            for _ in range(2):
                result = execute(event, Mock(return_value=Response(200, {}, b"ok")), {"item_id": "42"}, complete)
                assert result.status == 200
                assert core.find_item(BLOCKING_SECTION_DEPTH_KEY) is None
            asm.block_request()
    previous.assert_called_once_with()


@pytest.mark.parametrize("outcome", ["success", "error", "block"])
def test_sdk_blocking_in_section_leaves_outer_callback(outcome: str) -> None:
    # Inside the section, SDK blocking raises for the adapter to catch; outside, the integration's callback still runs.
    previous = Mock()
    event = request_event()
    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}, block_request_callable=previous):
        environment = asm.get_active_asm_context()
        assert environment is not None
        callback = Mock(return_value=Response(200, {}, b"ok"))
        if outcome == "error":
            callback.side_effect = ValueError("application failure")
            with pytest.raises(ValueError, match="application failure"):
                run(event, callback)
        else:
            if outcome == "block":
                callback.side_effect = lambda **kwargs: asm.block_request()
            result = run(event, callback)
            assert result.status == (403 if outcome == "block" else 200)
        assert environment.block_callable is previous
        asm.block_request()
        previous.assert_called_once_with()


@pytest.mark.parametrize("phase", ["request", "response"])
def test_async_adapter_blocks_with_real_waf(phase: str) -> None:
    event = request_event()
    settings: dict[str, Any] = {"_asm_enabled": True, "_ep_enabled": False}
    if phase == "request":
        event.request_headers["User-Agent"] = "dd-test-scanner-log-block"
    else:
        settings["_asm_static_rule_file"] = rules.RULES_SRB_RESPONSE
    body = Mock()
    handled = Mock()

    async def handler(**kwargs: Any) -> Response:
        handled()
        await asyncio.sleep(0)
        return Response(404, {}, body)

    with asm_context(config=settings) as span:
        result = run_async(event, handler)
        assert result.status == event.response_status_code == 403
        assert handled.call_count == int(phase == "response")
        assert body.mock_calls == ([call.close()] if phase == "response" else [])
    assert is_blocked(span)


def test_async_sdk_blocking_after_await() -> None:
    # The blocking section must survive the task switch at the await.
    async def handler(**kwargs: Any) -> Response:
        await asyncio.sleep(0)
        assert core.find_item(BLOCKING_SECTION_DEPTH_KEY) == 1
        asm.block_request()
        return Response(200, {}, b"not blocked")

    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}):
        result = run_async(request_event(), handler)
        assert result.status == 403


def test_async_task_outliving_the_section_does_not_raise() -> None:
    # A task created inside the section copies the request context; once the adapter returns,
    # SDK blocking there must fall back to the integration's callback instead of raising.
    previous = Mock()
    outcomes = []

    async def main() -> None:
        release = asyncio.Event()

        async def background() -> None:
            await release.wait()
            try:
                asm.block_request()
                outcomes.append("returned")
            except BaseException as exc:
                outcomes.append(type(exc).__name__)

        tasks = []

        async def handler(**kwargs: Any) -> Response:
            tasks.append(asyncio.create_task(background()))
            return Response(200, {}, b"ok")

        result = await run_web_framework_request_async(
            handler, (), {"item_id": "42"}, prepare=request_event, complete=complete, execute=async_execute
        )
        assert result.status == 200
        release.set()
        await tasks[0]

    with asm_context(config={"_asm_enabled": True, "_ep_enabled": False}, block_request_callable=previous):
        asyncio.run(main())
    assert outcomes == ["returned"]
    previous.assert_called_once_with()
