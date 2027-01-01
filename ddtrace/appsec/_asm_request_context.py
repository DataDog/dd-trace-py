from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Mapping
import contextlib
import json
import math
import re
from time import monotonic as _monotonic
from types import TracebackType
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Literal
from typing import Optional
from typing import Protocol
from typing import Union
from urllib import parse

from ddtrace.appsec._constants import API_SECURITY
from ddtrace.appsec._constants import APPSEC
from ddtrace.appsec._constants import EXPLOIT_PREVENTION
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._metrics import UNKNOWN_VERSION
from ddtrace.appsec._metrics import report_rasp_skipped
from ddtrace.appsec._metrics import report_waf_run_error
from ddtrace.appsec._metrics import report_waf_truncation
from ddtrace.appsec._metrics import set_waf_request_metrics
from ddtrace.appsec._utils import Block_config
from ddtrace.appsec._utils import Telemetry_result
from ddtrace.appsec._utils import is_parsable_response
from ddtrace.appsec._waf_headers import normalize_waf_headers
from ddtrace.contrib.internal.trace_utils_base import _normalize_tag_name
from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal import span_bus
from ddtrace.internal import telemetry
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.constants import Constant_Class
from ddtrace.internal.core.events import Event
from ddtrace.internal.inferred_spans import is_inferred_span
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.security._context import _ASM_CONTEXT
from ddtrace.internal.security._context import get_entry_span as get_entry_span
from ddtrace.internal.security._taint_sources import iast_suppress_context
from ddtrace.internal.security.stack_traces import flush_stack_traces
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE


if TYPE_CHECKING:
    # Avoid eagerly loading libddwaf at startup when AppSec is disabled.
    from ddtrace.appsec._ddwaf import DDWaf_info
    from ddtrace.appsec._ddwaf import DDWaf_result
    from ddtrace.appsec._ddwaf import WafEvent

logger = ddlogger.get_logger(__name__)


class WafCallable(Protocol):
    def __call__(
        self,
        custom_data: Optional[dict[str, Any]] = None,
        crop_trace: Optional[str] = None,
        rule_type: Optional[str] = None,
        force_sent: bool = False,
    ) -> Optional["DDWaf_result"]: ...


class WARNING_TAGS(metaclass=Constant_Class):
    ASM_ENV_NO_SPAN = "asm_context::ASM_Environment::no_span"
    SET_BLOCKED_NO_ASM_CONTEXT = "asm_context::set_blocked::no_active_context"
    SET_WAF_INFO_NO_ASM_CONTEXT = "asm_context::set_waf_info::no_active_context"
    CALL_WAF_CALLBACK_NOT_SET = "asm_context::call_waf_callback::not_set"
    BLOCK_REQUEST_NOT_CALLABLE = "asm_context::block_request::not_callable"
    GET_DATA_SENT_NO_ASM_CONTEXT = "asm_context::get_data_sent::no_active_context"
    STORE_WAF_RESULTS_NO_ASM_CONTEXT = "asm_context::store_waf_results_data::no_active_context"


# limit warnings to one per day per process
for _, tag in WARNING_TAGS:
    ddlogger.set_tag_rate_limit(tag, ddlogger.DAY)

log_extra = {"product": "appsec", "stack_limit": 4, "exec_limit": 4}


# Stopgap module for providing ASM context for the blocking features wrapping some contextvars.


_WAF_ADDRESSES: Literal["waf_addresses"] = "waf_addresses"
_ADDRESS_KEYS: dict[str, str] = {address: key for key, address in SPAN_DATA_NAMES}
_HEADER_ADDRESSES: tuple[str, ...] = (
    SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES,
    SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES,
)
_ENTRY_SPAN_REPORT: Literal["_dd.appsec.entry_span_report"] = "_dd.appsec.entry_span_report"
_entry_span_report_lock = forksafe.Lock()
_TELEMETRY: Literal["telemetry"] = "telemetry"
API_SEC_CALLBACK: Optional[Callable[["ASM_Environment"], None]] = None
API_SEC_MAY_COLLECT: Optional[Callable[["ASM_Environment"], Optional[bool]]] = None


def report_error_on_entry_span(error: str, message: str) -> None:
    entry_span = get_entry_span()
    if not entry_span:
        return
    entry_span._set_attribute(APPSEC.ERROR_TYPE, error)
    entry_span._set_attribute(APPSEC.ERROR_MESSAGE, message)


class _TimeBudget:
    """Shared cumulative time budget (in milliseconds) for a single request.

    Intentionally lock-free: a rare lost update between context-propagated threads only drops one
    call's elapsed time on a soft cap, whereas a per-request lock adds contention and fork-safety
    overhead on the hot path.
    """

    __slots__ = ("_limit_ms", "_elapsed_ms")

    def __init__(self, limit_ms: float) -> None:
        self._limit_ms = limit_ms
        self._elapsed_ms = 0.0

    @property
    def exhausted(self) -> bool:
        return (self._limit_ms - self._elapsed_ms) < 0.001

    @contextlib.contextmanager
    def acquire(self, per_call_ms: float) -> Generator[Optional[float], None, None]:
        remaining_ms = self._limit_ms - self._elapsed_ms
        if remaining_ms < 0.001:
            yield None
            return
        timeout_ms = (
            min(per_call_ms, remaining_ms) if math.isfinite(per_call_ms) and per_call_ms >= 0.0 else remaining_ms
        )
        start = _monotonic()
        try:
            yield timeout_ms
        finally:
            elapsed_ms = (_monotonic() - start) * 1000.0
            if elapsed_ms > 0.0:
                self._elapsed_ms += elapsed_ms


class EntrySpanReport:
    """What all the requests with the same entry span report on it."""

    __slots__ = ("triggers", "event_owners")

    def __init__(self) -> None:
        self.triggers: list[WafEvent] = []
        self.event_owners: dict[str, int] = {}


def get_entry_span_report(entry_span: SpanData) -> EntrySpanReport:
    report: Optional[EntrySpanReport] = entry_span._get_ctx_item(_ENTRY_SPAN_REPORT)
    if report is None:
        with _entry_span_report_lock:
            report = entry_span._get_ctx_item(_ENTRY_SPAN_REPORT)
            if report is None:
                report = EntrySpanReport()
                entry_span._set_ctx_item(_ENTRY_SPAN_REPORT, report)
    return report


class ASM_Environment:
    """
    an object of this class contains all asm data (waf and telemetry)
    for a single request. It is bound to a single asm request context.
    It is contained into a ContextVar.
    """

    def __init__(
        self,
        waf_callable: Optional[WafCallable],
        span: Optional[SpanData] = None,
        rc_products: str = "",
        request: Optional[dict[str, Any]] = None,
        outer: Optional["ASM_Environment"] = None,
    ) -> None:
        self.root = not in_asm_context()
        if self.root:
            core.add_suppress_exception(BlockingException)
        # add several layers of fallbacks to get a span, but normal span should be the first or the second one
        context_span = span or span_bus.get_root_span()
        if context_span is None:
            logger.warning(WARNING_TAGS.ASM_ENV_NO_SPAN, extra=log_extra, stack_info=True)
            raise TypeError("ASM_Environment requires a span")
        self.span: SpanData = context_span
        self.entry_span: SpanData = self.span._service_entry_span
        if self.span.name.endswith(".request"):
            self.framework = self.span.name[:-8]
        else:
            self.framework = self.span.name
        self.framework = self.framework.lower().replace(" ", "_")
        self.waf_info: Optional[Callable[[], DDWaf_info]] = None
        self.waf_addresses: dict[str, Any] = {}
        self.waf_callable: Optional[WafCallable] = waf_callable
        self.block_callable: Optional[Callable[[], None]] = None
        self.telemetry: Telemetry_result = Telemetry_result()
        self.addresses_sent: set[str] = set()
        self.has_mounted_application: bool = False
        self.request: Optional[dict[str, Any]] = request
        self.outer: Optional[ASM_Environment] = outer
        self.waf_triggers: list[WafEvent] = []
        self.report: EntrySpanReport = get_entry_span_report(self.entry_span)
        self.blocked: Optional[Block_config] = None
        self.finalized: bool = False
        self.api_security_reported: int = 0
        self.rc_products: str = rc_products
        self.downstream_requests: int = 0
        # Idempotency flag for ``_dd.appsec.normalized_route`` — Django's sync path dispatches twice.
        self.normalized_route_emitted: bool = False
        self.response_body_chunks: Optional[bytearray] = None
        self.response_body_size: int = 0
        self.api_security_turned_away: bool = False
        self.rasp_budget: Optional[_TimeBudget] = (
            _TimeBudget(asm_config._rasp_timeout)
            if waf_callable is not None and asm_config._ep_enabled and asm_config._rasp_timeout > 0
            else None
        )
        # (statement, dialect) of the SQL injection checks that found nothing since the last request data, newest first.
        # None while request data is evaluated.
        self.sqli_no_match: Optional[list[tuple[str, str]]] = (
            [] if waf_callable is not None and asm_config._ep_enabled else None
        )
        self.sqli_skips: int = 0

    def claim_event(self, event: str) -> bool:
        """Make this request report this kind of event, unless another one with the same entry span already does."""
        span_id = self.span.span_id
        return self.report.event_owners.setdefault(event, span_id) == span_id


def _get_asm_context() -> Optional[ASM_Environment]:
    return core.find_item(_ASM_CONTEXT)  # type: ignore[no-any-return]


def get_active_asm_context() -> Optional[ASM_Environment]:
    env = _get_asm_context()
    if env is None or env.finalized:
        extra = {"product": "appsec", "stack_limit": 4}
        logger.debug("asm_context::get_value::no_active_context", extra=extra, stack_info=True)
        return None
    return env


def in_asm_context() -> bool:
    return core.find_item(_ASM_CONTEXT) is not None


def is_blocked() -> bool:
    env = _get_asm_context()
    if env is None:
        return False
    return env.blocked is not None


def get_blocked() -> Optional[Block_config]:
    env = _get_asm_context()
    if env is None:
        return None
    return env.blocked or None


KNUTH_FACTOR: int = 11400714819323199488
UINT64_MAX: int = (1 << 64) - 1


class DownstreamRequests:
    counter: int = 0
    sampling_rate: int = int(asm_config._dr_sample_rate * UINT64_MAX)


def should_analyze_body_response(env: ASM_Environment) -> bool:
    """Check if we should analyze body for API10."""
    DownstreamRequests.counter += 1
    return (
        env.downstream_requests < asm_config._dr_body_limit_per_request
        and (DownstreamRequests.counter * KNUTH_FACTOR) % UINT64_MAX <= DownstreamRequests.sampling_rate
    )


# An outgoing request's SSRF_REQ and SSRF_RES calls share one subcontext, held on the request's core
# context and resolved through find_item from the contexts underneath it. The layer that opened the
# nearest holder is recorded next to it, so a transport can tell whether it runs for the client
# above it or for a separate request started from that client's hooks.

_RASP_SUBCONTEXT = "asm::rasp_subcontext"
_RASP_SUBCONTEXT_LAYER = "asm::rasp_subcontext_layer"


class SsrfLayer:
    """Names of the instrumented HTTP clients and transports, for open_rasp_subcontext_scope."""

    AIOHTTP = "aiohttp"
    HTTP_CLIENT = "http.client"
    HTTPX = "httpx"
    REQUESTS = "requests"
    URLLIB = "urllib"
    URLLIB3 = "urllib3"
    WEBBROWSER = "webbrowser"


_SSRF_RULE_TYPES = frozenset(
    (
        EXPLOIT_PREVENTION.TYPE.SSRF,
        EXPLOIT_PREVENTION.TYPE.SSRF_REQ,
        EXPLOIT_PREVENTION.TYPE.SSRF_RES,
    )
)


class _RaspSubcontextHolder:
    __slots__ = ("subctx",)

    def __init__(self) -> None:
        self.subctx: Optional[Any] = None


def open_rasp_subcontext_scope(layer: str, *, inherit_from: Collection[str]) -> None:
    """Set up the SSRF subcontext of the outgoing request handled by the current core context.

    Call it from a per-outgoing-request core context. layer names the instrumented client or
    transport. The enclosing holder is reused only when the nearest enclosing layer is in
    inherit_from, i.e. a layer that drives this one for the same request (urllib3 under requests).
    Any other enclosing layer means the request was started from that layer's hooks or auth flow,
    and it gets its own subcontext so libddwaf reports its matches independently.
    """
    inherit = core.find_item(_RASP_SUBCONTEXT_LAYER) in inherit_from
    core.set_item(_RASP_SUBCONTEXT_LAYER, layer)
    if inherit and core.find_item(_RASP_SUBCONTEXT) is not None:
        return
    core.set_item(_RASP_SUBCONTEXT, _RaspSubcontextHolder())


def get_sqli_no_match() -> Optional[list[tuple[str, str]]]:
    env = _get_asm_context()
    return env.sqli_no_match if env is not None else None


def suspend_sqli_no_match() -> None:
    """Skip no SQL injection check while request data is evaluated: a check then waits for the new data."""
    env = _get_asm_context()
    if env is not None:
        env.sqli_no_match = None


def reset_sqli_no_match() -> None:
    """Forget the SQL injection checks that found nothing, as new request data can change their result.

    The list is replaced rather than cleared, so that a check that started before keeps its result in the old one.
    """
    env = _get_asm_context()
    if env is not None:
        env.sqli_no_match = [] if asm_config._ep_enabled else None


def count_sqli_skip() -> None:
    env = _get_asm_context()
    if env is not None:
        env.sqli_skips += 1


def get_rasp_budget() -> Optional[_TimeBudget]:
    """Return the active request's shared RASP time budget, if enabled."""
    env = _get_asm_context()
    return env.rasp_budget if env is not None else None


def get_or_create_rasp_subcontext(ddwaf: Any, ctx: Any, rule_type: Optional[str]) -> Optional[Any]:
    """Return the subcontext to use for a RASP WAF call.

    SSRF calls reuse the subcontext stored on the owning scope (created lazily on first use);
    other RASP types (LFI/CMDI/SHI/SQLI) get a fresh subcontext per call. Returns None when no
    subcontext could be created, in which case the caller bypasses the RASP check.
    """
    if rule_type in _SSRF_RULE_TYPES:
        holder = core.find_item(_RASP_SUBCONTEXT)
        if holder is not None:
            if holder.subctx is None:
                holder.subctx = ddwaf.new_subcontext(ctx)
                if holder.subctx is None:
                    logger.debug("DDWaf.new_subcontext: failure to create the subcontext.")
            return holder.subctx
    subctx = ddwaf.new_subcontext(ctx)
    if subctx is None:
        logger.debug("DDWaf.new_subcontext: failure to create the subcontext.")
    return subctx


def get_framework() -> str:
    env = _get_asm_context()
    if env is None:
        return ""
    return env.framework


_QVALUE = re.compile(r"[01](?:\.[0-9]*)?")
_ACCEPT_MEDIA_RANGES = frozenset(("text/html", "text/*", "application/json", "application/*"))


def _split_unquoted(value: str, sep: str) -> list[str]:
    """Split *value* on *sep*, ignoring separators inside double-quoted strings."""
    if '"' not in value:
        return value.split(sep)
    parts: list[str] = []
    start = 0
    in_quotes = False
    escaped = False
    for idx, ch in enumerate(value):
        if escaped:
            escaped = False
        elif in_quotes:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
        elif ch == '"':
            in_quotes = True
        elif ch == sep:
            parts.append(value[start:idx])
            start = idx + 1
    parts.append(value[start:])
    return parts


def _use_html(headers: Mapping[str, Union[str, list[str]]]) -> bool:
    """decide if the response should be html or json.

    Add support for quality values in the Accept header.
    """
    ctype = headers.get("Accept", headers.get("accept", ""))
    if isinstance(ctype, list):
        ctype = ", ".join(ctype)
    if not ctype:
        return False
    html_score = 0.0
    json_score = 0.0
    ctypes = _split_unquoted(ctype, ",")
    for ct in ctypes:
        if len(ct) > 128:
            # ignore long (and probably malicious) headers to avoid performances issues
            continue
        # The weight may follow other media type parameters, with optional whitespace around ";"
        media_range, sep, rest = ct.partition(";")
        # Media types are case-insensitive (RFC 9110).
        media_range = media_range.strip().lower()
        if media_range not in _ACCEPT_MEDIA_RANGES:
            continue
        weight: Optional[float] = None
        if sep:
            for param in _split_unquoted(rest, ";"):
                name, _, value = param.partition("=")
                if name.strip().lower() == "q":
                    value = value.strip()
                    if _QVALUE.fullmatch(value):
                        weight = min(1.0, float(value))
                        break
        if media_range == "text/html":
            html_score = max(html_score, 1.0 if weight is None else weight)
        elif media_range == "text/*":
            html_score = max(html_score, 0.2 if weight is None else weight)
        elif media_range == "application/json":
            json_score = max(json_score, 1.0 if weight is None else weight)
        elif media_range == "application/*":
            json_score = max(json_score, 0.2 if weight is None else weight)
    return html_score > json_score


def _ctype_from_headers(block_config: Block_config) -> None:
    """compute MIME type of the blocked response and store it in the block config"""
    headers = get_headers()
    if headers is None:
        return
    if (block_config.type == "auto" and _use_html(headers)) or block_config.type == "html":
        block_config.content_type = "text/html"


def set_blocked(blocked: Block_config) -> None:
    env = _get_asm_context()
    if env is None:
        logger.warning(WARNING_TAGS.SET_BLOCKED_NO_ASM_CONTEXT, extra=log_extra, stack_info=True)
        return
    _ctype_from_headers(blocked)
    env.blocked = blocked


def set_blocked_dict(block: Union[dict[str, Any], Block_config, None]) -> None:
    if isinstance(block, dict):
        blocked = Block_config(**block)
    elif block is None:
        blocked = Block_config()
    else:
        blocked = block
    set_blocked(blocked)


def update_span_metrics(span: SpanData, name: str, value: Union[float, int]) -> None:
    span._set_attribute(name, value + (span._get_numeric_attribute(name) or 0.0))


def flush_waf_triggers(env: ASM_Environment) -> None:
    entry_span = env.entry_span
    if env.waf_triggers:
        report_list = env.report.triggers
        report_list.extend(env.waf_triggers)
        if asm_config._use_metastruct_for_triggers:
            entry_span._set_struct_tag(APPSEC.STRUCT, {"triggers": report_list})
        else:
            entry_span._set_attribute(APPSEC.JSON, json.dumps({"triggers": report_list}, separators=(",", ":")))

        parent: Optional[SpanData] = entry_span._parent
        if parent is not None and is_inferred_span(parent):
            if asm_config._use_metastruct_for_triggers:
                parent._set_struct_tag(APPSEC.STRUCT, {"triggers": report_list})
            else:
                parent._set_attribute(APPSEC.JSON, json.dumps({"triggers": report_list}, separators=(",", ":")))

        env.waf_triggers = []
    telemetry_results: Telemetry_result = env.telemetry

    entry_span._set_attribute(APPSEC.WAF_VERSION, asm_config._ddwaf_version)
    if env.downstream_requests:
        update_span_metrics(entry_span, APPSEC.DOWNSTREAM_REQUESTS, env.downstream_requests)
    tags = (
        ("event_rules_version", telemetry_results.version or UNKNOWN_VERSION),
        ("waf_version", asm_config._ddwaf_version),
    )
    if telemetry_results.total_duration:
        update_span_metrics(entry_span, APPSEC.WAF_DURATION, telemetry_results.duration)
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "waf.duration", telemetry_results.duration, tags=tags
        )
        telemetry_results.duration = 0.0
        update_span_metrics(entry_span, APPSEC.WAF_DURATION_EXT, telemetry_results.total_duration)
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "waf.duration_ext", telemetry_results.total_duration, tags=tags
        )
        telemetry_results.total_duration = 0.0
    if telemetry_results.timeout:
        update_span_metrics(entry_span, APPSEC.WAF_TIMEOUTS, telemetry_results.timeout)
    rasp_timeouts = sum(telemetry_results.rasp.timeout.values())
    if rasp_timeouts:
        update_span_metrics(entry_span, APPSEC.RASP_TIMEOUTS, rasp_timeouts)
    if telemetry_results.rasp.sum_eval:
        update_span_metrics(entry_span, APPSEC.RASP_DURATION, telemetry_results.rasp.duration)
        update_span_metrics(entry_span, APPSEC.RASP_DURATION_EXT, telemetry_results.rasp.total_duration)
        update_span_metrics(entry_span, APPSEC.RASP_RULE_EVAL, telemetry_results.rasp.sum_eval)
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "rasp.duration", telemetry_results.rasp.duration, tags=tags
        )
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "rasp.duration_ext", telemetry_results.rasp.total_duration, tags=tags
        )
    if telemetry_results.truncation.string_length:
        entry_span._set_attribute(APPSEC.TRUNCATION_STRING_LENGTH, max(telemetry_results.truncation.string_length))
    if telemetry_results.truncation.container_size:
        entry_span._set_attribute(APPSEC.TRUNCATION_CONTAINER_SIZE, max(telemetry_results.truncation.container_size))
    if telemetry_results.truncation.container_depth:
        entry_span._set_attribute(APPSEC.TRUNCATION_CONTAINER_DEPTH, max(telemetry_results.truncation.container_depth))


def finalize_asm_env(env: ASM_Environment) -> None:
    if env.finalized:
        return
    env.finalized = True
    if API_SEC_CALLBACK is not None and env.outer is None:
        API_SEC_CALLBACK(env)
    if env.response_body_chunks is not None:
        env.waf_addresses.pop(SPAN_DATA_NAMES.RESPONSE_BODY, None)
        env.response_body_chunks = None
    flush_waf_triggers(env)
    set_waf_request_metrics(env.telemetry)
    if env.sqli_skips:
        report_rasp_skipped(EXPLOIT_PREVENTION.TYPE.SQLI, reason="duplicate", count=env.sqli_skips)
    entry_span = env.entry_span
    if entry_span:
        try:
            flush_stack_traces(entry_span)
        except Exception:
            logger.debug("asm_context::finalize_asm_env::flush_stack_traces", extra=log_extra, exc_info=True)
        if env.waf_info:
            info = env.waf_info()
            try:
                if info.errors:
                    entry_span._set_attribute(APPSEC.EVENT_RULE_ERRORS, info.errors)
                    extra = {"product": "appsec", "more_info": info.errors, "stack_limit": 4}
                    logger.debug("asm_context::finalize_asm_env::waf_errors", extra=extra, stack_info=True)
                entry_span._set_attribute(APPSEC.EVENT_RULE_VERSION, info.version)
                entry_span._set_attribute(APPSEC.EVENT_RULE_LOADED, info.loaded)
                entry_span._set_attribute(APPSEC.EVENT_RULE_ERROR_COUNT, info.failed)
            except Exception:
                logger.debug("asm_context::finalize_asm_env::exception", extra=log_extra, exc_info=True)
        if asm_config._rc_client_id is not None:
            entry_span._set_attribute(APPSEC.RC_CLIENT_ID, asm_config._rc_client_id)
        waf_adresses = env.waf_addresses if env.outer is None else {}
        req_headers = waf_adresses.get(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES, {})
        if req_headers:
            _set_headers(entry_span, req_headers, kind="request")
        res_headers = waf_adresses.get(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES, {})
        if res_headers:
            _set_headers(entry_span, res_headers, kind="response")
        if env.rc_products:
            entry_span._set_attribute(APPSEC.RC_PRODUCTS, env.rc_products)

    # Manually clear reference cycles to simplify the work for the GC
    env.block_callable = None
    env.waf_callable = None
    env.request = None
    env.outer = None
    core.discard_local_item(_ASM_CONTEXT)


def set_headers_response(headers: Any) -> None:
    if headers is not None:
        set_waf_address(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES, headers)


def set_body_response(body_response: Any) -> None:
    # local import to avoid circular import
    from ddtrace.appsec._utils import parse_response_body

    env = _get_asm_context()
    if env is None:
        extra = {"product": "appsec", "more_info": "::set_body_response", "stack_limit": 4}
        logger.debug("asm_context::set_body_response::no_active_context", extra=extra, stack_info=True)
        return

    set_waf_address(
        SPAN_DATA_NAMES.RESPONSE_BODY,
        lambda: parse_response_body(
            body_response,
            env.waf_addresses.get(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES, None),
        ),
    )


def _clear_sent_if_changed(env: ASM_Environment, address: str, previous: Any) -> None:
    """Forget that the WAF received an address if its value changed, so that the next call sends it again."""
    key = _ADDRESS_KEYS.get(address, "")
    if previous is None or key not in env.addresses_sent:
        return
    with iast_disabled_taint_sources():
        current = env.waf_addresses[address]
        if address in _HEADER_ADDRESSES:
            previous, current = normalize_waf_headers(previous), normalize_waf_headers(current)
        if previous != current:
            env.addresses_sent.discard(key)


def set_waf_address(address: str, value: Any) -> None:
    env = _get_asm_context()
    if env is None:
        extra = {"product": "appsec", "more_info": f"::{address}", "stack_limit": 4}
        logger.debug("asm_context::set_waf_address::no_active_context", extra=extra, stack_info=True)
        return
    previous = env.waf_addresses.get(address)
    if address == SPAN_DATA_NAMES.REQUEST_URI_RAW:
        parse_address = parse.urlparse(value)
        no_scheme = parse.ParseResult("", "", *parse_address[2:])
        env.waf_addresses[address] = parse.urlunparse(no_scheme)
    else:
        env.waf_addresses[address] = value
    if env.has_mounted_application:
        _clear_sent_if_changed(env, address, previous)
    if address in (SPAN_DATA_NAMES.REQUEST_HTTP_IP, SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES_CASE):
        core.set_item(address, value)


def report_truncated_request_body(size: int, limit: int) -> None:
    """Record that a request body was not analyzed: the bytes received or announced so far are over the limit."""
    env = get_active_asm_context()
    if env is None or env.outer is not None:
        return
    env.entry_span._set_attribute(APPSEC.TRUNCATED_REQUEST_BODY, size)
    env.entry_span._set_attribute(APPSEC.TRUNCATED_LIMIT, limit)


def get_waf_address(address: str, default: Any = None) -> Any:
    env = get_active_asm_context()
    if env is None:
        return default
    return env.waf_addresses.get(address, default)


def set_waf_info(info: Callable[[], "DDWaf_info"]) -> None:
    env = _get_asm_context()
    if env is None:
        logger.warning(WARNING_TAGS.SET_WAF_INFO_NO_ASM_CONTEXT, extra=log_extra, stack_info=True)
        return
    env.waf_info = info


def call_waf_callback(
    custom_data: Optional[dict[str, Any]] = None,
    crop_trace: Optional[str] = None,
    rule_type: Optional[str] = None,
    force_sent: bool = False,
) -> Optional["DDWaf_result"]:
    if not asm_config._asm_enabled:
        return None
    env = get_active_asm_context()
    if env is not None and env.waf_callable is not None:
        return env.waf_callable(custom_data, crop_trace, rule_type, force_sent)

    if rule_type is None:
        logger.warning(WARNING_TAGS.CALL_WAF_CALLBACK_NOT_SET, extra=log_extra, stack_info=True)
        report_error_on_entry_span("appsec::instrumentation::diagnostic", WARNING_TAGS.CALL_WAF_CALLBACK_NOT_SET)
    else:
        # RASP calls out of context are benign (e.g. outbound request with no active request)
        logger.debug(WARNING_TAGS.CALL_WAF_CALLBACK_NOT_SET, extra=log_extra, stack_info=True)
    return None


def call_waf_callback_no_instrumentation() -> None:
    """call the waf once if it was not already called"""
    if asm_config._asm_enabled:
        env = _get_asm_context()
        if env and not env.telemetry.triggered:
            waf_callable = env.waf_callable
            if waf_callable:
                waf_callable()


def set_ip(ip: Optional[str]) -> None:
    if ip is not None:
        set_waf_address(SPAN_DATA_NAMES.REQUEST_HTTP_IP, ip)


def get_ip() -> Optional[str]:
    return get_waf_address(SPAN_DATA_NAMES.REQUEST_HTTP_IP)  # type: ignore[no-any-return]


# Note: get/set headers use Any since we just carry the headers here without changing or using them
# and different frameworks use different types that we don't want to force it into a Mapping at the
# early point set_headers is usually called


def set_headers(headers: Mapping[str, str]) -> None:
    if headers is not None:
        set_waf_address(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES, headers)


def get_headers() -> Optional[Mapping[str, str]]:
    return get_waf_address(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES, {})  # type: ignore[no-any-return]


def set_headers_case_sensitive(case_sensitive: bool) -> None:
    set_waf_address(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES_CASE, case_sensitive)


def get_headers_case_sensitive() -> bool:
    return get_waf_address(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES_CASE, False)  # type: ignore[no-any-return]


def set_block_request_callable(block_callable: Optional[Callable[[], None]]) -> None:
    """
    Sets a callable that could be use to do a best-effort to block the request. If
    the callable need any params, like headers, they should be curried with
    functools.partial.
    """
    if asm_config._asm_enabled and block_callable:
        env = get_active_asm_context()
        if env is not None:
            env.block_callable = block_callable


def block_request() -> None:
    """
    Calls or returns the stored block request callable, if set.
    """
    env = get_active_asm_context()
    if env is not None and env.block_callable is not None:
        env.block_callable()
    else:
        logger.warning(WARNING_TAGS.BLOCK_REQUEST_NOT_CALLABLE, extra=log_extra, stack_info=True)


def get_data_sent() -> set[str]:
    env = _get_asm_context()
    if env is None:
        logger.warning(WARNING_TAGS.GET_DATA_SENT_NO_ASM_CONTEXT, extra=log_extra, stack_info=True)
        return set()
    return env.addresses_sent


def asm_request_context_set(
    remote_ip: Optional[str] = None,
    headers: Any = None,
    headers_case_sensitive: bool = False,
    block_request_callable: Optional[Callable[[], None]] = None,
) -> None:
    set_ip(remote_ip)
    set_headers(headers)
    set_headers_case_sensitive(headers_case_sensitive)
    set_block_request_callable(block_request_callable)


def set_waf_telemetry_results(
    rules_version: str,
    is_blocked: bool,
    waf_results: "DDWaf_result",
    rule_type: Optional[str],
    is_sampled: bool,
) -> None:
    env = _get_asm_context()
    if env is None:
        return
    result: Telemetry_result = env.telemetry
    is_triggered = bool(waf_results.data)

    result.rate_limited |= is_sampled
    if waf_results.return_code < 0:
        if result.error:
            result.error = max(result.error, waf_results.return_code)
        else:
            result.error = waf_results.return_code

        report_waf_run_error(waf_results.return_code, rules_version, rule_type)
    report_waf_truncation(waf_results.truncation)
    for key in ["container_size", "container_depth", "string_length"]:
        res = getattr(waf_results.truncation, key)
        if isinstance(res, int):
            getattr(result.truncation, key).append(res)
    if rule_type is None:
        # Request Blocking telemetry
        result.triggered |= is_triggered
        result.blocked |= is_blocked
        result.timeout += waf_results.timeout
        if rules_version:
            result.version = rules_version
        result.duration += waf_results.runtime
        result.total_duration += waf_results.total_runtime
    else:
        # Exploit Prevention telemetry
        result.rasp.blocked |= is_blocked
        result.rasp.sum_eval += 1
        result.rasp.eval[rule_type] += 1
        result.rasp.match[rule_type] += int(is_triggered)
        result.rasp.timeout[rule_type] += int(waf_results.timeout)
        result.rasp.durations[rule_type] += waf_results.runtime
        result.rasp.duration += waf_results.runtime
        result.rasp.total_duration += waf_results.total_runtime


def get_waf_telemetry_results() -> Optional[Telemetry_result]:
    env = _get_asm_context()
    if env:
        return env.telemetry
    return None


def store_waf_results_data(data: "list[WafEvent]") -> None:
    if not data:
        return
    env = _get_asm_context()
    if env is None:
        logger.warning(WARNING_TAGS.STORE_WAF_RESULTS_NO_ASM_CONTEXT, extra=log_extra, stack_info=True)
        return
    for d in data:
        d["span_id"] = env.span.span_id
    env.waf_triggers.extend(data)


def start_context(
    waf_callable: Optional[WafCallable],
    span: SpanData,
    rc_products: str,
    request: Optional[dict[str, Any]] = None,
    outer: Optional[ASM_Environment] = None,
) -> None:
    if asm_config._asm_enabled:
        core.set_item(
            _ASM_CONTEXT,
            ASM_Environment(
                waf_callable=waf_callable,
                span=span,
                rc_products=rc_products,
                request=request,
                outer=outer,
            ),
        )
        headers_case_sensitive = core.get_item("headers_case_sensitive")
        headers = core.get_item("headers")
        if headers_case_sensitive is None or headers is None:
            # Only read the event when needed: data-only contexts (ASGI, WSGI) raise on .event.
            event = getattr(getattr(core, "current"), "event", None)
            if headers_case_sensitive is None:
                headers_case_sensitive = getattr(event, "headers_case_sensitive", False)
            if headers is None:
                # Events-based web framework instrumentation stores request headers on the event.
                headers = getattr(event, "request_headers", None)

        asm_request_context_set(
            core.get_item("remote_addr"),
            headers,
            headers_case_sensitive,
            core.get_item("block_request_callable"),
        )


def end_context(span: SpanData) -> None:
    env = _get_asm_context()
    if env is not None and env.span is span:
        finalize_asm_env(env)


def _on_context_ended(
    ctx: core.ExecutionContext[Event],
    _exc_info: tuple[Optional[type[BaseException]], Optional[BaseException], Optional[TracebackType]],
) -> None:
    env = ctx.get_item(_ASM_CONTEXT)
    if env is not None:
        finalize_asm_env(env)


def _set_headers_and_response(response: Any, headers: Any, *_: Any) -> None:
    if not asm_config._asm_enabled:
        return

    if asm_config._api_security_feature_active:
        if headers:
            # start_response was not called yet, set the HTTP response headers earlier
            if isinstance(headers, dict):
                list_headers = list(headers.items())
            else:
                list_headers = list(headers)
            set_headers_response(list_headers)
        if response and asm_config._api_security_parse_response_body:
            set_body_response(response)


def _set_headers_and_response_chunk(body_chunk: Optional[bytes], headers: Any, is_subapp: bool = False) -> None:
    if is_subapp or not asm_config._asm_enabled or not asm_config._api_security_feature_active:
        return
    if headers:
        _set_headers_and_response(None, headers)
    if not body_chunk or not asm_config._api_security_parse_response_body:
        return
    env = _get_asm_context()
    if env is None or env.outer is not None or env.blocked or env.response_body_size < 0:
        return
    if env.response_body_chunks is None:
        if not is_parsable_response(env.waf_addresses.get(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES)):
            env.response_body_size = -1
            return
        may_collect = API_SEC_MAY_COLLECT(env) if API_SEC_MAY_COLLECT is not None else None
        if not may_collect:
            env.response_body_size = -1
            env.api_security_turned_away = may_collect is False
            return
        env.response_body_chunks = bytearray()
        set_body_response(env.response_body_chunks)
    env.response_body_size += len(body_chunk)
    if env.response_body_size >= API_SECURITY.MAX_PAYLOAD_SIZE:
        env.response_body_size = -1
        env.response_body_chunks.clear()
        return
    env.response_body_chunks += body_chunk


def _call_waf_first(integration: Any, *_: Any) -> None:
    if not asm_config._asm_enabled:
        return
    info = f"{integration}::srb_on_request"
    logger.debug(info, extra=log_extra)
    call_waf_callback()


def _call_waf(integration: Any, *_: Any) -> None:
    if not asm_config._asm_enabled:
        return
    info = f"{integration}::srb_on_response"
    logger.debug(info, extra=log_extra)
    call_waf_callback()


def _get_headers_if_appsec() -> Optional[Any]:
    if asm_config._asm_enabled:
        return get_headers()
    return None


# Headers tags

_COLLECTED_REQUEST_HEADERS_ASM_ENABLED = {
    "accept",
    "content-type",
    "user-agent",
    "x-amzn-trace-id",
    "cloudfront-viewer-ja3-fingerprint",
    "cf-ray",
    "x-cloud-trace-context",
    "x-appgw-trace-id",
    "akamai-user-risk",
    "x-sigsci-requestid",
    "x-sigsci-tags",
}

_COLLECTED_REQUEST_HEADERS = {
    "accept-encoding",
    "accept-language",
    "cf-connecting-ip",
    "cf-connecting-ipv6",
    "content-encoding",
    "content-language",
    "content-length",
    "fastly-client-ip",
    "forwarded",
    "forwarded-for",
    "host",
    "true-client-ip",
    "via",
    "x-client-ip",
    "x-cluster-client-ip",
    "x-forwarded",
    "x-forwarded-for",
    "x-real-ip",
}

_COLLECTED_REQUEST_HEADERS.update(_COLLECTED_REQUEST_HEADERS_ASM_ENABLED)


def _set_headers(span: SpanData, headers: Any, kind: str, only_asm_enabled: bool = False) -> None:
    for k in headers:
        if isinstance(k, tuple):
            key, value = k
        else:
            key, value = k, headers[k]
        if isinstance(key, bytes):
            key = key.decode()
        if isinstance(value, bytes):
            value = value.decode()
        if key.lower() in (_COLLECTED_REQUEST_HEADERS_ASM_ENABLED if only_asm_enabled else _COLLECTED_REQUEST_HEADERS):
            # since the header value can be a list, use `set_tag()` to ensure it is converted to a string
            span._set_attribute(_normalize_tag_name(kind, key), value)


def asm_listen() -> None:
    core.on("asm.set_blocked", set_blocked_dict)
    core.on("asm.get_blocked", get_blocked, "block_config")


def iast_disabled_taint_sources() -> "contextlib.AbstractContextManager[None]":
    if asm_config._iast_enabled:
        return iast_suppress_context()
    return contextlib.nullcontext()
