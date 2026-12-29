import base64
from collections.abc import Mapping
from http.cookies import SimpleCookie
import json
import re
from typing import Any
from typing import Optional
from typing import Union
from urllib.parse import parse_qs

from ddtrace.internal.utils import http as http_utils
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type


_COOKIE_ESCAPE = re.compile(r"\\(?:([0-3][0-7][0-7])|(.))")


def get_content_type(headers: object) -> Optional[str]:
    """Return the Content-Type value of a header container, matching the name case-insensitively.

    Like http.client, this accepts any object with an items() method, such as a dict or an
    HTTPMessage. Header names and values may be str or bytes; a bytes value is decoded as
    latin-1. Returns None when headers has no items(), the header is missing, or its value is
    neither str nor bytes.
    """
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    for key, value in items():
        if (isinstance(key, str) and key.lower() == "content-type") or (
            isinstance(key, bytes) and key.lower() == b"content-type"
        ):
            if isinstance(value, str):
                return value
            if isinstance(value, bytes):
                return value.decode("latin-1")
            return None
    return None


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


def _unquote_cookie(value: str) -> str:
    if len(value) < 2 or value[0] != '"' or value[-1] != '"':
        return value
    return _COOKIE_ESCAPE.sub(lambda m: chr(int(m[1], 8)) if m[1] else m[2], value[1:-1])


def _closing_quote(raw: str, index: int) -> Optional[int]:
    while index < len(raw):
        if raw[index] == "\\":
            index += 2
        elif raw[index] == '"':
            return index
        else:
            index += 1
    return None


def _split_cookies(raw: str) -> list[str]:
    chunks: list[str] = []
    start = 0
    while start <= len(raw):
        end = raw.find(";", start)
        end = len(raw) if end < 0 else end
        equal = raw.find("=", start, end)
        if equal >= 0:
            value = equal + 1
            while value < end and raw[value] in " \t":
                value += 1
            if raw.startswith('"', value) and (closing := _closing_quote(raw, value + 1)) is not None:
                end = raw.find(";", closing)
                end = len(raw) if end < 0 else end
        chunks.append(raw[start:end])
        start = end + 1
    return chunks


def parse_cookie_header(header: str) -> dict[str, Union[str, list[str]]]:
    """Parse a Cookie request header leniently, so a malformed cookie never hides the others.

    A cookie without "=" gets an empty name, and the values of a repeated name are kept in a list.
    """
    cookies: dict[str, list[str]] = {}
    for chunk in _split_cookies(header):
        key, separator, value = chunk.partition("=")
        if not separator:
            key, value = "", key
        key, value = key.strip(), value.strip()
        if key or value:
            cookies.setdefault(key, []).append(_unquote_cookie(value))
    return {key: values[0] if len(values) == 1 else values for key, values in cookies.items()}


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
