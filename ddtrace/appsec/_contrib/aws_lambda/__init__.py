from collections.abc import Mapping
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.appsec._asm_request_context import _call_waf
from ddtrace.appsec._asm_request_context import _call_waf_first
from ddtrace.appsec._asm_request_context import set_body_response
from ddtrace.appsec._handlers import _on_set_http_meta
from ddtrace.appsec._http_utils import normalize_headers
from ddtrace.appsec._http_utils import normalize_lambda_request_headers
from ddtrace.appsec._http_utils import parse_cookie_header
from ddtrace.appsec._http_utils import parse_http_body
from ddtrace.internal import core
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.settings.asm import config as asm_config


MULTI_VALUE_HEADERS_ITEM = "appsec_lambda_multi_value_headers"


def _on_lambda_start_request(
    span: SpanData,
    request_headers: dict[str, str],
    request_ip: Optional[str],
    body: Optional[str],
    is_body_base64: bool,
    raw_uri: str,
    route: str,
    method: str,
    parsed_query: dict[str, Any],
    request_path_parameters: Optional[dict[str, Any]],
) -> None:
    if not (asm_config._asm_enabled and span.span_type in asm_config._asm_http_span_types):
        return

    # Set by datadog-lambda for the events that have multi-value headers
    multi_value_headers = core.find_item(MULTI_VALUE_HEADERS_ITEM)
    core.discard_item(MULTI_VALUE_HEADERS_ITEM)
    headers = normalize_lambda_request_headers(request_headers, multi_value_headers)
    # Like the single-value headers of Lambda events, keep the last value of repeated headers
    last_headers = {name: value[-1] if isinstance(value, list) else value for name, value in headers.items()}
    request_body = parse_http_body(last_headers, body, is_body_base64)
    cookies = headers.get("cookie")
    if isinstance(cookies, list):
        cookies = "; ".join(cookies)
    request_cookies = parse_cookie_header(cookies) if cookies is not None else None

    _on_set_http_meta(
        span,
        request_ip,
        raw_uri,
        route,
        method,
        headers,
        request_cookies,
        parsed_query,
        request_path_parameters,
        request_body,
        None,
        None,
        None,
    )

    _call_waf_first(("aws_lambda",))


def _on_lambda_start_response(
    span: SpanData,
    status_code: str,
    response_headers: Mapping[str, object],
) -> None:
    if not (asm_config._asm_enabled and span.span_type in asm_config._asm_http_span_types):
        return

    waf_headers = normalize_headers(response_headers)

    _on_set_http_meta(
        span,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        status_code,
        waf_headers,
        None,
    )

    _call_waf(("aws_lambda",))


def _on_lambda_parse_body(
    response_body: Optional[Union[str, dict[str, Any]]],
) -> None:
    if asm_config._api_security_feature_active and response_body:
        set_body_response(response_body)


def listen() -> None:
    core.on("aws_lambda.start_request", _on_lambda_start_request)
    core.on("aws_lambda.start_response", _on_lambda_start_response)
    core.on("aws_lambda.parse_body", _on_lambda_parse_body)
