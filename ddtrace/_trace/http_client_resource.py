"""Resource names for HTTP client spans built from the request method and a quantized path.

Used when ``DD_TRACE_HTTP_CLIENT_RESOURCE_NAME_QUANTIZE`` is enabled. The rules follow the Node.js tracer's
implementation of the same setting, so a request gets the same resource name whichever Python HTTP client
sends it: a path segment is kept when it is made only of ASCII letters, ``-`` and ``_``, or when it is an API
version such as ``v2``; every other segment becomes ``*``. The Go and Ruby tracers apply the same segment rule
but can differ on percent-encoded segments, trailing slashes and some absolute-form targets.
"""

import re
from typing import Optional
from typing import Union


# Explicit ASCII classes: ``\\d`` and ``str.isalpha`` would also accept non-ASCII digits and letters.
# Both alternatives are anchored by fullmatch and neither nests a quantifier, so matching is linear.
_PRESERVED_SEGMENT = re.compile(r"v[0-9]+|[A-Za-z_-]*")

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
# Percent-decoded bytes allowed in a segment. Anything else, including an encoded "/", leaves the segment
# unpreserved, so decoding can never add a segment boundary.
_DECODED_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _percent_decode_segment(segment: str) -> Optional[str]:
    """Decode the percent escapes of one path segment.

    Returns None when an escape is malformed or decodes to a byte outside ``[A-Za-z0-9_-]``.
    """
    out = []
    i = 0
    n = len(segment)
    while i < n:
        c = segment[i]
        if c != "%":
            out.append(c)
            i += 1
            continue
        if i + 2 >= n:
            # "%" must be followed by two characters
            return None
        hi = segment[i + 1]
        lo = segment[i + 2]
        if hi not in _HEX_DIGITS or lo not in _HEX_DIGITS:
            return None
        decoded = chr(int(hi + lo, 16))
        if decoded not in _DECODED_SAFE:
            return None
        out.append(decoded)
        i += 3
    return "".join(out)


def _quantize_segment(segment: str) -> str:
    if _PRESERVED_SEGMENT.fullmatch(segment):
        return segment
    if "%" in segment:
        decoded = _percent_decode_segment(segment)
        if decoded is not None and _PRESERVED_SEGMENT.fullmatch(decoded):
            return decoded
    return "*"


def quantize_path(path: Optional[str]) -> str:
    """Replace the identifier-like segments of a path (query and fragment already removed) with ``*``.

    Empty segments are kept, so ``//`` and a trailing ``/`` survive. The result always starts with ``/``.
    The function is idempotent.
    """
    if not path or path == "/":
        return "/"
    quantized = "/".join([_quantize_segment(segment) for segment in path.split("/")])
    return quantized if path[0] == "/" else "/" + quantized


def _is_absolute_http_url(target: str) -> bool:
    # Case-insensitive on the scheme only. No non-ASCII character lower-cases to one of "https:/".
    return target[:7].lower() == "http://" or target[:8].lower() == "https://"


def client_resource_name(method: str, path: Optional[str], enabled: bool) -> str:
    """Build ``"<method> <quantized path>"`` for an HTTP client span.

    ``path`` is the request target without query or fragment. It can be origin-form (``/a/b``),
    absolute-form (``http://host/a/b``, only http and https), asterisk-form (``*``) or, for CONNECT,
    authority-form (``host:443``). The method is used as given; callers upper-case it.
    """
    if not enabled:
        return method
    if not path or path[0] != "/":
        if path == "*":
            return method + " *"
        if path and _is_absolute_http_url(path):
            slash = path.find("/", 7 if path[4] == ":" else 8)
            path = "/" if slash == -1 else path[slash:]
        elif method == "CONNECT":
            return method
    return method + " " + quantize_path(path)


def strip_query_and_fragment(target: str) -> str:
    """Cut a request target at the first ``?`` or ``#``, whichever comes first."""
    end = len(target)
    for delimiter in ("?", "#"):
        index = target.find(delimiter, 0, end)
        if index != -1:
            end = index
    return target[:end]


def quantized_client_resource(method: Union[str, bytes, None], target: Union[str, bytes, None]) -> str:
    """Resource name for an HTTP client span from the raw method and request target.

    ``target`` may carry a query string and a fragment, which are never part of the result.
    """
    if isinstance(method, bytes):
        method = method.decode("latin-1")
    if isinstance(target, bytes):
        target = target.decode("latin-1")
    method = (method or "GET").upper()
    return client_resource_name(method, strip_query_and_fragment(target) if target else "/", True)
