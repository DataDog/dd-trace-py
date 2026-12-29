"""Resource names for HTTP client spans with a quantized request path.

Used when DD_TRACE_HTTP_CLIENT_RESOURCE_NAME_QUANTIZE is enabled, so that calls to different
endpoints on one host get distinct resources, such as GET /users/*, without one resource per ID.
"""

import re
from typing import Optional
from urllib.parse import unquote


# A path segment is kept when it is an API version (v2) or made only of ASCII letters, "-" and "_".
# Any other segment (one holding a digit or another character) becomes the placeholder.
_PRESERVED_SEGMENT = re.compile(r"v[0-9]+|[A-Za-z_-]+")
# Any scheme with an authority, including adapter schemes such as http+unix://.
_ABSOLUTE_TARGET = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_PLACEHOLDER = "*"


def _quantize_segment(segment: str) -> str:
    if not segment or _PRESERVED_SEGMENT.fullmatch(segment):
        return segment
    if "%" in segment:
        # Decode each segment on its own so an encoded slash cannot split it.
        decoded = unquote(segment)
        if _PRESERVED_SEGMENT.fullmatch(decoded):
            return decoded
    return _PLACEHOLDER


def quantize_path(path: str) -> str:
    """Replace request-specific path segments with the placeholder.

    The path must not contain a query string or fragment. The result always starts with a slash.
    """
    if not path or path == "/":
        return "/"
    quantized = "/".join(_quantize_segment(segment) for segment in path.split("/"))
    return quantized if quantized.startswith("/") else "/" + quantized


def client_resource_name(method: str, target: str) -> Optional[str]:
    """Return "METHOD quantized-path" for an HTTP client request.

    target is the request target or the full request URL; its query string and fragment are ignored.
    Returns None when no path can be derived, so the caller keeps its existing resource.
    """
    if not isinstance(method, str) or not isinstance(target, str) or not method:
        return None
    method = method.upper()

    for separator in ("?", "#"):
        index = target.find(separator)
        if index != -1:
            target = target[:index]

    if not target.startswith("/"):
        if target == "*":
            # Server-wide request target, as in OPTIONS *.
            return f"{method} *"
        absolute = _ABSOLUTE_TARGET.match(target)
        if absolute:
            path_start = target.find("/", absolute.end())
            target = "/" if path_start == -1 else target[path_start:]
        elif method == "CONNECT":
            # Authority-form target (host:port), not a path.
            return None

    return f"{method} {quantize_path(target)}"
