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
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.constants import RESPONSE_HEADERS
from ddtrace.internal.constants import STATUS_403_TYPE_AUTO
from ddtrace.internal.core.events.web import WebRequestBlockedEvent
from ddtrace.internal.core.events.web import WebRequestInspectEvent
from ddtrace.internal.core.events.web import WebRequestReturnedEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_bus import find_span_on_context


logger = get_logger(__name__)


def _on_request_inspect(event: WebRequestInspectEvent) -> None:
    if event.skip_blocked and get_blocked():
        return
    call_waf_callback()
    if block_config := get_blocked():
        event.blocking_exception = BlockingException(block_config)


def _on_request_blocked(event: WebRequestBlockedEvent) -> None:
    """Provide the response of a blocked request, and describe it on the request span."""
    if event.exception is not None:
        set_blocked_dict(event.exception.args[0] or STATUS_403_TYPE_AUTO)
    block_config = get_blocked()
    if block_config is None:
        if event.exception is None:
            return
        block_config = Block_config()

    block_headers, content = build_blocked_response(block_config)
    headers = {**dict(block_headers), "Content-Length": str(len(content))}
    status = block_config.status_code
    # Set the response first: failing to tag the span must not let the request through.
    event.response_override = status, headers, content

    span = find_span_on_context(event.context)
    if span is None:
        return
    method = query = user_agent = None
    try:
        span._set_attribute(RESPONSE_HEADERS + ".content-length", str(len(content)))
        # The application's own content type stays if its response already started.
        if block_config.type != "none" and span.get_tag(RESPONSE_HEADERS + ".content-type") is None:
            span._set_attribute(RESPONSE_HEADERS + ".content-type", block_config.content_type)
        integration_config = event.config
        if url := event.get_url():
            set_url_tags_server(integration_config, span, url, event.query, raw_uri=event.raw_uri)
        if event.query and integration_config.trace_query_string:
            query = event.query
        method = event.method or None
        # A context that already ended has no event anymore. Its span got the user agent when the request started.
        if (request_event := getattr(event.context, "event", None)) is not None:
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


def _on_response_body(event: WebResponseBodyEvent) -> None:
    if event.status_code is not None:
        _inspect_response(event)
        return
    if not event.is_chunk:
        _set_headers_and_response(event.body, event.headers)
        return
    _set_headers_and_response_chunk(event.body, event.headers, event.is_subapp)
    if block_config := get_blocked():
        event.blocking_exception = BlockingException(block_config)


def _on_request_returned(event: WebRequestReturnedEvent) -> None:
    _on_context_ended(event.context, event.exc_info)


def listen() -> None:
    core.on(WebRequestInspectEvent.event_name, _on_request_inspect)
    core.on(WebRequestBlockedEvent.event_name, _on_request_blocked)
    core.on(WebResponseBodyEvent.event_name, _on_response_body)
    core.on(WebRequestReturnedEvent.event_name, _on_request_returned)
