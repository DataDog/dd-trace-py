from collections.abc import Awaitable
from collections.abc import Mapping
from typing import Any
from typing import Callable
from typing import Optional

from ddtrace.appsec._asm_request_context import _on_context_ended
from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_active_asm_context
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import iast_disabled_taint_sources
from ddtrace.appsec._asm_request_context import set_block_request_callable
from ddtrace.appsec._asm_request_context import set_blocked
from ddtrace.appsec._asm_request_context import set_body_response
from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._contrib.aiohttp._utils import decode_text
from ddtrace.appsec._contrib.aiohttp._utils import parse_form
from ddtrace.appsec._http_utils import parse_cookie_header
from ddtrace.appsec._utils import Block_config
from ddtrace.appsec._utils import build_blocked_response
from ddtrace.contrib.internal import trace_utils
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type
from ddtrace.internal.utils.http import inspectable_charset
from ddtrace.internal.utils.http import is_punycode_charset
from ddtrace.internal.utils.http import parse_json_bytes
import ddtrace.vendor.xmltodict as xmltodict


logger = get_logger(__name__)

_PARSED_MEDIA_TYPES = frozenset((MediaType.JSON, MediaType.XML, MediaType.FORM_URLENCODED, MediaType.MULTIPART))


def _multidict_to_dict(multidict: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in multidict.keys():
        if key in result:
            continue
        values = multidict.getall(key)
        result[key] = values[0] if len(values) == 1 else values
    return result


def _headers_to_dict(headers: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in headers.items():
        key = key.lower()
        result[key] = f"{result[key]}, {value}" if key in result else value
    return result


_multipart_import_failed = False


def _multipart_parser() -> Optional[Callable[[Any, bytes], Awaitable[dict[str, Any]]]]:
    global _multipart_import_failed
    if _multipart_import_failed:
        return None
    try:
        from ddtrace.appsec._contrib.aiohttp._multipart import multipart_fields
    except Exception:
        _multipart_import_failed = True
        logger.warning("aiohttp::multipart body inspection unavailable", exc_info=True)
        return None
    return multipart_fields


def _parse_json_body(raw_body: bytes, charset: str, punycode: bool) -> Any:
    try:
        parsed = parse_json_bytes(raw_body, charset, punycode)
    except ValueError:
        return decode_text(raw_body, charset)
    return [parsed, decode_text(raw_body, charset)] if punycode else parsed


def _check_blocked() -> None:
    if block := get_blocked():
        raise BlockingException(block)


def _block_request() -> None:
    if not get_blocked():
        set_blocked(Block_config())
    _check_blocked()


def _on_request_start(ctx: core.ExecutionContext[Any], request: Any, max_body_size: int) -> None:
    if not asm_config._asm_enabled or get_active_asm_context() is None:
        return
    # AppSec reads the request before the application, and these reads must not become IAST sources.
    with iast_disabled_taint_sources():
        _start_request(ctx, request, max_body_size)


def _start_request(ctx: core.ExecutionContext[Any], request: Any, max_body_size: int) -> None:
    logger.debug("aiohttp::srb_on_request")
    set_block_request_callable(_block_request)
    span = span_from_context(ctx)
    if span is not None:
        trace_utils.set_http_meta(
            span,
            ctx.event.integration_config,
            method=request.method,
            request_headers=_headers_to_dict(request.headers),
            raw_uri=f"{request.scheme}://{request.host}{request.raw_path}",
            parsed_query=_multidict_to_dict(request.query),
            peer_ip=request.remote,
            route=ctx.event.request_route,
            headers_are_case_sensitive=True,
            request_cookies=parse_cookie_header("; ".join(request.headers.getall("Cookie", ()))),
            request_path_params=dict(request.match_info),
        )
    call_waf_callback()
    _check_blocked()
    if not request.body_exists:
        return
    media_type = classify_media_type(request.headers.get("Content-Type"))
    if media_type not in _PARSED_MEDIA_TYPES:
        return
    content_length = request.content_length
    if content_length is None or content_length > max_body_size:
        return
    if request.headers.get("Content-Encoding", "identity").lower() != "identity":
        return
    ctx.set_item("aiohttp_request_body", _analyze_body(request, media_type))


async def _analyze_body(request: Any, media_type: MediaType) -> Optional[bytes]:
    try:
        raw_body: bytes = await request.content.read()
    except Exception:
        logger.debug("aiohttp::failed to read request body", exc_info=True)
        return None
    body: Any = None
    try:
        charset = inspectable_charset(request.charset, len(raw_body))
        with iast_disabled_taint_sources():
            if media_type is MediaType.JSON:
                if raw_body:
                    body = _parse_json_body(raw_body, charset, is_punycode_charset(request.charset))
            elif media_type is MediaType.XML:
                body = xmltodict.parse(raw_body)
            elif media_type is MediaType.FORM_URLENCODED:
                body = parse_form(raw_body, charset)
            else:
                multipart_fields = _multipart_parser()
                if multipart_fields is not None:
                    body = await multipart_fields(request, raw_body)
    except Exception:
        logger.debug("aiohttp::failed to parse request body", exc_info=True)
        return raw_body
    if body:
        set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY, body)
        call_waf_callback()
        _check_blocked()
    return raw_body


def _set_response_addresses(status: int, headers: Mapping[str, str], body: Any) -> None:
    response_headers = _headers_to_dict(headers)
    if isinstance(body, (bytes, bytearray)):
        response_headers.setdefault("content-length", str(len(body)))
    set_waf_address(SPAN_DATA_NAMES.RESPONSE_STATUS, str(status))
    set_waf_address(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES, response_headers)


def _on_response(request: Any, response: Any) -> None:
    if not asm_config._asm_enabled or get_active_asm_context() is None:
        return
    _check_blocked()
    logger.debug("aiohttp::srb_on_response")
    body = getattr(response, "body", None)
    _set_response_addresses(response.status, response.headers, body)
    if isinstance(body, (bytes, bytearray)) and asm_config._api_security_feature_active:
        if asm_config._api_security_parse_response_body:
            set_body_response(bytes(body))
    call_waf_callback()
    _check_blocked()


def _on_block(ctx: core.ExecutionContext[Any], block: Block_config) -> None:
    block_headers, content = build_blocked_response(block)
    headers = {name.title(): value for name, value in block_headers}
    _set_response_addresses(block.status_code, headers, content)
    ctx.set_item("aiohttp_block_response", (block.status_code, headers, content))


def listen() -> None:
    core.on("aiohttp.request.start", _on_request_start)
    core.on("aiohttp.request.response", _on_response)
    core.on("aiohttp.request.block", _on_block)
    core.on("aiohttp.request.end", _on_context_ended)
