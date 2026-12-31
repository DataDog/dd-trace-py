from ddtrace import config
from ddtrace._trace.web_framework import WebFrameworkRequestEvent
from ddtrace.appsec import _asm_request_context
from ddtrace.appsec._contrib.web.subscribers import AppSecRequestBlockedSubscriber
from ddtrace.appsec._utils import Block_config
from ddtrace.contrib.internal.web_blocking import blocked_response
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.span_bus import span_from_context
from tests.utils import override_global_config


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


def test_late_blocking_exception_does_not_block_the_request_around_it():
    AppSecRequestBlockedSubscriber.register()
    block = Block_config(type="none", status_code=303, location="https://blocked.example")
    with override_global_config({"_asm_enabled": True}), _request() as outer:
        _asm_request_context.start_context(None, span_from_context(outer), "")
        with _request() as ctx:
            _asm_request_context.start_context(None, span_from_context(ctx), "")
        status, headers, _ = blocked_response(
            ctx,
            BlockingException(block),
            method="GET",
            get_url=lambda: "http://localhost/",
            query=None,
            integration_config=config.asgi,
        )
        assert (status, headers["location"]) == (303, "https://blocked.example")
        assert _asm_request_context.get_blocked() is None
