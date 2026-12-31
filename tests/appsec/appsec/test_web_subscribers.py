import pytest

from ddtrace import config
from ddtrace._trace.web_framework import WebFrameworkRequestEvent
from ddtrace.appsec import _asm_request_context
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._contrib.web.subscribers import AppSecRequestBlockedSubscriber
from ddtrace.appsec._contrib.web.subscribers import AppSecResponseBodySubscriber
from ddtrace.appsec._utils import Block_config
from ddtrace.contrib.internal.web_blocking import blocked_response
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.span_bus import span_from_context
from tests.utils import override_global_config


REDIRECT = {"type": "none", "status_code": 303, "location": "https://blocked.example"}


@pytest.fixture(autouse=True)
def appsec():
    with override_global_config({"_asm_enabled": True}):
        AppSecRequestBlockedSubscriber.register()
        AppSecResponseBodySubscriber.register()
        yield


def _request():
    return core.context_with_event(
        WebFrameworkRequestEvent(
            http_operation="test.request",
            component="test",
            integration_config=config.asgi,
            request_method="GET",
            request_url="http://localhost/",
            request_headers={},
            headers_case_sensitive=True,
        )
    )


def _start_appsec(ctx):
    _asm_request_context.start_context(None, span_from_context(ctx), "")
    return _asm_request_context.get_active_asm_context()


def _blocked_response(ctx, exception=None):
    return blocked_response(
        ctx,
        exception,
        method="GET",
        get_url=lambda: "http://localhost/",
        query=None,
        integration_config=config.asgi,
    )


@pytest.mark.parametrize("nested", [False, True])
def test_late_response_ignores_the_block_of_another_request(nested):
    def ended_request():
        with _request() as ctx:
            _start_appsec(ctx)
        return ctx

    late = None if nested else ended_request()
    with _request() as ctx:
        _start_appsec(ctx)
        late = late or ended_request()
        _asm_request_context.set_blocked(Block_config(**REDIRECT))
        assert _blocked_response(late) is None
        assert _blocked_response(ctx)[0] == 303


def test_block_is_read_from_the_owning_request():
    with _request() as ctx:
        _start_appsec(ctx)
        _asm_request_context.set_blocked(Block_config(**REDIRECT))
        with _request() as other:
            _start_appsec(other)
            assert _blocked_response(ctx)[0] == 303
            assert _blocked_response(other) is None


@pytest.mark.parametrize("block", [REDIRECT, Block_config(**REDIRECT)])
def test_blocking_exception_blocks_only_its_request(block):
    with _request() as ctx:
        env = _start_appsec(ctx)
        with _request() as other:
            other_env = _start_appsec(other)
            assert _blocked_response(ctx, BlockingException(block))[0] == 303
        assert env.blocked.status_code == 303
        assert other_env.blocked is None


def test_blocking_exception_keeps_its_response_after_the_request_ended():
    with _request() as other:
        other_env = _start_appsec(other)
        with _request() as ctx:
            _start_appsec(ctx)
        status, headers, _ = _blocked_response(ctx, BlockingException(Block_config(**REDIRECT)))
        assert (status, headers["location"]) == (303, REDIRECT["location"])
        assert other_env.blocked is None
    status, headers, _ = _blocked_response(ctx, BlockingException(Block_config(**REDIRECT)))
    assert (status, headers["location"]) == (303, REDIRECT["location"])


def test_inspection_keeps_the_headers_of_an_earlier_part():
    with _request() as ctx:
        env = _start_appsec(ctx)
        headers = {"content-type": "application/json"}
        core.dispatch_event(WebResponseBodyEvent(context=ctx, body=[], headers=headers, status_code=200))
        core.dispatch_event(WebResponseBodyEvent(context=ctx, body=[b"{}"], headers=None, status_code=200))
        assert env.waf_addresses[SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES] == headers
