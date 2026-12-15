import base64
from collections.abc import Mapping
from http.cookies import SimpleCookie
import json
from typing import Optional
from urllib.parse import parse_qs

from ddtrace.appsec._ddwaf.ddwaf_types import DDWafInputType
from ddtrace.internal.utils import http as http_utils
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type
import ddtrace.vendor.xmltodict as xmltodict


def normalize_headers(
    raw_headers: Mapping[str, object],
) -> dict[str, str]:
    """Normalize headers according to the WAF expectations.
    The WAF expects headers to be lowercased.
    """
    headers: dict[str, str] = {}
    for key, value in raw_headers.items():
        normalized_key = http_utils.normalize_header_name(key)
        if normalized_key is not None:
            headers[normalized_key] = str(value).strip()
    return headers


def parse_http_body(
    normalized_headers: dict[str, str],
    body: Optional[str],
    is_body_base64: bool,
) -> DDWafInputType:
    """Parse a request body based on the content-type header."""
    if body is None:
        return None
    if is_body_base64:
        try:
            body = base64.b64decode(body).decode()
        except (ValueError, TypeError):
            return None

    try:
        category = classify_media_type(normalized_headers.get("content-type"))
        if category is MediaType.JSON:
            return json.loads(body)  # type: ignore[no-any-return]
        elif category is MediaType.FORM_URLENCODED:
            return parse_qs(body)
        elif category is MediaType.XML:
            return xmltodict.parse(body)  # type: ignore[no-any-return]
        elif category is MediaType.MULTIPART:
            return http_utils.parse_form_multipart(body, normalized_headers)
        else:
            return None

    except Exception:
        return None


def parse_cookies_from_headers(normalized_headers: Mapping[str, Optional[str]]) -> Optional[dict[str, str]]:
    """Parse the cookie header of normalized request headers, or set-cookie of response headers.

    The headers are left untouched: cookies are stripped from the WAF header addresses when those
    are serialized for the WAF.
    """
    for name in ("cookie", "set-cookie"):
        if name in normalized_headers:
            cookie: SimpleCookie = SimpleCookie()
            if header := normalized_headers[name]:
                cookie.load(header)
            return {k: v.value for k, v in cookie.items()}
    return None
