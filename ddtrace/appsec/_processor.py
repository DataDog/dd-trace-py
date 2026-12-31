from collections.abc import Sequence
import dataclasses
import errno
import functools
from itertools import chain
from json.decoder import JSONDecodeError
from typing import Any
from typing import ClassVar
from typing import Optional
from typing import Union

from ddtrace.appsec import _asm_request_context
from ddtrace.appsec._constants import APPSEC
from ddtrace.appsec._constants import DEFAULT
from ddtrace.appsec._constants import EXPLOIT_PREVENTION
from ddtrace.appsec._constants import FINGERPRINTING
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._constants import STACK_TRACE
from ddtrace.appsec._constants import WAF_ACTIONS
from ddtrace.appsec._constants import WAF_DATA_NAMES
from ddtrace.appsec._ddwaf import Binding_error
from ddtrace.appsec._ddwaf import DDWaf
from ddtrace.appsec._ddwaf import DDWaf_result
from ddtrace.appsec._ddwaf import DDWafContext
from ddtrace.appsec._metrics import log_waf_error
from ddtrace.appsec._metrics import report_error
from ddtrace.appsec._metrics import report_rasp_skipped
from ddtrace.appsec._metrics import set_waf_init_metric
from ddtrace.appsec._metrics import set_waf_updates_metric
from ddtrace.appsec._trace_utils import _asm_manual_keep
from ddtrace.appsec._utils import Block_config
from ddtrace.appsec._waf_headers import normalize_waf_headers
from ddtrace.constants import _ORIGIN_KEY
from ddtrace.constants import _RUNTIME_FAMILY
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal import threads
from ddtrace.internal._unpatched import unpatched_open as open  # noqa: A004
from ddtrace.internal.inferred_spans import is_inferred_span
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.rate_limiter import RateLimiter
from ddtrace.internal.remoteconfig import PayloadType
from ddtrace.internal.security.stack_traces import report_stack
from ddtrace.internal.settings import env
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_processor import SpanProcessor


log = get_logger(__name__)

_MOUNTED_ENTRY_SPAN = "_mounted_entry_span"
_REQUEST_TAG_PREFIXES = (FINGERPRINTING.PREFIX, "_dd.appsec.api.jwt.", "api.security.jwt.")


class _DDWafNotInitialized:
    """Sentinel indicating _ddwaf has not been initialized yet (distinct from None = init failed)."""


_DDWAF_NOT_INITIALIZED = _DDWafNotInitialized()


def _report_waf_error(action: str, key: str, error: Any, version: str, is_error: bool) -> None:
    report_error(f"appsec.waf.error::{action}::{key}::{error}", version, action, is_error)


def _serialize_address_values(waf_name: str, value: Any) -> Any:
    if waf_name in WAF_DATA_NAMES.HEADER_ADDRESSES:
        return normalize_waf_headers(value, strip_cookies=waf_name in WAF_DATA_NAMES.NO_COOKIES_HEADER_ADDRESSES)
    return value


def get_rules() -> str:
    return asm_config._asm_static_rule_file or DEFAULT.RULES


def _get_rate_limiter() -> RateLimiter:
    return RateLimiter(int(env.get("DD_APPSEC_TRACE_RATE_LIMIT", DEFAULT.TRACE_RATE_LIMIT)))


def _request_target(request: dict[str, Any]) -> tuple[tuple[str, str, str], set[str]]:
    """Return the method, host and query of a WSGI environ or an ASGI scope, and its possible full paths."""
    if "REQUEST_METHOD" in request:
        path = (request.get("SCRIPT_NAME") or "") + (request.get("PATH_INFO") or "")
        path = path.encode("latin-1", "replace").decode("utf-8", "replace")
        return (request["REQUEST_METHOD"], request.get("HTTP_HOST") or "", request.get("QUERY_STRING") or ""), {path}
    path = request.get("path") or ""
    host = b",".join(value for name, value in request.get("headers") or () if name.lower() == b"host")
    query = request.get("query_string") or b""
    if isinstance(query, bytes):
        query = query.decode("latin-1")
    return (request.get("method") or "", host.decode("latin-1"), query), {path, (request.get("root_path") or "") + path}


def _get_business_event(custom_data: Optional[dict[str, Any]]) -> Optional[str]:
    for name in custom_data or ():
        if WAF_DATA_NAMES[name] in WAF_DATA_NAMES.BUSINESS_EVENT_ADDRESSES:
            return name
    return None


def _is_separate_request(request: Optional[dict[str, Any]], outer: Optional[dict[str, Any]]) -> bool:
    """Return whether a request is made during the outer one, instead of being the outer one passed to another layer."""
    if request is None or outer is None or request is outer or core.get_item("is_subapp"):
        return False
    is_wsgi, is_outer_wsgi = "REQUEST_METHOD" in request, "REQUEST_METHOD" in outer
    if is_wsgi and is_outer_wsgi:
        return request.get("wsgi.input") is not outer.get("wsgi.input")
    if not is_wsgi and not is_outer_wsgi:
        return True
    target, paths = _request_target(request)
    outer_target, outer_paths = _request_target(outer)
    return target != outer_target or paths.isdisjoint(outer_paths)


@dataclasses.dataclass(eq=False)
class AppSecSpanProcessor(SpanProcessor[SpanData]):
    rule_filename: str = dataclasses.field(default_factory=get_rules)
    obfuscation_parameter_key_regexp: bytes = dataclasses.field(init=False)
    obfuscation_parameter_value_regexp: bytes = dataclasses.field(init=False)
    _addresses_to_keep: set[str] = dataclasses.field(default_factory=set)
    _rate_limiter: RateLimiter = dataclasses.field(default_factory=_get_rate_limiter)
    _instance: ClassVar[Optional["AppSecSpanProcessor"]] = None

    @classmethod
    def enable(cls) -> None:
        """Enable the AppSec span processor."""
        if cls._instance is None:
            instance = cls._instance = cls()
            instance.register()

    @classmethod
    def disable(cls) -> None:
        """Disable the AppSec span processor."""
        if cls._instance is not None:
            cls._instance.unregister()
            cls._instance = None

    @property
    def enabled(self) -> bool:
        return isinstance(self._ddwaf, DDWaf)

    def __post_init__(self) -> None:
        self.obfuscation_parameter_key_regexp = asm_config._asm_obfuscation_parameter_key_regexp.encode()
        self.obfuscation_parameter_value_regexp = asm_config._asm_obfuscation_parameter_value_regexp.encode()
        self._ddwaf: Union[DDWaf, _DDWafNotInitialized, None] = _DDWAF_NOT_INITIALIZED
        self._rules: Optional[bytes] = None
        try:
            with open(self.rule_filename, "br") as f:
                self._rules = f.read()
        except OSError as err:
            if err.errno == errno.ENOENT:
                log.error(
                    "[DDAS-0001-03] ASM could not read the rule file %s. Reason: file does not exist",
                    self.rule_filename,
                )
            else:
                # TODO: try to log reasons
                log.error("[DDAS-0001-03] ASM could not read the rule file %s.", self.rule_filename)
            raise
        except JSONDecodeError:
            log.error(
                "[DDAS-0001-03] ASM could not read the rule file %s. Reason: invalid JSON file", self.rule_filename
            )
            raise
        except Exception:
            # TODO: try to log reasons
            log.error("[DDAS-0001-03] ASM could not read the rule file %s.", self.rule_filename)
            raise

    def delayed_init(self) -> None:
        ddwaf: Optional[DDWaf] = None
        try:
            if self._rules is not None and isinstance(self._ddwaf, _DDWafNotInitialized):
                ddwaf = DDWaf(
                    self._rules,
                    self.obfuscation_parameter_key_regexp,
                    self.obfuscation_parameter_value_regexp,
                    lock_factory=threads.Lock,
                    builder_lock_factory=forksafe.Lock,
                    on_error=_report_waf_error,
                )
                self._ddwaf = ddwaf
                if not ddwaf.initialized or ddwaf.info.failed:
                    log.debug(
                        "DDWAF.__init__: invalid rules\nloaded:%s\nfailed:%s\nerrors:%s\n",
                        ddwaf.info.loaded,
                        ddwaf.info.failed,
                        ddwaf.info.errors,
                    )
        except Exception:
            # Partial of DDAS-0005-00
            log.warning("[DDAS-0005-00] WAF initialization failed", exc_info=True)
            self._ddwaf = None

        if not self._refresh_required_addresses():
            self._ddwaf = None
            if ddwaf is not None:
                set_waf_init_metric(ddwaf.info, False)
            return

        if ddwaf is not None:
            set_waf_init_metric(ddwaf.info, ddwaf.initialized)

    def _refresh_required_addresses(self) -> bool:
        """Refresh the WAF addresses, reporting a failure instead of raising it."""
        try:
            self._update_required()
        except Exception as e:
            log.error("[DDAS-0005-00] WAF address discovery failed", exc_info=True)
            version = self._ddwaf.info.version if isinstance(self._ddwaf, DDWaf) else ""
            log_waf_error(f"appsec.waf.error::address_discovery::{type(e).__name__}::{e}", version or "")
            return False
        return True

    def _update_required(self) -> None:
        if not isinstance(self._ddwaf, DDWaf):
            return
        addresses = set(self._ddwaf.required_data)
        # we always need the request headers
        addresses.add(WAF_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES)
        # we always need the response headers
        addresses.add(WAF_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES)
        self._addresses_to_keep = addresses

    def _update_rules(
        self, removals: Sequence[tuple[str, str]], updates: Sequence[tuple[str, str, PayloadType]]
    ) -> bool:
        if isinstance(self._ddwaf, _DDWafNotInitialized):
            self.delayed_init()
        if not isinstance(self._ddwaf, DDWaf):
            return False
        result = False
        if asm_config._asm_static_rule_file is not None:
            return result
        result = self._ddwaf.update_rules(removals, updates)
        result = self._refresh_required_addresses() and result
        set_waf_updates_metric(self._ddwaf.info, result)
        return result

    @property
    def rasp_lfi_enabled(self) -> bool:
        return WAF_DATA_NAMES.LFI_ADDRESS in self._addresses_to_keep

    @property
    def rasp_shi_enabled(self) -> bool:
        return WAF_DATA_NAMES.SHI_ADDRESS in self._addresses_to_keep

    @property
    def rasp_cmdi_enabled(self) -> bool:
        return WAF_DATA_NAMES.CMDI_ADDRESS in self._addresses_to_keep

    @property
    def rasp_ssrf_enabled(self) -> bool:
        return WAF_DATA_NAMES.SSRF_ADDRESS in self._addresses_to_keep

    @property
    def rasp_sqli_enabled(self) -> bool:
        return WAF_DATA_NAMES.SQLI_ADDRESS in self._addresses_to_keep

    def on_span_start(self, span: SpanData) -> None:
        from ddtrace.contrib.internal import trace_utils

        if isinstance(self._ddwaf, _DDWafNotInitialized):
            self.delayed_init()
        if not isinstance(self._ddwaf, DDWaf):
            return

        if span.span_type not in asm_config._asm_processed_span_types:
            return

        if span.span_type == SpanTypes.SERVERLESS:
            span._set_attribute(APPSEC.SERVERLESS_TRACER_ENABLED, 1.0)
            skip_event = core.find_item("appsec_skip_next_lambda_event")
            if skip_event:
                core.discard_item("appsec_skip_next_lambda_event")
                log.debug(
                    "appsec: ignoring unsupported lambda event",
                )
                span._set_attribute(APPSEC.UNSUPPORTED_EVENT_TYPE, 1.0)
                return

        if is_inferred_span(span):
            span._set_attribute(APPSEC.ENABLED, 1.0)
            return

        entry_span = span._service_entry_span
        asm_context = _asm_request_context.get_active_asm_context()
        starts_mounted_application = False
        outer = None
        request = core.get_item("environ")
        if not isinstance(request, dict):
            request = None
        if asm_context is not None:
            has_same_entry_span = asm_context.entry_span is entry_span
            has_known_entry_span = has_same_entry_span or core.find_item(_MOUNTED_ENTRY_SPAN) is entry_span
            starts_mounted_application = bool(core.get_item("is_subapp")) and core.get_item(_MOUNTED_ENTRY_SPAN) is None
            if starts_mounted_application:
                asm_context.has_mounted_application = True
                core.set_item(_MOUNTED_ENTRY_SPAN, entry_span)
                _asm_request_context.get_entry_span_report(entry_span)
            if asm_context.request is None and (has_known_entry_span or starts_mounted_application):
                asm_context.request = request
            if has_known_entry_span and not _is_separate_request(request, asm_context.request):
                return
            if has_same_entry_span:
                outer = asm_context.outer or asm_context

        entry_span._set_attribute(APPSEC.ENABLED, 1.0)
        entry_span._set_attribute(_RUNTIME_FAMILY, "python")

        if starts_mounted_application:
            return

        ctx = self._ddwaf._at_request_start()
        if ctx is not None:
            waf_callable = functools.partial(self._waf_action, entry_span, ctx)
            rc_products = ctx.rc_products
        else:
            log.debug("DDWaf._at_request_start: failure to create the context.")
            waf_callable = None
            rc_products = ""
        _asm_request_context.start_context(waf_callable, span, rc_products, request, outer)
        peer_ip = _asm_request_context.get_ip()
        headers = _asm_request_context.get_headers()
        headers_case_sensitive = _asm_request_context.get_headers_case_sensitive()

        if headers is not None:
            _asm_request_context.set_waf_address(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES, headers)
            _asm_request_context.set_waf_address(
                SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES_CASE, headers_case_sensitive
            )
            if not peer_ip:
                return

            ip = trace_utils._get_request_header_client_ip(headers, peer_ip, headers_case_sensitive)
            # Save the IP and headers in the context so the retrieval can be skipped later
            _asm_request_context.set_waf_address(SPAN_DATA_NAMES.REQUEST_HTTP_IP, ip)
            if ip and self._is_needed(WAF_DATA_NAMES.REQUEST_HTTP_IP):
                log.debug("[DDAS-001-00] Executing ASM WAF for checking IP block")
                _asm_request_context.call_waf_callback({"REQUEST_HTTP_IP": None})

    def _waf_action(
        self,
        entry_span: SpanData,
        ctx: DDWafContext,
        custom_data: Optional[dict[str, Any]] = None,
        crop_trace: Optional[str] = None,
        rule_type: Optional[str] = None,
        force_sent: bool = False,
    ) -> Optional[DDWaf_result]:
        """
        Call the `WAF` with the given parameters. If `custom_data_names` is specified as
        a list of `(WAF_NAME, WAF_STR)` tuples specifying what values of the `WAF_DATA_NAMES`
        constant class will be checked. Else, it will check all the possible values
        from `WAF_DATA_NAMES`.

        If `custom_data_values` is specified, it must be a dictionary where the key is the
        `WAF_DATA_NAMES` key and the value the custom value. If not used, the values will
        be retrieved from the `core`. This can be used when you don't want to store
        the value in the `core` before checking the `WAF`.
        """
        if not isinstance(self._ddwaf, DDWaf):
            return None

        if _asm_request_context.get_blocked():
            # We still must run the waf if we need to extract schemas for API SECURITY
            if not custom_data or not custom_data.get("PROCESSOR_SETTINGS", {}).get("extract-schema", False):
                return None

        rasp_budget = _asm_request_context.get_rasp_budget() if rule_type is not None else None
        if rule_type is not None and rasp_budget is not None and custom_data and rasp_budget.exhausted:
            # Skip address collection and serialization once the request's RASP budget is spent.
            report_rasp_skipped(rule_type, reason="budget-exhausted")
            return None

        # Single data object per eval (persistence is decided by the target). Persistent addresses
        # are tracked in data_already_sent so they are not re-sent on later calls in this request.
        data: dict[str, Any] = {}
        iter_data = [(key, WAF_DATA_NAMES[key]) for key in custom_data] if custom_data is not None else WAF_DATA_NAMES
        data_already_sent = _asm_request_context.get_data_sent()

        # persistent addresses must be sent if api security is used
        force_keys = custom_data.get("PROCESSOR_SETTINGS", {}).get("extract-schema", False) if custom_data else False

        # The address values gathered and serialized below only feed the WAF; suppress IAST taint source
        # generation so we don't create throwaway tainted objects (e.g. materializing lazy-tainted header /
        # query / body structures during serialization and WAF encoding). Customer reads re-taint independently.
        with _asm_request_context.iast_disabled_taint_sources():
            for key, waf_name in iter_data:
                if key in data_already_sent and not force_sent:
                    continue
                # non-persistent addresses are sent as-is (even when value is None) and never tracked
                # in data_already_sent, so they are re-sent on each call.
                if waf_name not in WAF_DATA_NAMES.PERSISTENT_ADDRESSES and custom_data:
                    if key in custom_data:
                        data[waf_name] = _serialize_address_values(waf_name, custom_data.get(key))

                elif self._is_needed(waf_name) or force_keys:
                    value = None
                    if custom_data is not None and custom_data.get(key) is not None:
                        value = custom_data.get(key)
                    elif key in SPAN_DATA_NAMES:
                        value = _asm_request_context.get_waf_address(SPAN_DATA_NAMES[key])
                    # if value is a callable, it's a lazy value for api security that should not be sent now
                    if value is not None and not hasattr(value, "__call__"):
                        data[waf_name] = _serialize_address_values(waf_name, value)
                        if waf_name in WAF_DATA_NAMES.PERSISTENT_ADDRESSES:
                            data_already_sent.add(key)
                        log.debug("[action] WAF got value %s", WAF_DATA_NAMES.get(key, key))

            # small optimization to avoid running the waf if there is no data to check
            if not data:
                return None

            try:
                if rule_type is None:
                    # Request-related data -> main per-request context.
                    _asm_request_context.suspend_sqli_no_match()
                    waf_results = self._ddwaf.run(ctx, data, timeout_ms=asm_config._waf_timeout)
                else:
                    rasp_results = self._run_rasp(self._ddwaf, ctx, data, rule_type, rasp_budget)
                    if rasp_results is None:
                        return None
                    waf_results = rasp_results
            except Exception:
                log.debug("appsec::processor::waf::run", exc_info=True)
                waf_results = Binding_error
            if rule_type is None:
                _asm_request_context.reset_sqli_no_match()
        _asm_request_context.set_waf_info(lambda: self._ddwaf.info)  # type: ignore
        if waf_results.return_code < 0:
            log.debug("run DDWAF error: %d\ninput %s\nerror %s", waf_results.return_code, data, self._ddwaf.info.errors)
            error_tag = APPSEC.RASP_ERROR if rule_type else APPSEC.WAF_ERROR
            previous = entry_span._get_str_attribute(error_tag)
            if previous is None:
                entry_span._set_attribute(error_tag, str(waf_results.return_code))
            else:
                try:
                    int_previous = int(previous)
                except ValueError:
                    int_previous = -128
                entry_span._set_attribute(error_tag, str(max(int_previous, waf_results.return_code)))

        blocked = {}
        for action, parameters in waf_results.actions.items():
            if action == WAF_ACTIONS.BLOCK_ACTION:
                blocked = parameters
            elif action == WAF_ACTIONS.REDIRECT_ACTION:
                blocked = parameters
                blocked[WAF_ACTIONS.TYPE] = "none"
            elif action == WAF_ACTIONS.STACK_ACTION:
                stack_trace_id = parameters["stack_id"]
                report_stack(
                    "exploit detected", entry_span, crop_trace, stack_id=stack_trace_id, namespace=STACK_TRACE.RASP
                )
                for rule in waf_results.data:
                    rule[EXPLOIT_PREVENTION.STACK_TRACE_ID] = stack_trace_id

        asm_context = _asm_request_context.get_active_asm_context()
        outer = asm_context.outer if asm_context is not None else None
        # Trace tagging
        if waf_results.meta_tags or waf_results.metrics:
            event = _get_business_event(custom_data)
            if event is None or asm_context is None or asm_context.claim_event(event):
                for key, value in chain(waf_results.meta_tags.items(), waf_results.metrics.items()):
                    if outer is None or not (
                        key.startswith(_REQUEST_TAG_PREFIXES) or (event is None and entry_span._has_attribute(key))
                    ):
                        entry_span._set_attribute(key, value)

        if waf_results.data:
            log.debug("[DDAS-011-00] ASM In-App WAF returned: %s. Timeout %s", waf_results.data, waf_results.timeout)

        if blocked:
            _asm_request_context.set_blocked(Block_config(**blocked))

        allowed = True
        if waf_results.keep:
            allowed = self._rate_limiter.is_allowed()

        _asm_request_context.set_waf_telemetry_results(
            self._ddwaf.info.version,
            bool(blocked),
            waf_results,
            rule_type,
            not allowed,
        )

        if waf_results.data:
            _asm_request_context.store_waf_results_data(waf_results.data)
            if blocked:
                entry_span._set_attribute(APPSEC.BLOCKED, "true")

            # Partial DDAS-011-00
            entry_span._set_attribute(APPSEC.EVENT, "true")

            if outer is None:
                remote_ip = _asm_request_context.get_waf_address(SPAN_DATA_NAMES.REQUEST_HTTP_IP)
            else:
                remote_ip = outer.waf_addresses.get(SPAN_DATA_NAMES.REQUEST_HTTP_IP)
            if remote_ip:
                # Note that if the ip collection is disabled by the env var
                # DD_TRACE_CLIENT_IP_HEADER_DISABLED actor.ip won't be sent
                entry_span._set_attribute("actor.ip", remote_ip)

            # Right now, we overwrite any value that could be already there. We need to reconsider when ASM/AppSec's
            # specs are updated.
            if entry_span._get_str_attribute(_ORIGIN_KEY) is None:
                entry_span._set_attribute(_ORIGIN_KEY, APPSEC.ORIGIN_VALUE)

        if waf_results.keep and allowed:
            _asm_manual_keep(entry_span)

        return waf_results

    @staticmethod
    def _eval_rasp(
        ddwaf: DDWaf, ctx: DDWafContext, data: dict[str, Any], rule_type: str, timeout_ms: float
    ) -> Optional[DDWaf_result]:
        # RASP data is non-persisting -> subcontext (per guarded operation; shared across
        # an SSRF request's req + res). If the subcontext can't be created, bypass the RASP
        # check rather than running the data on the main context (which would persist it).
        subctx = _asm_request_context.get_or_create_rasp_subcontext(ddwaf, ctx, rule_type)
        if subctx is None:
            log.debug("appsec::processor::waf::rasp_subcontext_unavailable")
            return None
        return ddwaf.run(subctx, data, timeout_ms=timeout_ms)

    def _run_rasp(
        self,
        ddwaf: DDWaf,
        ctx: DDWafContext,
        data: dict[str, Any],
        rule_type: str,
        budget: Optional[_asm_request_context._TimeBudget],
    ) -> Optional[DDWaf_result]:
        # Budget covers full RASP step (subcontext init + eval).
        if budget is None:
            return self._eval_rasp(ddwaf, ctx, data, rule_type, asm_config._waf_timeout)
        with budget.acquire(asm_config._waf_timeout) as timeout_ms:
            if timeout_ms is None:
                report_rasp_skipped(rule_type, reason="budget-exhausted")
                return None
            return self._eval_rasp(ddwaf, ctx, data, rule_type, timeout_ms)

    def _is_needed(self, address: str) -> bool:
        return address in self._addresses_to_keep

    def on_span_finish(self, span: SpanData) -> None:
        if not isinstance(self._ddwaf, DDWaf):
            return
        if span.span_type not in asm_config._asm_processed_span_types:
            return

        asm_context = _asm_request_context.get_active_asm_context()
        if asm_context is None or asm_context.span is not span:
            return

        _asm_request_context.call_waf_callback_no_instrumentation()
        _asm_request_context.end_context(span)

    @classmethod
    def _reset(cls) -> None:
        """Reset the AppSec span processor."""
        cls.disable()
        if asm_config._asm_enabled:
            cls.enable()


def waf_update(
    removals: Sequence[tuple[str, str]],
    updates: Sequence[tuple[str, str, PayloadType]],
) -> None:
    """Update the WAF rules with the provided removals and updates."""
    if AppSecSpanProcessor._instance is not None:
        AppSecSpanProcessor._instance._update_rules(removals, updates)
    else:
        # Remote config acknowledges these updates even though they are not applied, and
        # does not send them again until the targets change.
        log.debug("appsec::processor::waf_update::no_processor removals=%d updates=%d", len(removals), len(updates))


core.on("test.config.override", AppSecSpanProcessor._reset)
core.on("waf.update", waf_update)
