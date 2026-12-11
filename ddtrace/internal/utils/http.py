import codecs
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from contextlib import suppress
from dataclasses import dataclass
from email.encoders import encode_noop
import encodings
import encodings.aliases
from enum import Enum
from json import loads
import logging
import re
from re import Pattern
from typing import Any
from typing import Callable
from typing import ContextManager
from typing import Optional
from typing import Union
from urllib import parse

from ddtrace.constants import _ORIGIN_KEY
from ddtrace.constants import _USER_ID_KEY
from ddtrace.internal._unpatched import unpatched_open as open  # noqa: A004
from ddtrace.internal.constants import BLOCKED_RESPONSE_HTML
from ddtrace.internal.constants import BLOCKED_RESPONSE_JSON
from ddtrace.internal.constants import DD_TRACE_TRACESTATE_ITEM_MAX_CHARS
from ddtrace.internal.constants import DD_TRACE_TRACESTATE_MAX_BYTES
from ddtrace.internal.constants import DD_TRACE_TRACESTATE_MAX_ITEMS
from ddtrace.internal.constants import DEFAULT_TIMEOUT
from ddtrace.internal.constants import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.constants import W3C_DD_LIST_MEMBER_MAX_CHARS
from ddtrace.internal.constants import W3C_TRACESTATE_KEY
from ddtrace.internal.constants import W3C_TRACESTATE_ORIGIN_KEY
from ddtrace.internal.constants import W3C_TRACESTATE_PARENT_ID_KEY
from ddtrace.internal.constants import W3C_TRACESTATE_SAMPLING_PRIORITY_KEY
from ddtrace.internal.http import HTTPConnection
from ddtrace.internal.settings import env
from ddtrace.internal.utils.cache import cached


_W3C_TRACESTATE_INVALID_CHARS_REGEX_VALUE = re.compile(r",|;|~|[^\x20-\x7E]+")
_W3C_TRACESTATE_INVALID_CHARS_REGEX_KEY = re.compile(r",| |=|[^\x20-\x7E]+")


class MediaType(Enum):
    """Body-parsing category for an HTTP ``Content-Type``."""

    JSON = "json"
    XML = "xml"
    FORM_URLENCODED = "form_urlencoded"
    MULTIPART = "multipart"
    PLAIN = "plain"
    UNKNOWN = "unknown"


def is_utf8_charset(charset: str) -> bool:
    """Whether a charset name designates UTF-8."""
    return charset.lower().replace("-", "").replace("_", "") == "utf8"


_SLOW_CHARSETS = frozenset(("punycode", "idna"))
_SLOW_CHARSET_MAX_SIZE = 4096


@cached()
def _known_charsets() -> frozenset[str]:
    import pkgutil

    modules = frozenset(module.name for module in pkgutil.iter_modules(encodings.__path__))
    return frozenset(encodings.aliases.aliases) | frozenset(encodings.aliases.aliases.values()) | modules


_CHARSET_SEPARATORS = re.compile(r"[^A-Za-z0-9.]+")


def _normalized_charset(charset: str) -> str:
    return _CHARSET_SEPARATORS.sub("_", charset).strip("_").lower()


def inspectable_charset(charset: Any, size: int = 0) -> str:
    """Return the text codec to decode a body of size bytes with, or utf-8 when it is unusable or too slow."""
    if not isinstance(charset, str) or not charset:
        return "utf-8"
    # Only look up known names: codecs.lookup caches every name it is given forever.
    normalized = _normalized_charset(charset)
    known = _known_charsets()
    name = normalized if normalized in known else normalized.replace(".", "_")
    if name not in known:
        return "utf-8"
    try:
        info = codecs.lookup(name)
    except Exception:
        return "utf-8"
    if not getattr(info, "_is_text_encoding", True):
        return "utf-8"
    if info.name in _SLOW_CHARSETS and size > _SLOW_CHARSET_MAX_SIZE:
        return "utf-8"
    return info.name


def is_slow_charset(charset: str) -> bool:
    """Whether a codec name returned by inspectable_charset has a slow decoder."""
    return charset in _SLOW_CHARSETS


def is_punycode_charset(charset: Any) -> bool:
    """Whether a declared charset value designates punycode."""
    return isinstance(charset, str) and _normalized_charset(charset) == "punycode"


def parse_json_bytes(data: Union[bytes, bytearray], charset: str, punycode: bool = False) -> Any:
    """Parse a JSON body with its charset, then from its bytes, or raise ValueError.

    With punycode, also try the literal part that punycode keeps before its last hyphen.
    """
    utf8 = is_utf8_charset(charset)
    attempts: list[Callable[[], Any]] = [lambda: loads(data if utf8 else data.decode(charset))]
    if not utf8:
        attempts.append(lambda: loads(data))
    if punycode and b"-" in data:
        attempts.append(lambda: loads(bytes(data).rpartition(b"-")[0]))
    for attempt in attempts:
        with suppress(Exception):
            return attempt()
    raise ValueError("not a JSON body")


def classify_media_type(content_type: Optional[str]) -> MediaType:
    """Classify a ``Content-Type`` value into a :class:`MediaType` body-parsing category.

    HTTP media types are case-insensitive and may carry parameters such as ``charset``
    or ``boundary`` (RFC 9110), e.g. ``Application/JSON; charset=utf-8``; the value is
    normalized to its bare, lowercased media type before matching. Any subtype carrying
    a ``+json`` structured suffix (e.g. ``application/vnd.api+json``) maps to JSON, and
    any ``+xml`` suffix maps to XML. An empty or unrecognized value maps to UNKNOWN.
    """
    if not content_type:
        return MediaType.UNKNOWN
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in ("application/json", "text/json") or media_type.endswith("+json"):
        return MediaType.JSON
    if media_type in ("application/xml", "text/xml") or media_type.endswith("+xml"):
        return MediaType.XML
    if media_type in ("application/x-url-encoded", "application/x-www-form-urlencoded"):
        return MediaType.FORM_URLENCODED
    if media_type == "multipart/form-data":
        return MediaType.MULTIPART
    if media_type == "text/plain":
        return MediaType.PLAIN
    return MediaType.UNKNOWN


Connector = Callable[[], ContextManager[HTTPConnection]]


log = logging.getLogger(__name__)


@cached()
def normalize_header_name(header_name: Optional[str]) -> Optional[str]:
    """
    Normalizes an header name to lower case, stripping all its leading and trailing white spaces.
    :param header_name: the header name to normalize
    :type header_name: str
    :return: the normalized header name
    :rtype: str
    """
    return header_name.strip().lower() if header_name is not None else None


def strip_query_string(url: str) -> str:
    """
    Strips the query string from a URL for use as tag in spans.
    :param url: The URL to be stripped
    :return: The given URL without query strings
    """
    hqs, fs, f = url.partition("#")
    h, _, _ = hqs.partition("?")
    if not f:
        return h
    return h + fs + f


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def url_origin(url: str) -> Optional[str]:
    """Reduce url to scheme://host[:port], dropping userinfo, path, query and fragment, which can hold credentials.

    Scheme and host are lowercased and a default port dropped. Returns None without scheme or host.
    """
    try:
        parts = parse.urlsplit(url)
        host = parts.hostname
        port = parts.port
    except (TypeError, ValueError):
        return None
    if not parts.scheme or not host:
        return None
    scheme = parts.scheme.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None or _DEFAULT_PORTS.get(scheme) == port else f"{host}:{port}"
    return f"{scheme}://{netloc}"


def _redact_query_string_match(match: re.Match[bytes]) -> bytes:
    return (match.group(1) or b"") + b"<redacted>"


def redact_query_string(
    query_string: str, query_string_obfuscation_pattern: re.Pattern, *, preserve_delimiter: bool = False
) -> Union[bytes, str]:
    bytes_query = query_string if isinstance(query_string, bytes) else query_string.encode("utf-8")
    return query_string_obfuscation_pattern.sub(
        _redact_query_string_match if preserve_delimiter else b"<redacted>", bytes_query
    )


def redact_url(
    url: str,
    query_string_obfuscation_pattern: re.Pattern,
    query_string: Optional[str] = None,
    *,
    preserve_delimiter: bool = False,
) -> Union[str, bytes]:
    parts = parse.urlparse(url)
    redacted_query = None

    if query_string:
        redacted_query = redact_query_string(
            query_string, query_string_obfuscation_pattern, preserve_delimiter=preserve_delimiter
        )
    elif parts.query:
        redacted_query = redact_query_string(
            parts.query, query_string_obfuscation_pattern, preserve_delimiter=preserve_delimiter
        )

    if redacted_query is not None and len(parts) >= 5:
        redacted_parts: tuple[Union[str, bytes], ...] = parts[:4] + (redacted_query,) + parts[5:]
        bytes_redacted_parts = tuple(x if isinstance(x, bytes) else x.encode("utf-8") for x in redacted_parts)
        return urlunsplit(bytes_redacted_parts, url)

    # If no obfuscation is performed, return original url
    return url


def urlunsplit(components: tuple[bytes, ...], original_url: str) -> bytes:
    """
    Adaptation from urlunsplit and urlunparse, using bytes components
    """
    scheme, netloc, url, params, query, fragment = components
    if params:
        url = b"%s;%s" % (url, params)
    if netloc or (scheme and url[:2] != b"//"):
        if url and url[:1] != b"/":
            url = b"/" + url
        url = b"//%s%s" % ((netloc or b""), url)
    if scheme:
        url = b"%s:%s" % (scheme, url)
    if query or (original_url and original_url[-1] in ("?", b"?")):
        url = b"%s?%s" % (url, query)
    if fragment or (original_url and original_url[-1] in ("#", b"#")):
        url = b"%s#%s" % (url, fragment)
    return url


def connector(url: str, **kwargs: Any) -> Connector:
    """Create a connector context manager for the given URL.

    This function returns a context manager that wraps a connection object to
    perform HTTP requests against the given URL. Extra keyword arguments can be
    passed to the underlying connection object, if needed.

    Example::
        >>> connect = connector("http://localhost:8080")
        >>> with connect() as conn:
        ...     conn.request("GET", "/")
        ...     ...
    """

    @contextmanager
    def _connector_context() -> Generator[HTTPConnection, None, None]:
        connection = get_connection(url, **kwargs)
        yield connection
        connection.close()

    return _connector_context


_W3C_DD_LIST_MEMBER_RESERVED_LEN = len("dd=") + len(f"{W3C_TRACESTATE_PARENT_ID_KEY}:{0:016x};")


def _w3c_build_dd_list_member(sampling_priority: Any, dd_origin: Any, meta: dict[str, Any]) -> str:
    tags: list[str] = []
    current_tags_len = _W3C_DD_LIST_MEMBER_RESERVED_LEN
    if sampling_priority is not None:
        tag = f"{W3C_TRACESTATE_SAMPLING_PRIORITY_KEY}:{sampling_priority}"
        tags.append(tag)
        current_tags_len += len(tag)
    if dd_origin:
        tag = f"{W3C_TRACESTATE_ORIGIN_KEY}:{_w3c_encode_tag_value(dd_origin)}"
        current_tags_len += len(tag) + (1 if tags else 0)
        tags.append(tag)

    if meta:
        sampling_decision = meta.get(SAMPLING_DECISION_TRACE_TAG_KEY)
        if sampling_decision:
            tag = f"t.dm:{_w3c_encode_tag_value(sampling_decision)}"
            current_tags_len += len(tag) + (1 if tags else 0)
            tags.append(tag)
        # since this can change, we need to grab the value off the current span
        usr_id = meta.get(_USER_ID_KEY)
        if usr_id:
            tag = f"t.usr.id:{_w3c_encode_tag_value(usr_id)}"
            current_tags_len += len(tag) + (1 if tags else 0)
            tags.append(tag)

        # Snapshot items to avoid "dictionary changed size during iteration" when
        # context._meta is mutated by another thread (e.g. tracer.sample()). See #16523.
        for k, v in list(meta.items()):
            if (
                isinstance(k, str)
                and k.startswith("_dd.p.")
                and k != SAMPLING_DECISION_TRACE_TAG_KEY
                and k != _USER_ID_KEY
            ):
                # for key replace ",", "=", and characters outside the ASCII range 0x20 to 0x7E
                # for value replace ",", ";", "~" and characters outside the ASCII range 0x20 to 0x7E
                k = k.replace("_dd.p.", "t.")
                next_tag = f"{_w3c_encode_tag_key(k)}:{_w3c_encode_tag_value(v)}"
                # account for ; before next tag entry
                next_tag_len = len(next_tag) + (1 if tags else 0)
                if current_tags_len + next_tag_len <= W3C_DD_LIST_MEMBER_MAX_CHARS:
                    tags.append(next_tag)
                    current_tags_len += next_tag_len
                else:
                    log.debug("tracestate would exceed 256 char limit with tag: %s. Tag will not be added.", next_tag)

    return ";".join(tags)


def w3c_get_dd_list_member(context: Any) -> str:
    # Context -> str
    return _w3c_build_dd_list_member(context.sampling_priority, context.dd_origin, context._meta)


def w3c_get_tracestate_list_member(tracestate: str, key: str) -> Optional[str]:
    """Return the last value for key in a tracestate string."""
    prefix = key + "="
    value = None
    for raw_member in tracestate.split(","):
        member = raw_member.strip()
        if member.startswith(prefix):
            value = member[len(prefix) :]
    return value


def _w3c_tracestate_member_exceeds_item_char_cap(member: str) -> bool:
    return len(member) > DD_TRACE_TRACESTATE_ITEM_MAX_CHARS


def _w3c_tracestate_drop_items_until_count_prefer_oversized(items: list[str], max_count: int) -> None:
    """Shrink items in place, preferring to remove oversized members first."""
    if len(items) <= max_count:
        return
    excess = len(items) - max_count
    removed = 0
    kept: list[str] = []
    for member in items:
        if removed < excess and _w3c_tracestate_member_exceeds_item_char_cap(member):
            removed += 1
            continue
        kept.append(member)
    items[:] = kept
    if len(items) > max_count:
        del items[max_count:]


def _w3c_tracestate_pack_members_to_byte_limit(members: list[str], protected_count: int) -> list[str]:
    """Pack whole list-members into the W3C byte budget.

    The first protected member is always retained. Additional protected members are
    retained when they fit; if one does not fit, all members to its right are dropped.
    """
    packed: list[str] = []
    total_bytes = 0
    for index, member in enumerate(members):
        segment_bytes = len(member.encode("utf-8")) + (1 if packed else 0)
        if protected_count and index == 0:
            packed.append(member)
            total_bytes += segment_bytes
            continue
        if total_bytes + segment_bytes <= DD_TRACE_TRACESTATE_MAX_BYTES:
            packed.append(member)
            total_bytes += segment_bytes
            continue
        if index < protected_count:
            break
        if _w3c_tracestate_member_exceeds_item_char_cap(member):
            log.debug("tracestate skipping list-member over item char limit while fitting byte budget")
            continue
        log.debug(
            "tracestate byte length exceeds maximum (%d), truncating whole entries",
            DD_TRACE_TRACESTATE_MAX_BYTES,
        )
        break
    return packed


def w3c_tracestate_members_after_limits(members: list[str]) -> list[str]:
    """Apply W3C limits while protecting the last dd= and ot= members."""
    members = [member.strip() for member in members if member.strip()]
    protected: list[str] = []
    protected_prefixes = ("dd=", "ot=")
    for prefix in protected_prefixes:
        for member in reversed(members):
            if member.startswith(prefix):
                protected.append(member)
                break

    others = [member for member in members if not member.startswith(protected_prefixes)]
    max_others = DD_TRACE_TRACESTATE_MAX_ITEMS - len(protected)
    if len(others) > max_others:
        log.debug(
            "tracestate list-member count exceeds maximum (%d), truncating",
            DD_TRACE_TRACESTATE_MAX_ITEMS,
        )
        _w3c_tracestate_drop_items_until_count_prefer_oversized(others, max_others)

    prioritized = protected + others
    return _w3c_tracestate_pack_members_to_byte_limit(prioritized, len(protected))


def w3c_build_tracestate_members(tracestate: str, dd_list_member: str = "") -> list[str]:
    """Merge a rebuilt dd= member into canonical tracestate and enforce limits."""
    members = tracestate.split(",") if tracestate else []
    if dd_list_member:
        members.append("dd=" + dd_list_member)
    return w3c_tracestate_members_after_limits(members)


def w3c_update_tracestate_list_member(tracestate: str, key: str, value: Optional[str]) -> str:
    """Replace or remove a tracestate list-member and return canonical tracestate."""
    prefix = key + "="
    members = [member.strip() for member in tracestate.split(",") if member.strip()]
    members = [member for member in members if not member.startswith(prefix)]
    if value:
        members.append(prefix + value)
    return ",".join(w3c_tracestate_members_after_limits(members))


@cached()
def _w3c_encode_tag_cached(pattern: Pattern, replacement: str, tag_val: str) -> str:
    tag_val = pattern.sub(replacement, tag_val)
    # replace = with ~ if it wasn't already replaced by the regex
    return tag_val.replace("=", "~")


def _w3c_encode_tag_value(tag_val: str) -> str:
    # Printable ASCII strings without regex-invalid delimiters bypass regex and the
    # bounded LRU cache so per-trace values such as _dd.p.tid do not evict cached entries.
    if (
        type(tag_val) is str
        and tag_val.isascii()
        and tag_val.isprintable()
        and "," not in tag_val
        and ";" not in tag_val
        and "~" not in tag_val
    ):
        return tag_val.replace("=", "~") if "=" in tag_val else tag_val
    return _w3c_encode_tag_cached(_W3C_TRACESTATE_INVALID_CHARS_REGEX_VALUE, "_", tag_val)


def _w3c_encode_tag_key(tag_val: str) -> str:
    if (
        type(tag_val) is str
        and tag_val.isascii()
        and tag_val.isprintable()
        and "," not in tag_val
        and " " not in tag_val
        and "=" not in tag_val
    ):
        return tag_val
    return _w3c_encode_tag_cached(_W3C_TRACESTATE_INVALID_CHARS_REGEX_KEY, "_", tag_val)


def w3c_encode_tag(args: tuple[Pattern, str, str]) -> str:
    pattern, replacement, tag_val = args
    if type(tag_val) is str and tag_val.isascii() and tag_val.isprintable():
        if pattern is _W3C_TRACESTATE_INVALID_CHARS_REGEX_VALUE:
            if "," not in tag_val and ";" not in tag_val and "~" not in tag_val:
                return tag_val.replace("=", "~") if "=" in tag_val else tag_val
        elif pattern is _W3C_TRACESTATE_INVALID_CHARS_REGEX_KEY:
            if "," not in tag_val and " " not in tag_val and "=" not in tag_val:
                return tag_val
    return _w3c_encode_tag_cached(pattern, replacement, tag_val)


def w3c_tracestate_add_p(tracestate: str, span_id: int) -> str:
    # Adds last datadog parent_id to tracestate. This tag is used to reconnect a trace with non-datadog spans
    if tracestate[:3] == "dd=":
        return f"dd={W3C_TRACESTATE_PARENT_ID_KEY}:{span_id:016x};{tracestate[3:]}"
    p_member = f"{W3C_TRACESTATE_PARENT_ID_KEY}:{span_id:016x}"
    if "dd=" in tracestate:
        return tracestate.replace("dd=", f"dd={p_member};")
    if tracestate:
        return f"dd={p_member},{tracestate}"
    return f"dd={p_member}"


def _w3c_build_tracestate(
    sampling_priority: Any,
    meta: dict[str, Any],
    parent_id: Optional[int],
) -> str:
    dd_list_member = _w3c_build_dd_list_member(sampling_priority, meta.get(_ORIGIN_KEY), meta)
    raw_tracestate = meta.get(W3C_TRACESTATE_KEY)

    if not raw_tracestate:
        if parent_id is not None:
            if dd_list_member:
                return f"dd={W3C_TRACESTATE_PARENT_ID_KEY}:{parent_id:016x};{dd_list_member}"
            return f"dd={W3C_TRACESTATE_PARENT_ID_KEY}:{parent_id:016x}"
        return f"dd={dd_list_member}" if dd_list_member else ""

    if dd_list_member and raw_tracestate.startswith("dd=") and "," not in raw_tracestate:
        if parent_id is not None:
            return f"dd={W3C_TRACESTATE_PARENT_ID_KEY}:{parent_id:016x};{dd_list_member}"
        return f"dd={dd_list_member}"

    if raw_tracestate.startswith("ot=") and "," not in raw_tracestate and raw_tracestate.isascii():
        if not dd_list_member:
            return w3c_tracestate_add_p(raw_tracestate, parent_id) if parent_id is not None else raw_tracestate
        fits = len(dd_list_member) + 3 + len(raw_tracestate) < DD_TRACE_TRACESTATE_MAX_BYTES
        if parent_id is not None:
            if fits:
                return f"dd={W3C_TRACESTATE_PARENT_ID_KEY}:{parent_id:016x};{dd_list_member},{raw_tracestate}"
            return f"dd={W3C_TRACESTATE_PARENT_ID_KEY}:{parent_id:016x};{dd_list_member}"
        return f"dd={dd_list_member},{raw_tracestate}" if fits else f"dd={dd_list_member}"

    ts = ",".join(w3c_build_tracestate_members(raw_tracestate, dd_list_member))
    return w3c_tracestate_add_p(ts, parent_id) if parent_id is not None else ts


class Response:
    """
    Custom API Response object to represent a response from calling the API.

    We do this to ensure we know expected properties will exist, and so we
    can call `resp.read()` and load the body once into an instance before we
    close the HTTPConnection used for the request.
    """

    __slots__ = ["status", "body", "reason", "msg"]

    def __init__(self, status=None, body=None, reason=None, msg=None):
        self.status = status
        self.body = body
        self.reason = reason
        self.msg = msg

    @classmethod
    def from_http_response(cls, resp: Any) -> "Response":
        """
        Build a ``Response`` from the provided ``HTTPResponse`` object.

        This function will call `.read()` to consume the body of the ``HTTPResponse`` object.

        :param resp: ``HTTPResponse`` object to build the ``Response`` from
        :type resp: ``HTTPResponse``
        :rtype: ``Response``
        :returns: A new ``Response``
        """
        return cls(
            status=resp.status,
            body=resp.read(),
            reason=getattr(resp, "reason", None),
            msg=getattr(resp, "msg", None),
        )

    def get_json(self) -> Any:
        """Helper to parse the body of this request as JSON"""
        try:
            body = self.body
            if not body:
                log.debug("Empty reply from Datadog Agent, %r", self)
                return

            if not isinstance(body, str) and hasattr(body, "decode"):
                body = body.decode("utf-8")

            if hasattr(body, "startswith") and body.startswith("OK"):
                # This typically happens when using a priority-sampling enabled
                # library with an outdated agent. It still works, but priority sampling
                # will probably send too many traces, so the next step is to upgrade agent.
                log.debug("Cannot parse Datadog Agent response. This occurs because Datadog agent is out of date")
                return

            return loads(body)
        except (ValueError, TypeError):
            log.debug("Unable to parse Datadog Agent JSON response: %r", body, exc_info=True)

    def __repr__(self):
        return (
            f"{self.__class__.__name__}(status={self.status!r}, body={self.body!r},"
            f" reason={self.reason!r}, msg={self.msg!r})"
        )


def get_connection(url: str, timeout: float = DEFAULT_TIMEOUT) -> HTTPConnection:
    """Return an HTTP connection for the given URL.

    Only scheme, host, and port are used — the path is stripped so callers can
    pass a full endpoint URL here and still supply the request path themselves
    via ``conn.request()``.
    """
    parsed = verify_url(url)

    if parsed.scheme == "unix":
        return HTTPConnection("unix://" + parsed.path, timeout=timeout)

    # Strip path/query/fragment; _replace uses netloc so IPv6 brackets are kept.
    base_url = parsed._replace(path="", params="", query="", fragment="").geturl()
    return HTTPConnection(base_url, timeout=timeout)


def verify_url(url: str) -> parse.ParseResult:
    """Validates that the given URL can be used as an intake
    Returns a parse.ParseResult.
    Raises a ``ValueError`` if the URL cannot be used as an intake
    """
    parsed = parse.urlparse(url)
    schemes = ("http", "https", "unix")
    if parsed.scheme not in schemes:
        raise ValueError(
            "Unsupported protocol '%s' in intake URL '%s'. Must be one of: %s"
            % (parsed.scheme, url, ", ".join(schemes))
        )
    elif parsed.scheme in ["http", "https"] and not parsed.hostname:
        raise ValueError("Invalid hostname in intake URL '%s'" % url)
    elif parsed.scheme == "unix" and not parsed.path:
        raise ValueError("Invalid file path in intake URL '%s'" % url)

    return parsed


_HTML_BLOCKED_TEMPLATE_CACHE: Optional[str] = None
_JSON_BLOCKED_TEMPLATE_CACHE: Optional[str] = None
_RESPONSE_ID_TEMPLATE = "[security_response_id]"


def _format_template(template: str, security_response_id: str) -> str:
    return template.replace(_RESPONSE_ID_TEMPLATE, security_response_id)


def _get_blocked_template(accept_header_value: str, security_response_id: str) -> str:
    global _HTML_BLOCKED_TEMPLATE_CACHE
    global _JSON_BLOCKED_TEMPLATE_CACHE

    need_html_template = False

    if accept_header_value and "text/html" in accept_header_value.lower():
        need_html_template = True

    if need_html_template and _HTML_BLOCKED_TEMPLATE_CACHE:
        return _format_template(_HTML_BLOCKED_TEMPLATE_CACHE, security_response_id)

    if not need_html_template and _JSON_BLOCKED_TEMPLATE_CACHE:
        return _format_template(_JSON_BLOCKED_TEMPLATE_CACHE, security_response_id)

    if need_html_template:
        template_path = env.get("DD_APPSEC_HTTP_BLOCKED_TEMPLATE_HTML")
    else:
        template_path = env.get("DD_APPSEC_HTTP_BLOCKED_TEMPLATE_JSON")

    if template_path:
        try:
            with open(template_path, "r") as template_file:
                content = template_file.read()

            if need_html_template:
                _HTML_BLOCKED_TEMPLATE_CACHE = content
            else:
                _JSON_BLOCKED_TEMPLATE_CACHE = content
            return _format_template(content, security_response_id)
        except OSError as e:  # noqa: B014
            log.warning("Could not load custom template at %s: %s", template_path, str(e))

    # No user-defined template at this point
    if need_html_template:
        _HTML_BLOCKED_TEMPLATE_CACHE = BLOCKED_RESPONSE_HTML
        return _format_template(_HTML_BLOCKED_TEMPLATE_CACHE, security_response_id)

    _JSON_BLOCKED_TEMPLATE_CACHE = BLOCKED_RESPONSE_JSON
    return _format_template(_JSON_BLOCKED_TEMPLATE_CACHE, security_response_id)


def parse_form_params(body: str) -> dict[str, Union[str, list[str]]]:
    """Return a dict of form data after HTTP form parsing"""
    body_params = body.replace("+", " ")
    req_body: dict[str, Union[str, list[str]]] = dict()
    for item in body_params.split("&"):
        key, equal, val = item.partition("=")
        if equal:
            key = parse.unquote(key)
            val = parse.unquote(val)
            prev_value = req_body.get(key, None)
            if prev_value is None:
                req_body[key] = val
            elif isinstance(prev_value, list):
                prev_value.append(val)
            else:
                req_body[key] = [prev_value, val]
    return req_body


def parse_form_multipart(body: str, headers: Optional[Mapping[str, str]] = None) -> Union[str, dict[str, Any]]:
    """Return a dict of form data after HTTP form parsing"""
    import email
    import json
    from urllib.parse import parse_qs

    def parse_message(msg) -> Union[str, dict[str, Any]]:
        res: Union[str, dict[str, Any]] = ""

        if msg.is_multipart():
            res = {}
            for part in msg.get_payload():
                key = part.get_param("name", failobj=part.get_filename(), header="content-disposition")
                value = parse_message(part)
                res.setdefault(key, []).append(value)
            res = {k: v[0] if len(v) == 1 else v for k, v in res.items()}
        else:
            content_type = msg.get("Content-Type")
            # A part with no Content-Type header defaults to text/plain (RFC 2046); a present
            # but unrecognized value (UNKNOWN) is left unparsed, as before.
            category = MediaType.PLAIN if content_type is None else classify_media_type(content_type)
            if category is MediaType.JSON:
                res = json.loads(msg.get_payload())
            elif category is MediaType.XML:
                import ddtrace.vendor.xmltodict as xmltodict

                res = xmltodict.parse(msg.get_payload())
            elif category is MediaType.FORM_URLENCODED:
                res = parse_qs(msg.get_payload())
            elif category is MediaType.PLAIN:
                res = msg.get_payload()
            else:
                res = ""

        return res

    if headers is not None:
        content_type = headers.get("Content-Type") or headers.get("content-type")
        msg = email.message_from_string("MIME-Version: 1.0\nContent-Type: %s\n%s" % (content_type, body))
        return parse_message(msg)

    return {}


@dataclass
class FormData:
    name: str
    filename: str
    data: Union[str, bytes]
    content_type: str


def multipart(parts: list[FormData]) -> tuple[bytes, dict]:
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.policy import HTTP

    msg = MIMEMultipart("form-data")
    del msg["MIME-Version"]

    for part in parts:
        app = MIMEApplication(part.data, part.content_type, encode_noop)
        app.add_header("Content-Disposition", "form-data", name=part.name, filename=part.filename)
        del app["MIME-Version"]
        msg.attach(app)

    # Split headers and body
    headers, _, body = msg.as_bytes(policy=HTTP).partition(b"\r\n\r\n")

    return body, dict(_.split(": ") for _ in headers.decode().splitlines())
