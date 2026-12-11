import itertools
import re
from typing import Literal  # noqa:F401
from typing import Optional  # noqa:F401
from typing import Union
import urllib.parse

from ddtrace._trace._span_link import SpanLink
from ddtrace._trace.context import Context
from ddtrace._trace.span import Span  # noqa:F401
from ddtrace._trace.span import _get_64_highest_order_bits_as_hex
from ddtrace._trace.span import _get_64_lowest_order_bits_as_int
from ddtrace.internal import core
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.metrics import MetricRecorder
from ddtrace.internal.telemetry.metrics import get_metric_recorder

from ..constants import AUTO_KEEP
from ..constants import AUTO_REJECT
from ..constants import USER_KEEP
from ..internal._tagset import TagsetDecodeError
from ..internal._tagset import TagsetEncodeError
from ..internal._tagset import TagsetMaxSizeDecodeError
from ..internal._tagset import TagsetMaxSizeEncodeError
from ..internal._tagset import decode_tagset_string
from ..internal._tagset import encode_tagset_values
from ..internal.compat import ensure_text
from ..internal.constants import _PROPAGATION_BEHAVIOR_RESTART
from ..internal.constants import _PROPAGATION_STYLE_BAGGAGE
from ..internal.constants import _PROPAGATION_STYLE_W3C_TRACECONTEXT
from ..internal.constants import BAGGAGE_TAG_PREFIX
from ..internal.constants import DD_TRACE_BAGGAGE_MAX_BYTES
from ..internal.constants import DD_TRACE_BAGGAGE_MAX_ITEMS
from ..internal.constants import HIGHER_ORDER_TRACE_ID_BITS as _HIGHER_ORDER_TRACE_ID_BITS
from ..internal.constants import LAST_DD_PARENT_ID_KEY
from ..internal.constants import MAX_UINT_64BITS as _MAX_UINT_64BITS
from ..internal.constants import PROPAGATION_STYLE_B3_MULTI
from ..internal.constants import PROPAGATION_STYLE_B3_SINGLE
from ..internal.constants import PROPAGATION_STYLE_DATADOG
from ..internal.constants import TRACE_SOURCE_PROPAGATION_KEY
from ..internal.constants import W3C_TRACEPARENT_KEY
from ..internal.constants import W3C_TRACESTATE_KEY
from ..internal.logger import get_logger
from ..internal.sampling import validate_sampling_decision
from ..internal.utils.http import w3c_tracestate_add_p
from ..internal.utils.http import w3c_tracestate_members_after_limits
from ._utils import get_wsgi_header


log = get_logger(__name__)

# HTTP headers one should set for distributed tracing.
# These are cross-language (eg: Python, Go and other implementations should honor these)
_HTTP_BAGGAGE_PREFIX: Literal["ot-baggage-"] = "ot-baggage-"
HTTP_HEADER_TRACE_ID: Literal["x-datadog-trace-id"] = "x-datadog-trace-id"
HTTP_HEADER_PARENT_ID: Literal["x-datadog-parent-id"] = "x-datadog-parent-id"
HTTP_HEADER_SAMPLING_PRIORITY: Literal["x-datadog-sampling-priority"] = "x-datadog-sampling-priority"
HTTP_HEADER_ORIGIN: Literal["x-datadog-origin"] = "x-datadog-origin"
_HTTP_HEADER_B3_SINGLE: Literal["b3"] = "b3"
_HTTP_HEADER_B3_TRACE_ID: Literal["x-b3-traceid"] = "x-b3-traceid"
_HTTP_HEADER_B3_SPAN_ID: Literal["x-b3-spanid"] = "x-b3-spanid"
_HTTP_HEADER_B3_SAMPLED: Literal["x-b3-sampled"] = "x-b3-sampled"
_HTTP_HEADER_B3_FLAGS: Literal["x-b3-flags"] = "x-b3-flags"
_HTTP_HEADER_TAGS: Literal["x-datadog-tags"] = "x-datadog-tags"
_HTTP_HEADER_TRACEPARENT: Literal["traceparent"] = "traceparent"
_HTTP_HEADER_TRACESTATE: Literal["tracestate"] = "tracestate"
_HTTP_HEADER_BAGGAGE: Literal["baggage"] = "baggage"
BAGGAGE_DELIMITER = ","


def _possible_header(header: str) -> frozenset[str]:
    return frozenset([header, get_wsgi_header(header).lower()])


# Note that due to WSGI spec we have to also check for uppercased and prefixed
# versions of these headers
POSSIBLE_HTTP_HEADER_TRACE_IDS = _possible_header(HTTP_HEADER_TRACE_ID)
POSSIBLE_HTTP_HEADER_PARENT_IDS = _possible_header(HTTP_HEADER_PARENT_ID)
POSSIBLE_HTTP_HEADER_SAMPLING_PRIORITIES = _possible_header(HTTP_HEADER_SAMPLING_PRIORITY)
POSSIBLE_HTTP_HEADER_ORIGIN = _possible_header(HTTP_HEADER_ORIGIN)
_POSSIBLE_HTTP_HEADER_TAGS = frozenset([_HTTP_HEADER_TAGS, get_wsgi_header(_HTTP_HEADER_TAGS).lower()])
_POSSIBLE_HTTP_HEADER_B3_SINGLE_HEADER = _possible_header(_HTTP_HEADER_B3_SINGLE)
_POSSIBLE_HTTP_HEADER_B3_TRACE_IDS = _possible_header(_HTTP_HEADER_B3_TRACE_ID)
_POSSIBLE_HTTP_HEADER_B3_SPAN_IDS = _possible_header(_HTTP_HEADER_B3_SPAN_ID)
_POSSIBLE_HTTP_HEADER_B3_SAMPLEDS = _possible_header(_HTTP_HEADER_B3_SAMPLED)
_POSSIBLE_HTTP_HEADER_B3_FLAGS = _possible_header(_HTTP_HEADER_B3_FLAGS)
_POSSIBLE_HTTP_HEADER_TRACEPARENT = _possible_header(_HTTP_HEADER_TRACEPARENT)
_POSSIBLE_HTTP_HEADER_TRACESTATE = _possible_header(_HTTP_HEADER_TRACESTATE)
_POSSIBLE_HTTP_BAGGAGE_PREFIX = _possible_header(_HTTP_BAGGAGE_PREFIX)
_POSSIBLE_HTTP_BAGGAGE_HEADER = _possible_header(_HTTP_HEADER_BAGGAGE)
_WSGI_HTTP_HEADER_BAGGAGE = get_wsgi_header(_HTTP_HEADER_BAGGAGE).lower()
_WSGI_HTTP_BAGGAGE_PREFIX = get_wsgi_header(_HTTP_BAGGAGE_PREFIX).lower()

_ALL_PROPAGATION_HEADERS: frozenset[str] = (
    POSSIBLE_HTTP_HEADER_TRACE_IDS
    | POSSIBLE_HTTP_HEADER_PARENT_IDS
    | POSSIBLE_HTTP_HEADER_SAMPLING_PRIORITIES
    | POSSIBLE_HTTP_HEADER_ORIGIN
    | _POSSIBLE_HTTP_HEADER_TAGS
    | _POSSIBLE_HTTP_HEADER_B3_SINGLE_HEADER
    | _POSSIBLE_HTTP_HEADER_B3_TRACE_IDS
    | _POSSIBLE_HTTP_HEADER_B3_SPAN_IDS
    | _POSSIBLE_HTTP_HEADER_B3_SAMPLEDS
    | _POSSIBLE_HTTP_HEADER_B3_FLAGS
    | _POSSIBLE_HTTP_HEADER_TRACEPARENT
    | _POSSIBLE_HTTP_HEADER_TRACESTATE
    | _POSSIBLE_HTTP_BAGGAGE_HEADER
)
# Uppercase forms of every header name in _ALL_PROPAGATION_HEADERS for fast WSGI/uppercase matching.
_UPPER_TO_LOWER_HEADERS: dict[str, str] = {h.upper(): h for h in _ALL_PROPAGATION_HEADERS}
_ALL_UPPER_PROPAGATION_HEADERS: frozenset[str] = frozenset(_UPPER_TO_LOWER_HEADERS)
# First characters (both cases) of every header name in _ALL_PROPAGATION_HEADERS.
_PROPAGATION_HEADER_FIRST_CHARS: frozenset[str] = frozenset("xXtTbBhH")
_PROPAGATION_HEADER_FIRST_CHARS_WITH_BAGGAGE: frozenset[str] = frozenset("xXtTbBhHoO")

_HEX_BYTE_MAP: dict[str, int] = {f"{i:02x}": i for i in range(256)}
_HEX_BYTES = bytes.fromhex
_INT_FROM_BYTES = int.from_bytes
_MISSING = object()
_dict_get = dict.get


def _normalize_relevant_headers_fallback(headers, include_ot_baggage: bool) -> Optional[dict[str, str]]:
    """Fallback header normalizer for non-dict mappings or dicts with non-str keys."""
    normalized: Optional[dict[str, str]] = None
    all_headers = _ALL_PROPAGATION_HEADERS
    if not include_ot_baggage:
        first_chars = _PROPAGATION_HEADER_FIRST_CHARS
        for name, value in headers.items():
            if name and name[0] in first_chars:
                lower = name.lower()
                if lower in all_headers:
                    if normalized is None:
                        normalized = {lower: value}
                    else:
                        normalized[lower] = value
    else:
        first_chars = _PROPAGATION_HEADER_FIRST_CHARS_WITH_BAGGAGE
        baggage_prefix = _HTTP_BAGGAGE_PREFIX
        wsgi_baggage_prefix = _WSGI_HTTP_BAGGAGE_PREFIX
        for name, value in headers.items():
            if name and name[0] in first_chars:
                lower = name.lower()
                if lower in all_headers or lower.startswith(baggage_prefix) or lower.startswith(wsgi_baggage_prefix):
                    if normalized is None:
                        normalized = {lower: value}
                    else:
                        normalized[lower] = value
    return normalized


def _normalize_relevant_headers(headers, include_ot_baggage: bool) -> Optional[dict[str, str]]:
    """Return a lowercase-keyed view/dict of propagation headers, or None if none are present.

    Avoids per-key Python lowercasing and dict allocation on untraced, all-lowercase,
    and all-uppercase (WSGI) header dicts while preserving case-insensitive last-key-wins
    semantics for mixed-case inputs.
    """
    if type(headers) is dict:
        try:
            raw = "\x00".join(headers)
        except TypeError:
            return _normalize_relevant_headers_fallback(headers, include_ot_baggage)
        if raw and "A" <= raw[0] <= "Z":
            if raw == raw.upper():
                if not include_ot_baggage or "BAGGAGE" not in raw:
                    all_upper = _ALL_UPPER_PROPAGATION_HEADERS
                    matched = (
                        all_upper.intersection(headers)
                        if len(headers) < len(all_upper)
                        else (headers.keys() & all_upper)
                    )
                    if not matched:
                        return None
                    upper_to_lower = _UPPER_TO_LOWER_HEADERS
                    return {upper_to_lower[k]: headers[k] for k in matched}
                return {k.lower(): v for k, v in headers.items()}
            lower = raw.lower()
        else:
            lower = raw.lower()
            if raw == lower:
                all_headers = _ALL_PROPAGATION_HEADERS
                is_disjoint = (
                    all_headers.isdisjoint(headers)
                    if len(headers) < len(all_headers)
                    else headers.keys().isdisjoint(all_headers)
                )
                if is_disjoint and (not include_ot_baggage or "baggage" not in lower):
                    return None
                return headers
        if (
            "x-datadog-" not in lower
            and "x_datadog_" not in lower
            and "traceparent" not in lower
            and "tracestate" not in lower
            and "baggage" not in lower
            and "b3" not in lower
        ):
            return None
        return {k.lower(): v for k, v in headers.items()}
    return _normalize_relevant_headers_fallback(headers, include_ot_baggage)


def _extract_header_value(
    possible_header_names: frozenset[str], headers: dict[str, str], default: Optional[str] = None
) -> Optional[str]:
    for header in possible_header_names:
        if header in headers:
            return ensure_text(headers[header], errors="backslashreplace")

    return default


def _attach_baggage_to_context(headers: dict[str, str], context: Context):
    if context is not None:
        for key, value in headers.items():
            for possible_prefix in _POSSIBLE_HTTP_BAGGAGE_PREFIX:
                if key.startswith(possible_prefix):
                    context.set_baggage_item(key[len(possible_prefix) :], value)


def _hex_id_to_dd_id(hex_id: str) -> int:
    """Helper to convert hex ids into Datadog compatible ints."""
    return int(hex_id, 16)


_b3_id_to_dd_id = _hex_id_to_dd_id


def _dd_id_to_b3_id(dd_id: int) -> str:
    """Helper to convert Datadog trace/span int ids into lower case hex values"""
    if dd_id > _MAX_UINT_64BITS:
        # b3 trace ids can have the length of 16 or 32 characters:
        # https://github.com/openzipkin/b3-propagation#traceid
        return f"{dd_id:032x}"
    return f"{dd_id:016x}"


# Propagation runs on every inject/extract, use MetricRecorder for extra-fast dispatch. Both parts
# of the key come from fixed sets (a handful of metric names, the supported propagation styles), so
# this stays small.
_HTTP_TELEMETRY_RECORDERS: dict[tuple[str, str], MetricRecorder] = {}


def _record_http_telemetry(metric_name: str, header_style: str) -> None:
    """Record telemetry metric for HTTP propagation operations.

    :param metric_name: The name of the metric to record
    :param header_style: propagation style the metric is tagged with
    """
    key = (metric_name, header_style)
    recorder = _HTTP_TELEMETRY_RECORDERS.get(key)
    if recorder is None:
        # Two threads can both miss here; get_metric_recorder hands them the same recorder, so the
        # loser of the race to assign below is not a second native context.
        recorder = _HTTP_TELEMETRY_RECORDERS[key] = get_metric_recorder(
            TELEMETRY_NAMESPACE.TRACERS, metric_name, tags=(("header_style", header_style),)
        )
    recorder.add()


_BAGGAGE_TRUNCATED_ITEM_COUNT = get_metric_recorder(
    TELEMETRY_NAMESPACE.TRACERS,
    "context_header.truncated",
    tags=(("truncation_reason", "baggage_item_count_exceeded"),),
)
_BAGGAGE_TRUNCATED_BYTE_COUNT = get_metric_recorder(
    TELEMETRY_NAMESPACE.TRACERS,
    "context_header.truncated",
    tags=(("truncation_reason", "baggage_byte_count_exceeded"),),
)
_BAGGAGE_MALFORMED = get_metric_recorder(
    TELEMETRY_NAMESPACE.TRACERS,
    "context_header_style.malformed",
    tags=(("header_style", _PROPAGATION_STYLE_BAGGAGE),),
)


class _MetaDict(dict[str, str]):
    """dict subclass for Context._meta that caches the serialized x-datadog-tags header.

    Does not override dict mutation methods so all item writes/reads run at native C dict
    speed; cache validity is verified against _raw_tags_snapshot at inject time.
    """

    __slots__ = ("_raw_tags", "_raw_tags_snapshot", "_raw_tags_canonical")
    _raw_tags: Optional[str]
    _raw_tags_snapshot: Optional[dict[str, str]]
    _raw_tags_canonical: bool

    def __reduce__(self):
        return (dict, (dict(self),))


def _raw_tags_still_valid(meta: dict[str, str], snapshot: dict[str, str]) -> bool:
    """Verify _dd.p.* entries in meta still match snapshot (catches C-API PyDict mutations)."""
    snapshot_len = len(snapshot)
    if len(meta) == snapshot_len:
        return meta == snapshot
    try:
        matched = 0
        for k, v in meta.items():
            if k.startswith("_dd.p."):
                if _dict_get(snapshot, k, _MISSING) != v:
                    return False
                matched += 1
    except RuntimeError:
        return False
    return matched == snapshot_len


class _DatadogMultiHeader:
    """Helper class for injecting/extract Datadog multi header format

    Headers:

      - ``x-datadog-trace-id`` the context trace id as a uint64 integer
      - ``x-datadog-parent-id`` the context current span id as a uint64 integer
      - ``x-datadog-sampling-priority`` integer representing the sampling decision.
        ``<= 0`` (Reject) or ``> 1`` (Keep)
      - ``x-datadog-origin`` optional name of origin Datadog product which initiated the request
      - ``x-datadog-tags`` optional tracer tags

    Restrictions:

      - Trace tag key-value pairs in ``x-datadog-tags`` are extracted from incoming requests.
      - Only trace tags with keys prefixed with ``_dd.p.`` are propagated.
      - The trace tag keys must be printable ASCII characters excluding space, comma, and equals.
      - The trace tag values must be printable ASCII characters excluding comma. Leading and
        trailing spaces are trimmed.
    """

    _X_DATADOG_TAGS_EXTRACT_REJECT = frozenset(["_dd.p.upstream_services"])

    @staticmethod
    def _is_valid_datadog_trace_tag_key(key):
        return key.startswith("_dd.p.")

    @staticmethod
    def _get_tags_value(headers: dict[str, str]) -> Optional[str]:
        return _extract_header_value(
            _POSSIBLE_HTTP_HEADER_TAGS,
            headers,
            default="",
        )

    @staticmethod
    def _extract_meta(tags_value):
        # Do not fail if the tags are malformed
        try:
            decoded = decode_tagset_string(tags_value)
            reject = _DatadogMultiHeader._X_DATADOG_TAGS_EXTRACT_REJECT
            if decoded:
                all_valid = True
                for k in decoded:
                    if not k.startswith("_dd.p.") or k in reject:
                        all_valid = False
                        break
                if all_valid:
                    meta = _MetaDict(decoded)
                    meta._raw_tags = tags_value
                    meta._raw_tags_snapshot = decoded
                    meta._raw_tags_canonical = False
                    return meta
            meta = {k: v for (k, v) in decoded.items() if k not in reject and k.startswith("_dd.p.")}
        except TagsetMaxSizeDecodeError:
            meta = {
                "_dd.propagation_error": "extract_max_size",
            }
            log.warning("failed to decode x-datadog-tags: %r", tags_value, exc_info=True)
        except TagsetDecodeError:
            meta = {
                "_dd.propagation_error": "decoding_error",
            }
            log.debug("failed to decode x-datadog-tags: %r", tags_value, exc_info=True)
        return meta

    @staticmethod
    def _put_together_trace_id(trace_id_hob_hex: str, low_64_bits: int) -> int:
        # combine highest and lowest order hex values to create a 128 bit trace_id
        return int(trace_id_hob_hex + f"{low_64_bits:016x}", 16)

    @staticmethod
    def _higher_order_is_valid(upper_64_bits: str) -> bool:
        try:
            if len(upper_64_bits) != 16 or not (int(upper_64_bits, 16) and upper_64_bits == upper_64_bits.lower()):
                raise ValueError
        except ValueError:
            return False

        return True

    @staticmethod
    def _inject(span_context: Context, headers: dict[str, str]) -> None:
        if span_context.trace_id is None or span_context.span_id is None:
            log.debug("tried to inject invalid context %r", span_context)
            return

        meta = span_context._meta
        # When apm tracing is not enabled, only distributed traces with the `_dd.p.ts` tag
        # are propagated. If the tag is not present, we should not propagate downstream.
        if not standalone_config.apm_tracing_enabled and (TRACE_SOURCE_PROPAGATION_KEY not in meta):
            return

        if span_context.trace_id > _MAX_UINT_64BITS:
            # set lower order 64 bits in `x-datadog-trace-id` header. For backwards compatibility these
            # bits should be converted to a base 10 integer.
            headers[HTTP_HEADER_TRACE_ID] = str(_get_64_lowest_order_bits_as_int(span_context.trace_id))
            # set higher order 64 bits in `_dd.p.tid` to propagate the full 128 bit trace id.
            # Note - The higher order bits must be encoded in hex
            tid_hex = _get_64_highest_order_bits_as_hex(span_context.trace_id)
            if meta.get(_HIGHER_ORDER_TRACE_ID_BITS) != tid_hex:
                meta[_HIGHER_ORDER_TRACE_ID_BITS] = tid_hex
        else:
            headers[HTTP_HEADER_TRACE_ID] = str(span_context.trace_id)

        headers[HTTP_HEADER_PARENT_ID] = str(span_context.span_id)
        sampling_priority = span_context.sampling_priority
        # Propagate priority only if defined
        if sampling_priority is not None:
            headers[HTTP_HEADER_SAMPLING_PRIORITY] = str(sampling_priority)
        # Propagate origin only if defined
        dd_origin = span_context.dd_origin
        if dd_origin is not None:
            headers[HTTP_HEADER_ORIGIN] = ensure_text(dd_origin)

        if not config._x_datadog_tags_enabled:
            meta["_dd.propagation_error"] = "disabled"
            return

        # Do not try to encode tags if we have already tried and received an error
        if "_dd.propagation_error" in meta:
            return

        if meta:
            max_length = config._x_datadog_tags_max_length
            cached_meta = meta if isinstance(meta, _MetaDict) else None
            if cached_meta is not None:
                raw_tags = cached_meta._raw_tags
                raw_tags_snapshot = cached_meta._raw_tags_snapshot
                if raw_tags is not None and raw_tags_snapshot is not None:
                    if not cached_meta._raw_tags_canonical:
                        if (
                            raw_tags.count(",") + 1 == len(raw_tags_snapshot)
                            and "= " not in raw_tags
                            and " ," not in raw_tags
                            and not raw_tags.endswith(" ")
                        ):
                            cached_meta._raw_tags_canonical = True
                        else:
                            cached_meta._raw_tags = None
                            cached_meta._raw_tags_snapshot = None
                            raw_tags = None
                    if (
                        raw_tags is not None
                        and len(raw_tags) <= max_length
                        and _raw_tags_still_valid(cached_meta, raw_tags_snapshot)
                    ):
                        headers[_HTTP_HEADER_TAGS] = raw_tags
                        _record_http_telemetry("context_header_style.injected", PROPAGATION_STYLE_DATADOG)
                        return

            # Only propagate trace tags which means ignoring the _dd.origin
            context_meta = list(meta.items())
            tags_to_encode = {k: v for k, v in context_meta if k.startswith("_dd.p.")}

            if tags_to_encode:
                try:
                    encoded = encode_tagset_values(tags_to_encode, max_size=max_length)
                    headers[_HTTP_HEADER_TAGS] = encoded
                    if cached_meta is not None:
                        cached_meta._raw_tags = encoded
                        cached_meta._raw_tags_snapshot = tags_to_encode
                        cached_meta._raw_tags_canonical = True
                except TagsetMaxSizeEncodeError:
                    # We hit the max size allowed, add a tag to the context to indicate this happened
                    meta["_dd.propagation_error"] = "inject_max_size"
                    log.warning("failed to encode x-datadog-tags", exc_info=True)
                except TagsetEncodeError:
                    # We hit an encoding error, add a tag to the context to indicate this happened
                    meta["_dd.propagation_error"] = "encoding_error"
                    log.warning("failed to encode x-datadog-tags", exc_info=True)
            elif cached_meta is not None:
                cached_meta._raw_tags = None
                cached_meta._raw_tags_snapshot = None
                cached_meta._raw_tags_canonical = False

        # Record telemetry for successful injection
        _record_http_telemetry("context_header_style.injected", PROPAGATION_STYLE_DATADOG)

    @staticmethod
    def _extract(headers: dict[str, str]) -> Optional[Context]:
        trace_id_str = _extract_header_value(POSSIBLE_HTTP_HEADER_TRACE_IDS, headers)
        if trace_id_str is None:
            return None
        try:
            trace_id = int(trace_id_str)
        except ValueError:
            trace_id = 0

        if trace_id <= 0 or trace_id > _MAX_UINT_64BITS:
            log.warning(
                "Invalid trace id: %r. `x-datadog-trace-id` must be greater than zero and less than 2**64", trace_id_str
            )
            return None

        parent_span_id = _extract_header_value(
            POSSIBLE_HTTP_HEADER_PARENT_IDS,
            headers,
            default="0",
        )
        sampling_priority = _extract_header_value(
            POSSIBLE_HTTP_HEADER_SAMPLING_PRIORITIES,
            headers,
        )
        origin = _extract_header_value(
            POSSIBLE_HTTP_HEADER_ORIGIN,
            headers,
        )

        meta = None

        tags_value = _DatadogMultiHeader._get_tags_value(headers)
        if tags_value:
            meta = _DatadogMultiHeader._extract_meta(tags_value)

        # When 128 bit trace ids are propagated the 64 lowest order bits are set in the `x-datadog-trace-id`
        # header. The 64 highest order bits are encoded in base 16 and store in the `_dd.p.tid` tag.
        # Here we reconstruct the full 128 bit trace_id if 128-bit trace id generation is enabled.
        if meta and _HIGHER_ORDER_TRACE_ID_BITS in meta:
            trace_id_hob_hex = meta[_HIGHER_ORDER_TRACE_ID_BITS]
            if _DatadogMultiHeader._higher_order_is_valid(trace_id_hob_hex):
                if config._128_bit_trace_id_enabled:
                    trace_id = _DatadogMultiHeader._put_together_trace_id(trace_id_hob_hex, trace_id)
            else:
                meta["_dd.propagation_error"] = f"malformed_tid {trace_id_hob_hex}"
                del meta[_HIGHER_ORDER_TRACE_ID_BITS]
                log.warning("malformed_tid: %s. Failed to decode trace id from http headers", trace_id_hob_hex)

        if not meta:
            meta = {}
        # Try to parse values into their expected types
        try:
            if sampling_priority is not None:
                sampling_priority = int(sampling_priority)  # type: ignore[assignment]

            if meta:
                meta = validate_sampling_decision(meta)

            if not standalone_config.apm_tracing_enabled:
                # When apm tracing is not enabled, only distributed traces with the `_dd.p.ts` tag
                # are propagated downstream, however we need 1 trace per minute sent to the backend, so
                # we unset sampling priority so the rate limiter decides.
                if not meta or TRACE_SOURCE_PROPAGATION_KEY not in meta:
                    sampling_priority = None
                # If the trace has appsec propagation tag, the default priority is user keep
                elif meta and TRACE_SOURCE_PROPAGATION_KEY in meta:
                    sampling_priority = 2  # type: ignore[assignment]

            return Context(
                # DEV: Do not allow `0` for trace id or span id, use None instead
                trace_id=trace_id or None,
                span_id=int(parent_span_id) or None,  # type: ignore[arg-type]
                sampling_priority=sampling_priority,  # type: ignore[arg-type]
                dd_origin=origin,
                meta=meta,
            )
        except (TypeError, ValueError):
            log.debug(
                (
                    "received invalid x-datadog-* headers, "
                    "trace-id: %r, parent-id: %r, priority: %r, origin: %r, tags:%r"
                ),
                trace_id,
                parent_span_id,
                sampling_priority,
                origin,
                tags_value,
            )
        return None


class _B3MultiHeader:
    """Helper class to inject/extract B3 Multi-Headers

    https://github.com/openzipkin/b3-propagation/blob/3e54cda11620a773d53c7f64d2ebb10d3a01794c/README.md#multiple-headers

    Example::

        X-B3-TraceId: 80f198ee56343ba864fe8b2a57d3eff7
        X-B3-ParentSpanId: 05e3ac9a4f6e3b90
        X-B3-SpanId: e457b5a2e4d86bd1
        X-B3-Sampled: 1


    Headers:

      - ``X-B3-TraceId`` header is encoded as 32 or 16 lower-hex characters.
      - ``X-B3-SpanId`` header is encoded as 16 lower-hex characters.
      - ``X-B3-Sampled`` header value of ``0`` means Deny, ``1`` means Accept, and absent means to defer.
      - ``X-B3-Flags`` header is used to set ``1`` meaning Debug or an Accept.

    Restrictions:

      - ``X-B3-Sampled`` and ``X-B3-Flags`` should never both be set

    Implementation details:

      - Sampling priority gets encoded as:
        - ``sampling_priority <= 0`` -> ``X-B3-Sampled: 0``
        - ``sampling_priority == 1`` -> ``X-B3-Sampled: 1``
        - ``sampling_priority > 1`` -> ``X-B3-Flags: 1``
      - Sampling priority gets decoded as:
        - ``X-B3-Sampled: 0`` -> ``sampling_priority = 0``
        - ``X-B3-Sampled: 1`` -> ``sampling_priority = 1``
        - ``X-B3-Flags: 1`` -> ``sampling_priority = 2``
      - ``X-B3-TraceId`` is not required, will use ``None`` when not present
      - ``X-B3-SpanId`` is not required, will use ``None`` when not present
    """

    @staticmethod
    def _inject(span_context: Context, headers: dict[str, str]) -> None:
        if span_context.trace_id is None or span_context.span_id is None:
            log.debug("tried to inject invalid context %r", span_context)
            return

        headers[_HTTP_HEADER_B3_TRACE_ID] = _dd_id_to_b3_id(span_context.trace_id)
        headers[_HTTP_HEADER_B3_SPAN_ID] = _dd_id_to_b3_id(span_context.span_id)
        sampling_priority = span_context.sampling_priority
        # Propagate priority only if defined
        if sampling_priority is not None:
            if sampling_priority <= 0:
                headers[_HTTP_HEADER_B3_SAMPLED] = "0"
            elif sampling_priority == 1:
                headers[_HTTP_HEADER_B3_SAMPLED] = "1"
            elif sampling_priority > 1:
                headers[_HTTP_HEADER_B3_FLAGS] = "1"

        # Record telemetry for successful injection
        _record_http_telemetry("context_header_style.injected", PROPAGATION_STYLE_B3_MULTI)

    @staticmethod
    def _extract(headers: dict[str, str]) -> Optional[Context]:
        trace_id_val = _extract_header_value(
            _POSSIBLE_HTTP_HEADER_B3_TRACE_IDS,
            headers,
        )
        if trace_id_val is None:
            return None

        span_id_val = _extract_header_value(
            _POSSIBLE_HTTP_HEADER_B3_SPAN_IDS,
            headers,
        )
        sampled = _extract_header_value(
            _POSSIBLE_HTTP_HEADER_B3_SAMPLEDS,
            headers,
        )
        flags = _extract_header_value(
            _POSSIBLE_HTTP_HEADER_B3_FLAGS,
            headers,
        )

        # Try to parse values into their expected types
        try:
            # DEV: We are allowed to have only x-b3-sampled/flags
            # DEV: Do not allow `0` for trace id or span id, use None instead
            trace_id = None
            span_id = None
            if trace_id_val is not None:
                trace_id = _b3_id_to_dd_id(trace_id_val) or None
            if span_id_val is not None:
                span_id = _b3_id_to_dd_id(span_id_val) or None

            sampling_priority = None
            if sampled is not None:
                if sampled == "0":
                    sampling_priority = AUTO_REJECT
                elif sampled == "1":
                    sampling_priority = AUTO_KEEP
            if flags == "1":
                sampling_priority = USER_KEEP

            return Context(
                trace_id=trace_id,
                span_id=span_id,
                sampling_priority=sampling_priority,
            )
        except (TypeError, ValueError):
            log.debug(
                "received invalid x-b3-* headers, trace-id: %r, span-id: %r, sampled: %r, flags: %r",
                trace_id_val,
                span_id_val,
                sampled,
                flags,
            )
        return None


class _B3SingleHeader:
    """Helper class to inject/extract B3

    https://github.com/openzipkin/b3-propagation/blob/3e54cda11620a773d53c7f64d2ebb10d3a01794c/README.md#single-header

    Format::

        b3={TraceId}-{SpanId}-{SamplingState}-{ParentSpanId}

    Example::

        b3: 80f198ee56343ba864fe8b2a57d3eff7-e457b5a2e4d86bd1-1-05e3ac9a4f6e3b90


    Values:

      - ``TraceId`` header is encoded as 32 or 16 lower-hex characters.
      - ``SpanId`` header is encoded as 16 lower-hex characters.
      - ``SamplingState`` header value of ``0`` means Deny, ``1`` means Accept, and ``d`` means Debug
      - ``ParentSpanId`` header is not used/ignored if sent

    Restrictions:

      - ``ParentSpanId`` value is ignored/not used

    Implementation details:

      - Sampling priority gets encoded as:
        - ``sampling_priority <= 0`` -> ``SamplingState: 0``
        - ``sampling_priority == 1`` -> ``SamplingState: 1``
        - ``sampling_priority > 1`` -> ``SamplingState: d``
      - Sampling priority gets decoded as:
        - ``SamplingState: 0`` -> ``sampling_priority = 0``
        - ``SamplingState: 1`` -> ``sampling_priority = 1``
        - ``SamplingState: d`` -> ``sampling_priority = 2``
      - ``TraceId`` is not required, will use ``None`` when not present
      - ``SpanId`` is not required, will use ``None`` when not present
    """

    @staticmethod
    def _inject(span_context: Context, headers: dict[str, str]) -> None:
        if span_context.trace_id is None or span_context.span_id is None:
            log.debug("tried to inject invalid context %r", span_context)
            return

        single_header = f"{_dd_id_to_b3_id(span_context.trace_id)}-{_dd_id_to_b3_id(span_context.span_id)}"
        sampling_priority = span_context.sampling_priority
        if sampling_priority is not None:
            if sampling_priority <= 0:
                single_header += "-0"
            elif sampling_priority == 1:
                single_header += "-1"
            elif sampling_priority > 1:
                single_header += "-d"
        headers[_HTTP_HEADER_B3_SINGLE] = single_header

        # Record telemetry for successful injection
        _record_http_telemetry("context_header_style.injected", PROPAGATION_STYLE_B3_SINGLE)

    @staticmethod
    def _extract(headers: dict[str, str]) -> Optional[Context]:
        single_header = _extract_header_value(_POSSIBLE_HTTP_HEADER_B3_SINGLE_HEADER, headers)
        if not single_header:
            return None

        trace_id = None
        span_id = None
        sampled = None

        parts = single_header.split("-")
        trace_id_val = None
        span_id_val = None

        # Only SamplingState is provided
        if len(parts) == 1:
            (sampled,) = parts

        # Only TraceId and SpanId are provided
        elif len(parts) == 2:
            trace_id_val, span_id_val = parts

        # Full header, ignore any ParentSpanId present
        elif len(parts) >= 3:
            trace_id_val, span_id_val, sampled = parts[:3]

        # Try to parse values into their expected types
        try:
            # DEV: We are allowed to have only x-b3-sampled/flags
            # DEV: Do not allow `0` for trace id or span id, use None instead
            if trace_id_val is not None:
                trace_id = _b3_id_to_dd_id(trace_id_val) or None
            if span_id_val is not None:
                span_id = _b3_id_to_dd_id(span_id_val) or None

            sampling_priority = None
            if sampled is not None:
                if sampled == "0":
                    sampling_priority = AUTO_REJECT
                elif sampled == "1":
                    sampling_priority = AUTO_KEEP
                elif sampled == "d":
                    sampling_priority = USER_KEEP

            return Context(
                trace_id=trace_id,
                span_id=span_id,
                sampling_priority=sampling_priority,
            )
        except (TypeError, ValueError):
            log.debug(
                "received invalid b3 header, b3: %r",
                single_header,
            )
        return None


class _TraceContext:
    """Helper class to inject/extract W3C Trace Context
    https://www.w3.org/TR/trace-context/
    Overview:
      - ``traceparent`` header describes the position of the incoming request in its
        trace graph in a portable, fixed-length format. Its design focuses on
        fast parsing. Every tracing tool MUST properly set traceparent even when
        it only relies on vendor-specific information in tracestate
      - ``tracestate`` header extends traceparent with vendor-specific data represented
        by a set of name/value pairs. Storing information in tracestate is
        optional.

    The format for ``traceparent`` is::
      HEXDIGLC        = DIGIT / "a" / "b" / "c" / "d" / "e" / "f"
      value           = version "-" version-format
      version         = 2HEXDIGLC
      version-format  = trace-id "-" parent-id "-" trace-flags
      trace-id        = 32HEXDIGLC
      parent-id       = 16HEXDIGLC
      trace-flags     = 2HEXDIGLC

    Example value of HTTP ``traceparent`` header::
        value = 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01
        base16(version) = 00
        base16(trace-id) = 4bf92f3577b34da6a3ce929d0e0e4736
        base16(parent-id) = 00f067aa0ba902b7
        base16(trace-flags) = 01  // sampled

    The format for ``tracestate`` is key value pairs with each entry limited to 256 characters.
    An example of the ``dd`` list member we would add is::
    "dd=s:2;o:rum;t.dm:-4;t.usr.id:baz64;t.ksr:0.0001"

    Implementation details:
      - Datadog Trace and Span IDs are 64-bit unsigned integers.
      - The W3C Trace Context Trace ID is a 16-byte hexadecimal string.
      - If the incoming traceparent is invalid we DO NOT use the tracecontext headers.
        Otherwise, the trace-id value is set to the hex-encoded value of the trace-id.
        If the trace-id is a 64-bit value (i.e. a Datadog trace-id),
        then the upper half of the hex-encoded value will be all zeroes.

      - The tracestate header will have one list member added to it, ``dd``, which contains
        values that would be in x-datadog-tags as well as those needed for propagation information.
        The keys to the ``dd`` values have been shortened as follows to save space:
        ``sampling_priority`` = ``s``
        ``origin`` = ``o``
        ``_dd.p.`` prefix = ``t.``
    """

    @staticmethod
    def decode_tag_val(tag_val):
        # type str -> str
        return tag_val.replace("~", "=")

    @staticmethod
    def _get_traceparent_values(tp: str) -> tuple[int, int, Literal[0, 1]]:
        """If there is no traceparent, or if the traceparent value is invalid raise a ValueError.
        Otherwise we extract the trace-id, span-id, and sampling priority from the
        traceparent header.
        """
        # Format: <2 hex version>-<32 hex trace-id>-<16 hex span-id>-<2 hex flags>[-<future>]
        tp_stripped = tp.strip()
        tp_len = len(tp_stripped)
        if tp_len < 55 or tp_stripped[2] != "-" or tp_stripped[35] != "-" or tp_stripped[52] != "-":
            raise ValueError("Invalid traceparent version: %s" % tp)

        head = tp_stripped if tp_len == 55 else tp_stripped[:55]
        if head != head.lower():
            raise ValueError("Invalid traceparent version: %s" % tp)

        trace_flags = _HEX_BYTE_MAP.get(head[53:55])
        if trace_flags is None:
            raise ValueError("Invalid traceparent version: %s" % tp)

        tid_bytes = _HEX_BYTES(head[3:35])
        sid_bytes = _HEX_BYTES(head[36:52])
        if len(tid_bytes) != 16 or len(sid_bytes) != 8:
            raise ValueError("Invalid traceparent version: %s" % tp)

        if tp_len != 55 or head[0] != "0" or head[1] != "0":
            version = head[:2]
            if version not in _HEX_BYTE_MAP:
                raise ValueError("Invalid traceparent version: %s" % tp)
            if tp_len != 55 and not (tp_len > 56 and tp_stripped[55] == "-" and "\n" not in tp_stripped[56:]):
                raise ValueError("Invalid traceparent version: %s" % tp)
            if version == "ff":
                # https://www.w3.org/TR/trace-context/#version
                raise ValueError("ff is an invalid traceparent version: %s" % tp)
            if version == "00":
                raise ValueError(
                    "Traceparents with the version `00` should contain 4 values delimited by a dash: %s" % tp
                )
            # currently 00 is the only version format, but if future versions come up we may need to add changes
            log.warning("unsupported traceparent version:%r, still attempting to parse", version)

        trace_id = _INT_FROM_BYTES(tid_bytes, "big")
        span_id = _INT_FROM_BYTES(sid_bytes, "big")

        # All 0s are invalid values
        if trace_id == 0:
            raise ValueError("0 value for trace_id is invalid")
        if span_id == 0:
            raise ValueError("0 value for span_id is invalid")

        # there's currently only one trace flag, which denotes sampling priority
        # was set to keep "01" or drop "00"
        # trace flags is a bit field: https://www.w3.org/TR/trace-context/#trace-flags
        # if statement is required to cast traceflags to a Literal
        sampling_priority: Literal[0, 1] = 1 if trace_flags & 0x1 else 0

        return trace_id, span_id, sampling_priority

    @staticmethod
    def _get_tracestate_values(ts_l: list[str]) -> tuple[Optional[int], dict[str, str], Optional[str], Optional[str]]:
        # tracestate list parsing example: ["dd=s:2;o:rum;t.dm:-4;t.usr.id:baz64","congo=t61rcWkgMzE"]
        # -> 2, {"_dd.p.dm":"-4","_dd.p.usr.id":"baz64"}, "rum"

        dd = None
        for list_mem in ts_l:
            if list_mem.startswith("dd="):
                # cut out dd= before turning into dict
                list_mem = list_mem[3:]
                # since tags can have a value with a :, we need to only split on the first instance of :
                dd = dict(item.split(":", 1) for item in list_mem.split(";"))

        # parse out values
        if dd:
            sampling_priority_ts = dd.get("s")
            if sampling_priority_ts is not None:
                sampling_priority_ts_int = int(sampling_priority_ts)
            else:
                sampling_priority_ts_int = None

            origin = dd.get("o")
            if origin:
                # we encode "=" as "~" in tracestate so need to decode here
                origin = _TraceContext.decode_tag_val(origin)

            # Get last datadog parent id, this field is used to reconnect traces with missing spans
            lpid = dd.get("p")

            # need to convert from t. to _dd.p.
            other_propagated_tags = {
                "_dd.p.%s" % k[2:]: _TraceContext.decode_tag_val(v) for (k, v) in dd.items() if k.startswith("t.")
            }

            return sampling_priority_ts_int, other_propagated_tags, origin, lpid
        else:
            return None, {}, None, None

    @staticmethod
    def _get_sampling_priority(
        traceparent_sampled: int, tracestate_sampling_priority: Optional[int], origin: Optional[str] = None
    ):
        """
        When the traceparent sampled flag is set, the Datadog sampling priority is either
        1 or a positive value of sampling priority if propagated in tracestate.

        When the traceparent sampled flag is not set, the Datadog sampling priority is either
        0 or a negative value of sampling priority if propagated in tracestate.

        When origin is "rum" and there is no sampling priority propagated in tracestate, the above rules do not apply.
        """
        from_rum_wo_priority = not tracestate_sampling_priority and origin == "rum"

        if (
            not from_rum_wo_priority
            and traceparent_sampled == 0
            and (not tracestate_sampling_priority or tracestate_sampling_priority >= 0)
        ):
            sampling_priority = 0
        elif (
            not from_rum_wo_priority
            and traceparent_sampled == 1
            and (not tracestate_sampling_priority or tracestate_sampling_priority < 0)
        ):
            sampling_priority = 1
        else:
            # The two other options provided for clarity:
            # elif traceparent_sampled == 1 and tracestate_sampling_priority > 0:
            # elif traceparent_sampled == 0 and tracestate_sampling_priority <= 0:
            sampling_priority = tracestate_sampling_priority  # type: ignore

        return sampling_priority

    @staticmethod
    def _tracestate_members_after_limits(members_stripped: list[str]) -> list[str]:
        return w3c_tracestate_members_after_limits(members_stripped)

    @staticmethod
    def _extract(headers: dict[str, str]) -> Optional[Context]:
        try:
            tp = _extract_header_value(_POSSIBLE_HTTP_HEADER_TRACEPARENT, headers)
            if tp is None:
                log.debug("no traceparent header")
                return None
            # Keep the canonical value in Context metadata. The parser accepts HTTP
            # optional whitespace, but Context later uses fixed traceparent offsets
            # when preserving the upstream trace ID and flags during injection.
            tp = tp.strip()
            trace_id, span_id, trace_flag = _TraceContext._get_traceparent_values(tp)
        except (ValueError, AssertionError):
            log.exception("received invalid w3c traceparent: %s ", tp, extra={"send_to_telemetry": False})
            return None

        meta = {W3C_TRACEPARENT_KEY: tp}

        ts = _extract_header_value(_POSSIBLE_HTTP_HEADER_TRACESTATE, headers)
        return _TraceContext._get_context(trace_id, span_id, trace_flag, ts, meta)

    @staticmethod
    def _get_context(
        trace_id: int,
        span_id: int,
        trace_flag: Optional[Literal[0, 1]],
        ts: Optional[str],
        meta: Optional[dict[str, str]] = None,
    ) -> Context:
        if meta is None:
            meta = {}
        origin = None
        sampling_priority = trace_flag
        if ts:
            # whitespace is allowed, but whitespace to start or end values should be trimmed
            # e.g. "foo=1 \t , \t bar=2, \t baz=3" -> "foo=1,bar=2,baz=3"
            members_stripped = [member.strip() for member in ts.split(",")]
            ts_l = _TraceContext._tracestate_members_after_limits(members_stripped)
            ts = ",".join(ts_l)
            # the value MUST contain only ASCII characters in the
            # range of 0x20 to 0x7E
            if re.search(r"[^\x20-\x7E]+", ts):
                log.debug("received invalid tracestate header: %r", ts)
            else:
                # store tracestate so we keep other vendor data for injection, even if dd ends up being invalid
                meta[W3C_TRACESTATE_KEY] = ts
                try:
                    tracestate_values = _TraceContext._get_tracestate_values(ts_l)
                except (TypeError, ValueError):
                    log.debug("received invalid dd header value in tracestate: %r ", ts)
                    tracestate_values = None

                if tracestate_values:
                    sampling_priority_ts, other_propagated_tags, origin, lpid = tracestate_values
                    meta.update(other_propagated_tags.items())
                    if lpid:
                        meta[LAST_DD_PARENT_ID_KEY] = lpid

                    if trace_flag is not None:
                        sampling_priority = _TraceContext._get_sampling_priority(
                            trace_flag, sampling_priority_ts, origin
                        )
                else:
                    log.debug("no dd list member in tracestate from incoming request: %r", ts)

        return Context(
            trace_id=trace_id,
            span_id=span_id,
            sampling_priority=sampling_priority,
            dd_origin=origin,
            meta=meta,
        )

    @staticmethod
    def _inject(span_context: Context, headers: dict[str, str]) -> None:
        tp = span_context._traceparent
        if tp:
            headers[_HTTP_HEADER_TRACEPARENT] = tp
            if span_context._is_remote is False:
                # Datadog Span is active, so the current span_id is the last datadog span_id
                headers[_HTTP_HEADER_TRACESTATE] = w3c_tracestate_add_p(
                    span_context._tracestate, span_context.span_id or 0
                )
            elif LAST_DD_PARENT_ID_KEY in span_context._meta:
                # Datadog Span is not active, propagate the last datadog span_id
                span_id = int(span_context._meta[LAST_DD_PARENT_ID_KEY], 16)
                headers[_HTTP_HEADER_TRACESTATE] = w3c_tracestate_add_p(span_context._tracestate, span_id)
            else:
                headers[_HTTP_HEADER_TRACESTATE] = span_context._tracestate

        # Record telemetry for successful injection
        _record_http_telemetry("context_header_style.injected", _PROPAGATION_STYLE_W3C_TRACECONTEXT)


class _BaggageHeader:
    """Helper class to inject/extract Baggage Headers"""

    SAFE_CHARACTERS_KEY = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!#$%&'*+-.^_`|~"
    SAFE_CHARACTERS_VALUE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!#$%&'()*+-./:<>?@[]^_`{|}~"

    # Percent-encoding an already-safe string is the identity, and quote() costs ~3x a set check,
    # so only fall back to quote() when the string has a character outside the safe set.
    _SAFE_KEY_SET = frozenset(SAFE_CHARACTERS_KEY)
    _SAFE_VALUE_SET = frozenset(SAFE_CHARACTERS_VALUE)

    # Applications use a small, stable set of baggage keys, so remember how each one encodes.
    # Keys can also arrive from upstream headers and are re-injected, so the cache is bounded:
    # it is emptied when full. A race between threads only costs a redundant recomputation,
    # because the encoding is a pure function of the key.
    _KEY_CACHE_MAX_SIZE = 256
    _key_cache: dict[str, str] = {}

    @staticmethod
    def _encode_key(key: str) -> str:
        cache = _BaggageHeader._key_cache
        encoded = cache.get(key)
        if encoded is not None:
            return encoded
        stripped = str(key).strip()
        if _BaggageHeader._SAFE_KEY_SET.issuperset(stripped):
            encoded = stripped
        else:
            encoded = urllib.parse.quote(stripped, safe=_BaggageHeader.SAFE_CHARACTERS_KEY)
        if len(cache) >= _BaggageHeader._KEY_CACHE_MAX_SIZE:
            cache.clear()
        cache[key] = encoded
        return encoded

    @staticmethod
    def _encode_value(value: str) -> str:
        value = str(value).strip()
        if _BaggageHeader._SAFE_VALUE_SET.issuperset(value):
            return value
        return urllib.parse.quote(value, safe=_BaggageHeader.SAFE_CHARACTERS_VALUE)

    @staticmethod
    def _caller_members(
        headers: dict[str, str], extra_items: dict[str, Optional[str]], written_keys: dict[str, str]
    ) -> tuple[Optional[str], list[str]]:
        """Find a baggage header the caller already set, and return its key and the members to keep.

        Members stay as raw text, so W3C properties survive. A member is dropped when this request
        owns its key (request-scoped keys, such as stale items from an earlier injection into a
        reused dict) or when the key is already written from the context.
        """
        existing_key = next((k for k in headers if isinstance(k, str) and k.lower() == _HTTP_HEADER_BAGGAGE), None)
        if existing_key is None or not headers[existing_key]:
            return existing_key, []
        members = []
        for member in str(headers[existing_key]).split(BAGGAGE_DELIMITER):
            member = member.strip()
            name, sep, _ = member.partition("=")
            key = urllib.parse.unquote(name.strip())
            if not sep or not key or key in extra_items or key in written_keys:
                continue
            members.append(member)
        return existing_key, members

    @staticmethod
    def _inject(
        span_context: Context, headers: dict[str, str], extra_items: Optional[dict[str, Optional[str]]] = None
    ) -> None:
        """Encode the context's baggage into the ``baggage`` header.

        ``extra_items`` apply to this request only and are never written to the (trace-shared)
        context. A ``None`` value drops that key from the header.

        With ``extra_items``, the header is built in this order, and the item and byte limits cut from
        the end: the non-``None`` extra items, then the context's items, then the members of a baggage
        header the caller already set. So the extra items survive truncation and win on a key
        collision, and the caller's members are kept instead of replaced.
        """
        # The merge iterates the trace-shared _baggage, which another thread can mutate, so it stays
        # inside the guard: baggage propagation is best-effort and must never fail the request.
        try:
            existing_key: Optional[str] = None
            caller_members: list[str] = []
            if extra_items:
                merged = {k: v for k, v in extra_items.items() if v is not None}
                merged.update((k, v) for k, v in span_context._baggage.items() if k not in extra_items)
                existing_key, caller_members = _BaggageHeader._caller_members(headers, extra_items, merged)
                baggage_items = merged.items()
            else:
                baggage_items = span_context._baggage.items()
            if not baggage_items and not caller_members:
                if existing_key is not None:
                    # Only request-scoped members were left in the caller's header.
                    del headers[existing_key]
                return

            if len(baggage_items) + len(caller_members) > DD_TRACE_BAGGAGE_MAX_ITEMS:
                log.warning("Baggage item limit exceeded, dropping excess items")
                # Record telemetry for baggage item count exceeding limit
                _BAGGAGE_TRUNCATED_ITEM_COUNT.add()

            encoded = itertools.chain(
                (
                    f"{_BaggageHeader._encode_key(key)}={_BaggageHeader._encode_value(value)}"
                    for key, value in baggage_items
                ),
                caller_members,
            )
            encoded_items: list[str] = []
            total_size = 0
            for item in itertools.islice(encoded, DD_TRACE_BAGGAGE_MAX_ITEMS):
                # +1 for comma if not first item. Encoded members are ASCII, caller members may not be.
                item_size = (len(item) if item.isascii() else len(item.encode("utf-8"))) + (1 if encoded_items else 0)
                if total_size + item_size > DD_TRACE_BAGGAGE_MAX_BYTES:
                    log.warning("Baggage header size exceeded, dropping excess items")
                    # Record telemetry for baggage header size exceeding limit
                    _BAGGAGE_TRUNCATED_BYTE_COUNT.add()
                    break  # stop adding items when size limit is reached
                encoded_items.append(item)
                total_size += item_size

            header_value = ",".join(encoded_items)
            if existing_key is not None and existing_key != _HTTP_HEADER_BAGGAGE:
                del headers[existing_key]
            headers[_HTTP_HEADER_BAGGAGE] = header_value

            # Record telemetry for successful baggage injection
            _record_http_telemetry("context_header_style.injected", _PROPAGATION_STYLE_BAGGAGE)

        except Exception:
            log.warning("Failed to encode and inject baggage header")

    @staticmethod
    def _record_malformed_and_return_empty() -> Context:
        """Record telemetry for malformed baggage header and return empty context."""
        _BAGGAGE_MALFORMED.add()
        return Context(baggage={})

    @staticmethod
    def _extract(headers: dict[str, str]) -> Context:
        header_value = _extract_header_value(_POSSIBLE_HTTP_BAGGAGE_HEADER, headers)

        if not header_value:
            return Context(baggage={})

        baggage_data: dict[str, str] = {}
        total_size = 0
        # One extra character ensures a partial final member exceeds the byte budget.
        splitted_header = header_value[: DD_TRACE_BAGGAGE_MAX_BYTES + 1].split(
            BAGGAGE_DELIMITER, DD_TRACE_BAGGAGE_MAX_ITEMS
        )
        for pair_index, key_value in enumerate(splitted_header):
            if pair_index >= DD_TRACE_BAGGAGE_MAX_ITEMS:
                log.warning(
                    "Baggage item limit exceeded (%d items), dropping excess items; retained %d items",
                    DD_TRACE_BAGGAGE_MAX_ITEMS,
                    len(baggage_data),
                )
                _BAGGAGE_TRUNCATED_ITEM_COUNT.add()
                break
            try:
                base_size_bytes = len(key_value) if key_value.isascii() else len(key_value.encode("utf-8"))
            except UnicodeEncodeError:
                return _BaggageHeader._record_malformed_and_return_empty()
            segment_bytes = base_size_bytes + (len(BAGGAGE_DELIMITER) if baggage_data else 0)
            if total_size + segment_bytes > DD_TRACE_BAGGAGE_MAX_BYTES:
                log.warning(
                    "Baggage header size exceeded, dropping excess items; "
                    "size would be at least %d bytes (limit: %d bytes, parsed: %d bytes)",
                    total_size + segment_bytes,
                    DD_TRACE_BAGGAGE_MAX_BYTES,
                    total_size,
                )
                _BAGGAGE_TRUNCATED_BYTE_COUNT.add()
                break
            if "=" not in key_value:
                return _BaggageHeader._record_malformed_and_return_empty()
            key, value = key_value.split("=", 1)
            key = urllib.parse.unquote(key.strip())
            value = urllib.parse.unquote(value.strip())
            if not key or not value:
                return _BaggageHeader._record_malformed_and_return_empty()
            baggage_data[key] = value
            total_size += segment_bytes

        return Context(baggage=baggage_data)


_PROP_STYLES = {
    PROPAGATION_STYLE_DATADOG: _DatadogMultiHeader,
    PROPAGATION_STYLE_B3_MULTI: _B3MultiHeader,
    PROPAGATION_STYLE_B3_SINGLE: _B3SingleHeader,
    _PROPAGATION_STYLE_W3C_TRACECONTEXT: _TraceContext,
    _PROPAGATION_STYLE_BAGGAGE: _BaggageHeader,
}


class HTTPPropagator:
    """A HTTP Propagator using HTTP headers as carrier. Injects and Extracts headers
    according to the propagation style set by ddtrace configurations.
    """

    @staticmethod
    def _get_sampled_injection_context(
        trace_info: Union[Context, Span], non_active_span: Optional[Span] = None
    ) -> Context:
        """Handle sampling decision and return context for header injection.

        If sampling_priority is already set, returns immediately. Otherwise, finds the
        appropriate span and triggers sampling before returning the injection context.
        """
        core_tracer = core.root.get_item("tracer")
        # Extract context for header injection (non_active_span takes precedence)
        injection_context = trace_info.context if isinstance(trace_info, Span) else trace_info

        # Find root span for sampling decisions
        if injection_context.sampling_priority is not None:
            return injection_context
        elif core_tracer is None:
            # This should never happen, tracer should be initialized before headers can be injected.
            log.error(
                "No tracer found and injection context %s has no sampling priority, skipping sampling",
                injection_context,
            )
            return injection_context

        sampling_span: Optional[Span] = None
        if non_active_span is not None:
            # Deprecated: non_active_span takes precedence
            sampling_span = non_active_span._local_root
        elif isinstance(trace_info, Span):
            # Use span's root for sampling
            sampling_span = trace_info._local_root
        elif (current_root := core_tracer.current_root_span()) and current_root.trace_id == trace_info.trace_id:
            # Get the local root span for the current trace (if it is active, otherwise we can't sample)
            sampling_span = current_root

        # Sample the local root span before injecting headers.
        if sampling_span:
            core_tracer.sample(sampling_span)
            log.debug("%s sampled before propagating trace: span_context=%s", sampling_span, injection_context)

        return injection_context

    @staticmethod
    def _extract_configured_contexts_avail(normalized_headers: dict[str, str]) -> tuple[list[Context], list[str]]:
        contexts = []
        styles_w_ctx = []
        if config._propagation_style_extract is not None:
            for prop_style in config._propagation_style_extract:
                # baggage is handled separately
                if prop_style == _PROPAGATION_STYLE_BAGGAGE:
                    continue
                propagator = _PROP_STYLES[prop_style]
                context = propagator._extract(normalized_headers)  # type: ignore
                if context:
                    _record_http_telemetry("context_header_style.extracted", prop_style)
                    contexts.append(context)
                    styles_w_ctx.append(prop_style)
        return contexts, styles_w_ctx

    @staticmethod
    def _context_to_span_link(context: Context, style: str, reason: str) -> Optional[SpanLink]:
        # encoding expects at least trace_id and span_id
        if context.span_id and context.trace_id:
            return SpanLink(
                context.trace_id,
                context.span_id,
                flags=1 if context.sampling_priority and context.sampling_priority > 0 else 0,
                tracestate=(
                    context._meta.get(W3C_TRACESTATE_KEY, "") if style == _PROPAGATION_STYLE_W3C_TRACECONTEXT else None
                ),
                attributes={
                    "reason": reason,
                    "context_headers": style,
                },
            )
        return None

    @staticmethod
    def _resolve_contexts(contexts, styles_w_ctx):
        primary_context = contexts[0]
        links = []

        for i, context in enumerate(contexts[1:], 1):
            style_w_ctx = styles_w_ctx[i]
            # encoding expects at least trace_id and span_id
            if context.trace_id and context.trace_id != primary_context.trace_id:
                link = HTTPPropagator._context_to_span_link(
                    context,
                    style_w_ctx,
                    "terminated_context",
                )
                if link:
                    links.append(link)
            # if trace_id matches and the propagation style is tracecontext
            # add the tracestate to the primary context
            elif style_w_ctx == _PROPAGATION_STYLE_W3C_TRACECONTEXT:
                # Preserve the validated W3C state. The traceparent carries flags
                # that cannot be reconstructed from Datadog headers, while the
                # extracted tracestate has already had its limits and ot= fields
                # validated by _TraceContext.
                traceparent = context._meta.get(W3C_TRACEPARENT_KEY)
                if traceparent:
                    primary_context._meta[W3C_TRACEPARENT_KEY] = traceparent
                tracestate = context._meta.get(W3C_TRACESTATE_KEY)
                if tracestate:
                    primary_context._meta[W3C_TRACESTATE_KEY] = tracestate
                if primary_context.trace_id == context.trace_id and primary_context.span_id != context.span_id:
                    dd_context = None
                    if PROPAGATION_STYLE_DATADOG in styles_w_ctx:
                        dd_context = contexts[styles_w_ctx.index(PROPAGATION_STYLE_DATADOG)]
                    if LAST_DD_PARENT_ID_KEY in context._meta:
                        # tracecontext headers contain a p value, ensure this value is sent to backend
                        primary_context._meta[LAST_DD_PARENT_ID_KEY] = context._meta[LAST_DD_PARENT_ID_KEY]
                    elif dd_context:
                        # if p value is not present in tracestate, use the parent id from the datadog headers
                        primary_context._meta[LAST_DD_PARENT_ID_KEY] = f"{dd_context.span_id:016x}"
                    # the span_id in tracecontext takes precedence over the first extracted propagation style
                    primary_context.span_id = context.span_id

        primary_context._span_links = links
        return primary_context

    @staticmethod
    def inject(context: Union[Context, Span], headers: dict[str, str]) -> None:
        """Inject Context attributes that have to be propagated as HTTP headers.

        Here is an example using `requests`::

            import requests

            from ddtrace.propagation.http import HTTPPropagator

            def parent_call():
                with tracer.start_span('parent_span') as span:
                    headers = {}
                    # Preferred: Pass span object to context argument
                    HTTPPropagator.inject(span, headers)
                    url = '<some RPC endpoint>'
                    r = requests.get(url, headers=headers)

                with tracer.start_span('child_span2') as span:
                    headers = {}
                    # Alternative: Pass context, but ensure sampling_priority is set
                    tracer.sample(span)
                    HTTPPropagator.inject(span.context, headers)
                    url = '<some RPC endpoint>'
                    r = requests.get(url, headers=headers)

        :param Union[Span, Context] context: Pass a Span object (preferred) or Context object.
            Span objects automatically trigger sampling decisions. Context objects should have
            sampling_priority set to avoid inconsistent downstream sampling.
        :param dict headers: HTTP headers to extend with tracing attributes.
        """
        # Cannot rename context parameter due to backwards compatibility
        # Handle sampling and get context for header injection
        span_context = HTTPPropagator._get_sampled_injection_context(context, None)
        # Log a warning if we cannot determine a sampling decision before injecting headers.
        if span_context.span_id and span_context.trace_id and span_context.sampling_priority is None:
            log.debug(
                "Sampling decision not available. Downstream spans will not inherit a sampling priority: "
                "args=(context=%s, ...) detected span context=%s",
                context,
                span_context,
            )

        # Listeners add request-scoped baggage items here rather than mutating span_context.
        extra_baggage: dict[str, Optional[str]] = {}
        core.dispatch("http.span_inject", (span_context, headers, extra_baggage))
        if not config._propagation_style_inject:
            return

        # baggage should be injected regardless of existing span or trace id
        if _PROPAGATION_STYLE_BAGGAGE in config._propagation_style_inject:
            _BaggageHeader._inject(span_context, headers, extra_baggage)

        # Not a valid context to propagate
        if span_context.trace_id is None or span_context.span_id is None:
            log.debug("tried to inject invalid context %r", span_context)
            return

        if config._propagation_http_baggage_enabled is True and span_context._baggage is not None:
            for key in span_context._baggage:
                headers[_HTTP_BAGGAGE_PREFIX + key] = span_context._baggage[key]

        if PROPAGATION_STYLE_DATADOG in config._propagation_style_inject:
            _DatadogMultiHeader._inject(span_context, headers)
        if PROPAGATION_STYLE_B3_MULTI in config._propagation_style_inject:
            _B3MultiHeader._inject(span_context, headers)
        if PROPAGATION_STYLE_B3_SINGLE in config._propagation_style_inject:
            _B3SingleHeader._inject(span_context, headers)
        if _PROPAGATION_STYLE_W3C_TRACECONTEXT in config._propagation_style_inject:
            _TraceContext._inject(span_context, headers)

    @staticmethod
    def extract(headers):
        """Extract a Context from HTTP headers into a new Context.
        For tracecontext propagation we extract tracestate headers for
        propagation even if another propagation style is specified before tracecontext,
        so as to always propagate other vendor's tracestate values by default.
        This is skipped if the tracer is configured to take the first style it matches.

        Here is an example from a web endpoint::

            from ddtrace.propagation.http import HTTPPropagator

            def my_controller(url, headers):
                context = HTTPPropagator.extract(headers)
                if context:
                    tracer.context_provider.activate(context)

                with tracer.trace('my_controller') as span:
                    span.set_tag('http.url', url)

        :param dict headers: HTTP headers to extract tracing attributes.
        :return: New `Context` with propagated attributes.
        """
        if not headers or not config._propagation_style_extract:
            return Context()
        try:
            http_baggage_enabled = config._propagation_http_baggage_enabled is True
            normalized_headers = _normalize_relevant_headers(headers, http_baggage_enabled)
            if normalized_headers is None:
                if not config._propagation_extract_first:
                    return Context()
                normalized_headers = {}

            context: Optional[Context] = None
            style = ""
            # tracer configured to extract first only
            if config._propagation_extract_first:
                # loop through the extract propagation styles specified in order, return whatever context we get first
                for prop_style in config._propagation_style_extract:
                    propagator = _PROP_STYLES[prop_style]
                    context = propagator._extract(normalized_headers)
                    style = prop_style
                    if context:
                        _record_http_telemetry("context_header_style.extracted", prop_style)
                    if http_baggage_enabled:
                        _attach_baggage_to_context(normalized_headers, context)
                    break

            # loop through all extract propagation styles
            else:
                contexts, styles_w_ctx = HTTPPropagator._extract_configured_contexts_avail(normalized_headers)
                # check that styles_w_ctx is not empty
                if styles_w_ctx:
                    style = styles_w_ctx[0]

                if contexts:
                    context = HTTPPropagator._resolve_contexts(contexts, styles_w_ctx)
                    if http_baggage_enabled:
                        _attach_baggage_to_context(normalized_headers, context)

            # baggage headers are handled separately from the other propagation styles
            if _PROPAGATION_STYLE_BAGGAGE in config._propagation_style_extract and (
                _HTTP_HEADER_BAGGAGE in normalized_headers or _WSGI_HTTP_HEADER_BAGGAGE in normalized_headers
            ):
                baggage_context = _BaggageHeader._extract(normalized_headers)
                if baggage_context._baggage != {}:
                    # Record telemetry for successful baggage extraction
                    _record_http_telemetry("context_header_style.extracted", _PROPAGATION_STYLE_BAGGAGE)
                    if context:
                        context._baggage = baggage_context.get_all_baggage_items()
                    else:
                        context = baggage_context

                    if config._baggage_tag_keys:
                        raw_keys = [k.strip() for k in config._baggage_tag_keys if k.strip()]
                        # wildcard: tag all baggage keys
                        if "*" in raw_keys:
                            tag_keys = baggage_context.get_all_baggage_items().keys()
                        else:
                            tag_keys = raw_keys

                        for stripped_key in tag_keys:
                            if (value := baggage_context.get_baggage_item(stripped_key)) is not None:
                                prefixed_key = BAGGAGE_TAG_PREFIX + stripped_key
                                if prefixed_key not in context._meta:
                                    context._meta[prefixed_key] = value

            if context is None and not config._propagation_extract_first:
                context = Context()

            if config._propagation_behavior_extract == _PROPAGATION_BEHAVIOR_RESTART:
                link = HTTPPropagator._context_to_span_link(context, style, "propagation_behavior_extract")
                context = Context(baggage=context.get_all_baggage_items(), span_links=[link] if link else [])

            return context

        except Exception:
            log.debug("error while extracting context propagation headers", exc_info=True)
        return Context()
