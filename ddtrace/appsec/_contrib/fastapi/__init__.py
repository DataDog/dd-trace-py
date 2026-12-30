from collections import deque
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
import json
from typing import Any
from typing import Optional
from typing import cast

from ddtrace.appsec._asm_request_context import _call_waf
from ddtrace.appsec._asm_request_context import _call_waf_first
from ddtrace.appsec._asm_request_context import _on_context_ended
from ddtrace.appsec._asm_request_context import _set_headers_and_response_chunk
from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_active_asm_context
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import iast_disabled_taint_sources
from ddtrace.appsec._asm_request_context import report_truncated_request_body
from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._http_utils import get_header
from ddtrace.appsec._utils import Block_config
from ddtrace.appsec._utils import build_blocked_response
from ddtrace.contrib.internal.asgi.utils import bytes_to_str
from ddtrace.contrib.internal.trace_utils_base import _get_request_header_user_agent
from ddtrace.contrib.internal.trace_utils_base import http_block_metadata
from ddtrace.contrib.internal.trace_utils_base import set_url_tags_server
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.constants import RESPONSE_HEADERS
from ddtrace.internal.core import ExecutionContext
from ddtrace.internal.core.events import Event
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type
from ddtrace.internal.utils.http import parse_form_multipart
import ddtrace.vendor.xmltodict as xmltodict


logger = get_logger(__name__)

_ASGIMessage = dict[str, Any]
_ASGIReceive = Callable[[], Awaitable[Optional[_ASGIMessage]]]

_MAX_BUFFERED_MESSAGES = 1024
_INSPECTED_MEDIA_TYPES = frozenset((MediaType.JSON, MediaType.XML, MediaType.FORM_URLENCODED, MediaType.MULTIPART))


def _is_inspected(content_type: str) -> bool:
    return classify_media_type(content_type) in _INSPECTED_MEDIA_TYPES or content_type.lower().startswith("multipart/")


class _RequestBodyReader:
    """Collects a request body from ASGI messages until it is complete.

    The first messages are referenced, since they are buffered for the application anyway. The next ones are copied into
    a single buffer, because many small messages would use much more memory than their content.
    Once the body is over the size limit, its content is dropped and only its size is tracked. Span metrics report the
    size known so far, but the WAF only receives the size of the complete body.
    """

    def __init__(self, headers: Mapping[str, str], content_type: str, limit: int) -> None:
        self._headers = headers
        self._content_type = content_type
        self._media_type = classify_media_type(content_type)
        self._limit = limit
        self._chunks: list[bytes] = []
        self._tail = bytearray()
        self._size = 0
        self.active = True
        self.over_limit = False

    def close(self) -> None:
        self.active = False
        self._clear()

    def _clear(self) -> None:
        self._chunks.clear()
        self._tail.clear()

    def add(self, message: Optional[_ASGIMessage]) -> Any:
        """Add an ASGI message, and return the parsed body if this message completes it.

        None means that more messages are needed if the reader is still active, and that there is nothing to analyze
        otherwise.
        """
        try:
            return self._add(message)
        except Exception:
            logger.debug("asgi::failed to read request body", exc_info=True)
            self.close()
            return None

    def _add(self, message: Optional[_ASGIMessage]) -> Any:
        if message is None or message.get("type") != "http.request":
            self.close()
            return None
        chunk = message.get("body") or b""
        more_body = message.get("more_body", False)
        self._size += len(chunk)
        if self._size > self._limit:
            self._add_over_limit(more_body)
            return None
        if more_body:
            if len(self._chunks) < _MAX_BUFFERED_MESSAGES:
                self._chunks.append(chunk)
            else:
                self._tail += chunk
            return None
        body = b"".join((*self._chunks, self._tail, chunk)) if self._chunks else bytes(chunk)
        self.close()
        set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY_BYTE_LENGTH, self._size)
        return self._parse(body)

    def _add_over_limit(self, more_body: bool) -> None:
        if more_body and self.over_limit:
            report_truncated_request_body(self._size, self._limit)
            return
        self.over_limit = True
        final_size = self._declared_size() if more_body else self._size
        if final_size is None:
            report_truncated_request_body(self._size, self._limit)
            self._clear()
            return
        report_truncated_request_body(final_size, self._limit)
        self.close()
        set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY_BYTE_LENGTH, final_size)

    def _declared_size(self) -> Optional[int]:
        """Return the Content-Length, or None if it cannot be the size of the complete body.

        Servers ignore it if there is a Transfer-Encoding, and it is wrong if more bytes were already received.
        """
        if get_header(self._headers, "transfer-encoding"):
            return None
        content_length = get_header(self._headers, "content-length") or ""
        if not content_length.isdecimal() or len(content_length) > 18:
            return None
        return size if (size := int(content_length)) >= self._size else None

    def _parse(self, body: bytes) -> Any:
        try:
            with iast_disabled_taint_sources():
                if self._media_type is MediaType.JSON:
                    return json.loads(body.decode()) if body else None
                if self._media_type is MediaType.XML:
                    return xmltodict.parse(body)
                return parse_form_multipart(body.decode(), {"content-type": self._content_type}) or None
        except Exception:
            logger.debug("asgi::failed to parse request body", exc_info=True)
            return None


def _inspect_late_message(
    reader: _RequestBodyReader, message: Optional[_ASGIMessage], request_context: ExecutionContext[Event]
) -> None:
    """Inspect a message that the application received itself, and block the request if needed.

    The message can be received while another request is current, for example if the application streams the body to
    another application in the same process. The body belongs to request_context, along with the other addresses.
    It is inspected until the response of request_context starts: a middleware can still hold back the response of a
    mounted application, which shares the same addresses.
    """
    with core.activate_context(request_context):
        if get_active_asm_context() is None or request_context.get_item("response_started"):
            reader.close()
            return
        body = reader.add(message)
        if reader.active:
            return
        if body is not None:
            set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY, body)
        call_waf_callback()
        if blocked := get_blocked():
            raise BlockingException(blocked, request_context=request_context)


async def _receive_or_error(receive: _ASGIReceive) -> tuple[Optional[_ASGIMessage], Optional[Exception]]:
    """Return the errors raised by receive, to tell them apart from the timeout of asyncio.wait_for."""
    try:
        return await receive(), None
    except Exception as e:
        return None, e


async def _on_asgi_request_parse_body(receive: _ASGIReceive, headers: Mapping[str, str]) -> tuple[_ASGIReceive, Any]:
    limit = cast(int, asm_config._body_parsing_size_limit)
    if not asm_config._asm_enabled or limit <= 0:
        return receive, None
    content_type = (headers.get("content-type") or get_header(headers, "content-type") or "").strip()
    if not _is_inspected(content_type):
        return receive, None

    # This must not be imported globally due to 3rd party patching timeline
    import asyncio

    timeout = cast(float, asm_config._fast_api_async_body_timeout)
    reader = _RequestBodyReader(headers, content_type, limit)
    messages: deque[Optional[_ASGIMessage]] = deque()
    error: Optional[Exception] = None
    body = None
    try:
        asyncio.get_running_loop()
        while reader.active and not reader.over_limit and len(messages) < _MAX_BUFFERED_MESSAGES:
            message, error = await asyncio.wait_for(_receive_or_error(receive), timeout)
            if error is not None:
                break
            messages.append(message)
            body = reader.add(message)
    except asyncio.TimeoutError:
        logger.debug("asgi::request body not received in time, it will be inspected as the application reads it")
    except Exception:
        logger.debug("asgi::request body not read, it will be inspected as the application reads it", exc_info=True)

    request_context = core.current if reader.active else None

    async def receive_wrapped() -> Optional[_ASGIMessage]:
        nonlocal error
        if messages:
            return messages.popleft()
        if error is not None:
            receive_error, error = error, None
            raise receive_error
        message = await receive()
        if request_context is not None and reader.active:
            try:
                _inspect_late_message(reader, message, request_context)
            except Exception:
                logger.debug("asgi::failed to inspect request body", exc_info=True)
        return message

    return receive_wrapped, body


def _asgi_make_block_content(ctx: ExecutionContext[Event], url: str) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    middleware = ctx.get_item("middleware")
    req_span = ctx.get_item("req_span")
    headers = ctx.get_item("headers")
    environ = ctx.get_item("environ")
    if req_span is None:
        raise ValueError("request span not found")
    block_config = get_blocked() or Block_config()
    block_headers, content = build_blocked_response(block_config)
    resp_headers = [(name.encode(), value.encode()) for name, value in block_headers]
    status = block_config.status_code
    method = query = user_agent = None
    try:
        req_span._set_attribute(RESPONSE_HEADERS + ".content-length", str(len(content)))
        query_string = environ.get("QUERY_STRING")
        # Request-start tagging keeps escaped characters in url.path; a sub-app span never had the raw path.
        raw_path = None if ctx.get_item("is_subapp") else environ.get("raw_path")
        set_url_tags_server(
            middleware.integration_config,
            req_span,
            url,
            query_string,
            raw_uri=bytes_to_str(raw_path) if raw_path else None,
        )
        if query_string and middleware._config.trace_query_string:
            query = query_string
        method = environ.get("REQUEST_METHOD") or None
        user_agent = _get_request_header_user_agent(headers, headers_are_case_sensitive=True)
    except Exception as e:
        logger.warning("Could not set some span tags on blocked request: %s", str(e))
    for key, value in http_block_metadata(method, status, query=query, user_agent=user_agent).items():
        req_span._set_attribute(key, value)
    resp_headers.append((b"Content-Length", str(len(content)).encode()))
    return status, resp_headers, content


def listen() -> None:
    core.on("asgi.request.parse.body", _on_asgi_request_parse_body, "await_receive_and_body")
    core.on("asgi.block.started", _asgi_make_block_content, "status_headers_content")

    core.on("asgi.start_request", _call_waf_first)
    core.on("asgi.start_response", _call_waf)
    core.on("asgi.finalize_response", _set_headers_and_response_chunk)

    core.on("context.ended.asgi.__call__", _on_context_ended)
