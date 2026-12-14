"""Normalization of HTTP header addresses before they are sent to the WAF.

Kept free of heavy imports: it is loaded with the AppSec processor at startup.
"""

from collections.abc import Iterable
from typing import Optional
from typing import Protocol
from typing import Union


HeaderName = Union[str, bytes]
# http.client also accepts int header values.
HeaderValue = Union[str, bytes, int]
# Header dicts built by the downstream patches already group repeated headers into lists.
RawHeaderValue = Union[HeaderValue, list[str]]
NormalizedHeaders = dict[str, Union[HeaderValue, list[HeaderValue]]]

_COOKIE_HEADERS = frozenset(("cookie", "set-cookie"))


class SupportsHeaderItems(Protocol):
    """Framework and client header containers (dict, Django, werkzeug, starlette, tornado, httpx)."""

    def items(self) -> Iterable[tuple[HeaderName, RawHeaderValue]]: ...


# Header pairs: WSGI response headers are str pairs, ASGI blocking responses are bytes pairs.
RawHeaders = Union[SupportsHeaderItems, list[tuple[str, str]], list[tuple[bytes, bytes]]]


def normalize_waf_headers(data: Optional[RawHeaders], *, strip_cookies: bool = True) -> NormalizedHeaders:
    """Normalize a header address for the WAF.

    Header names are lowercased (bytes names are decoded as latin-1) and headers whose names
    differ only by case are merged into a single list. ``cookie`` and ``set-cookie`` are
    dropped when ``strip_cookies`` is set. ``None`` yields an empty mapping.
    """
    if data is None:
        return {}
    headers = data if isinstance(data, list) else data.items()

    normalized: NormalizedHeaders = {}
    for name, value in headers:
        header = name.decode("latin-1").lower() if isinstance(name, bytes) else name.lower()
        if strip_cookies and header in _COOKIE_HEADERS:
            continue
        if header not in normalized:
            # Copy caller-owned lists so later merges cannot mutate them in place.
            normalized[header] = list(value) if isinstance(value, list) else value
            continue
        existing = normalized[header]
        if not isinstance(existing, list):
            existing = [existing]
            normalized[header] = existing
        if isinstance(value, list):
            existing.extend(value)
        else:
            existing.append(value)
    return normalized
