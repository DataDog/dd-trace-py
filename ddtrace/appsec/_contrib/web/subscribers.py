"""AppSec handling of the web request events that does not depend on the framework."""

from collections.abc import Callable
import json
from typing import Any

from ddtrace.appsec._asm_request_context import _on_context_ended
from ddtrace.appsec._asm_request_context import _set_headers_and_response
from ddtrace.appsec._asm_request_context import _set_headers_and_response_chunk
from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import set_blocked_dict
from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._utils import Block_config
from ddtrace.appsec._utils import build_blocked_response
from ddtrace.contrib.internal.trace_utils_base import _get_request_header_user_agent
from ddtrace.contrib.internal.trace_utils_base import http_block_metadata
from ddtrace.contrib.internal.trace_utils_base import name_blocked_request_span
from ddtrace.contrib.internal.trace_utils_base import set_url_tags_server
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.constants import RESPONSE_HEADERS
from ddtrace.internal.constants import STATUS_403_TYPE_AUTO
from ddtrace.internal.core.events.web import WebRequestBlockedEvent
from ddtrace.internal.core.events.web import WebRequestInspectEvent
from ddtrace.internal.core.events.web import WebRequestReturnedEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_bus import find_span_on_context


logger = get_logger(__name__)


class AppSecRequestInspectSubscriber(Subscriber):
    event_names = (WebRequestInspectEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestInspectEvent) -> None:
        if event_instance.skip_blocked and get_blocked():
            return
        call_waf_callback()
        if block_config := get_blocked():
            event_instance.blocking_exception = BlockingException(block_config)


class AppSecRequestBlockedSubscriber(Subscriber):
    event_names = (WebRequestBlockedEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestBlockedEvent) -> None:
        """Provide the response of a blocked request, and describe it on the request span."""
        exception = event_instance.exception
        if exception is not None and event_instance.context.ended:
            # AppSec already dropped the state of this request. A lookup would find the one of a request around it.
            block_config = exception.args[0]
        else:
            if exception is not None:
                set_blocked_dict(exception.args[0] or STATUS_403_TYPE_AUTO)
            block_config = get_blocked()
        if block_config is None:
            if exception is None:
                return
            block_config = Block_config()

        # The request stays blocked if the page cannot be built, for example from an unreadable custom template.
        event_instance.response_override = 403, {}, b""
        block_headers, content = build_blocked_response(block_config)
        headers = {**dict(block_headers), "Content-Length": str(len(content))}
        status = block_config.status_code
        # Set the response first: failing to tag the span must not let the request through.
        event_instance.response_override = status, headers, content

        span = find_span_on_context(event_instance.context)
        if span is None:
            return
        method = query = user_agent = None
        try:
            span._set_attribute(RESPONSE_HEADERS + ".content-length", str(len(content)))
            # The application's own content type stays if its response already started.
            if block_config.type != "none" and span.get_tag(RESPONSE_HEADERS + ".content-type") is None:
                span._set_attribute(RESPONSE_HEADERS + ".content-type", block_config.content_type)
            integration_config = event_instance.config
            if url := event_instance.get_url():
                set_url_tags_server(integration_config, span, url, event_instance.query, raw_uri=event_instance.raw_uri)
            if event_instance.query and integration_config.trace_query_string:
                query = event_instance.query
            method = event_instance.method or None
            # A context that already ended has no event anymore. Its span got the user agent when the request started.
            if (request_event := getattr(event_instance.context, "event", None)) is not None:
                user_agent = _get_request_header_user_agent(
                    request_event.request_headers or {}, headers_are_case_sensitive=request_event.headers_case_sensitive
                )
        except Exception as e:
            logger.warning("Could not set some span tags on blocked request: %s", str(e))
        for key, value in http_block_metadata(method, status, query=query, user_agent=user_agent).items():
            span._set_attribute(key, value)
        name_blocked_request_span(span, method)


def _parse_json_parts(parts: list[bytes]) -> Callable[[], Any]:
    body = b"".join(parts)

    def parse() -> Any:
        try:
            return json.loads(body)
        except BaseException:
            return None

    return parse


def _inspect_response(event: WebResponseBodyEvent) -> None:
    if not asm_config._asm_enabled:
        return
    set_waf_address(SPAN_DATA_NAMES.RESPONSE_STATUS, str(event.status_code))
    set_waf_address(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES, event.headers)
    if event.is_blocked:
        return
    call_waf_callback()
    if not get_blocked():
        set_waf_address(SPAN_DATA_NAMES.RESPONSE_BODY, _parse_json_parts(event.body))
        call_waf_callback()
    if block_config := get_blocked():
        event.blocking_exception = BlockingException(block_config)


class AppSecResponseBodySubscriber(Subscriber):
    event_names = (WebResponseBodyEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebResponseBodyEvent) -> None:
        if event_instance.status_code is not None:
            _inspect_response(event_instance)
            return
        if not event_instance.is_chunk:
            _set_headers_and_response(event_instance.body, event_instance.headers)
            return
        _set_headers_and_response_chunk(event_instance.body, event_instance.headers, event_instance.is_subapp)
        if block_config := get_blocked():
            event_instance.blocking_exception = BlockingException(block_config)


class AppSecRequestReturnedSubscriber(Subscriber):
    event_names = (WebRequestReturnedEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestReturnedEvent) -> None:
        _on_context_ended(event_instance.context, event_instance.exc_info)
