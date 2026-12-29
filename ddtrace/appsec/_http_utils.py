import base64
from collections.abc import Mapping
from http.cookies import SimpleCookie
import json
from typing import Any
from typing import Optional
from urllib.parse import parse_qs

from ddtrace.internal.utils import http as http_utils
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type


def get_header(headers: object, name: str) -> Optional[str]:
    """Return a header value of a header container, matching the name case-insensitively.

    Like http.client, this accepts any object with an items() method, such as a dict or an
    HTTPMessage. Header names and values may be str or bytes; a bytes value is decoded as
    latin-1. Returns None when headers has no items(), the header is missing, or its value is
    neither str nor bytes.
    """
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    name = name.lower()
    bytes_name = name.encode("latin-1")
    for key, value in items():
        if (isinstance(key, str) and key.lower() == name) or (isinstance(key, bytes) and key.lower() == bytes_name):
            if isinstance(value, str):
                return value
            if isinstance(value, bytes):
                return value.decode("latin-1")
            return None
    return None


def get_content_type(headers: object) -> Optional[str]:
    """Return the Content-Type value of a header container, as get_header does."""
    return get_header(headers, "content-type")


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
) -> Any:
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
            return json.loads(body)
        elif category is MediaType.FORM_URLENCODED:
            return parse_qs(body)
        elif category is MediaType.XML:
            # Loaded lazily so importing this module with AppSec patches does not pull in xmltodict/pyexpat.
            import ddtrace.vendor.xmltodict as xmltodict

            return xmltodict.parse(body)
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
