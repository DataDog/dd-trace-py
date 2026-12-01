from collections.abc import Sequence
import json
import logging
import time
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.appsec._ddwaf import _ctypes_backend
from ddtrace.appsec._ddwaf._backend import ContextProtocol
from ddtrace.appsec._ddwaf._backend import HandleProtocol
from ddtrace.appsec._ddwaf._backend import WafBackend
from ddtrace.appsec._ddwaf._backend import encode_without_limits
from ddtrace.appsec._ddwaf._types import DEFAULT_WAF_TIMEOUT
from ddtrace.appsec._ddwaf._types import DDWaf_info
from ddtrace.appsec._ddwaf._types import DDWaf_result
from ddtrace.appsec._ddwaf._types import DDWafInputType
from ddtrace.appsec._ddwaf._types import DDWafPayloadType
from ddtrace.appsec._ddwaf._types import ErrorCallback
from ddtrace.appsec._ddwaf._types import _observator
from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import threading_Lock


LOGGER = logging.getLogger(__name__)

ASM_DD_DEFAULT = "ASM_DD/default"
OBFUSCATOR_CONFIG = "obfuscator/config"


class DDWafContext:
    """High-level wrapper around a per-request persistent WAF evaluation context."""

    __slots__ = ("_ctx", "rc_products")

    def __init__(self, ctx: ContextProtocol[Any], rc_products: str = "") -> None:
        self._ctx = ctx
        self.rc_products = rc_products


class DDWafSubContext:
    """High-level wrapper around a non-persisting RASP WAF evaluation subcontext."""

    __slots__ = ("_ctx",)

    def __init__(self, ctx: ContextProtocol[Any]) -> None:
        self._ctx = ctx


class DDWaf:
    empty_observator = _observator()

    def __init__(
        self,
        ruleset_json_str: bytes,
        obfuscation_parameter_key_regexp: bytes,
        obfuscation_parameter_value_regexp: bytes,
        on_error: Optional[ErrorCallback] = None,
        backend: Optional[WafBackend[Any]] = None,
    ) -> None:
        self._backend: WafBackend[Any] = backend if backend is not None else _ctypes_backend
        self._backend.load()
        self._on_error = on_error

        ruleset_obj = self._backend.WafObject.from_json(ruleset_json_str)
        if ruleset_obj is None:
            raise ValueError("Invalid ruleset provided to DDWaf constructor")
        self._default_ruleset_json = ruleset_json_str

        self._builder = self._backend.Builder()
        self._builder_lock: threading_Lock = forksafe.Lock()

        # libddwaf 2.0 has no ddwaf_config: obfuscator regexes are a builder config. Both keys are
        # optional (defaults apply when omitted), so only add it when a regex is set.
        obfuscator: dict[str, bytes] = {}
        if obfuscation_parameter_key_regexp:
            obfuscator["key_regex"] = obfuscation_parameter_key_regexp
        if obfuscation_parameter_value_regexp:
            obfuscator["value_regex"] = obfuscation_parameter_value_regexp
        if obfuscator:
            self._builder.add_or_update_config(
                OBFUSCATOR_CONFIG, encode_without_limits(self._backend, {"obfuscator": obfuscator})
            )

        _ok, diagnostics = self._builder.add_or_update_config(ASM_DD_DEFAULT, ruleset_obj)
        self._handle: Optional[HandleProtocol[Any]] = self._builder.build()
        self._cached_version = ""
        self._asm_dd_cache = {ASM_DD_DEFAULT}
        pending_errors = self._set_info(diagnostics, "init")
        info = self.info
        if (not self._handle or info.failed) and LOGGER.isEnabledFor(logging.DEBUG):
            # We keep the handle alive in case of errors, as some valid rules can be loaded
            # at the same time some invalid ones are rejected
            LOGGER.debug(
                "DDWAF.__init__: invalid rules\n ruleset: %s\nloaded:%s\nerrors:%s\n",
                ruleset_obj.to_python(),
                info.failed,
                info.errors,
            )
        self._rc_products: dict[str, set[str]] = {}
        self._rc_products_str: str = ""
        self._rc_updates: int = 0
        self._lifespan: int = 0
        self._dispatch_errors(pending_errors)

    @property
    def required_data(self) -> list[str]:
        handle = self._handle
        return handle.known_addresses() if handle is not None else []

    def config_paths_count(self, filter_str: Optional[str] = None) -> int:
        with self._builder_lock:
            return self._builder.config_paths_count(filter_str)

    def _set_info(self, diagnostics: dict[str, Any], action: str) -> list[tuple[str, str, str, bool]]:
        rules = diagnostics.get("rules", {})
        errors_result = rules.get("errors", {})
        version = diagnostics.get("ruleset_version", self._cached_version)
        self._cached_version = version
        pending_errors: list[tuple[str, str, str, bool]] = []
        if self._on_error is not None:
            for key, value in diagnostics.items():
                if isinstance(value, dict):
                    if error := value.get("error", False):
                        pending_errors.append(
                            (f"appsec.waf.error::{action}::{key}::{error}", self._cached_version, action, True)
                        )
                    elif errors := value.get("errors", False):
                        pending_errors.append(
                            (
                                f"appsec.waf.error::{action}::{key}::{str(errors)}",
                                self._cached_version,
                                action,
                                False,
                            )
                        )
        self._info = DDWaf_info(
            len(rules.get("loaded", [])),
            len(rules.get("failed", [])),
            json.dumps(errors_result, separators=(",", ":")) if errors_result else "",
            version,
        )
        return pending_errors

    def _dispatch_errors(self, pending_errors: list[tuple[str, str, str, bool]]) -> None:
        if self._on_error is not None:
            for msg, version, action, error_level in pending_errors:
                self._on_error(msg, version, action, error_level)

    @property
    def info(self) -> DDWaf_info:
        return self._info

    def update_rules(
        self, removals: Sequence[tuple[str, str]], updates: Sequence[tuple[str, str, DDWafPayloadType]]
    ) -> bool:
        """Update the rules of the WAF instance. Return False if an error occurs."""
        # Keep builder operations and Python-side bookkeeping in one critical section,
        # and invoke error callbacks only after releasing the lock.
        pending_errors: list[tuple[str, str, str, bool]] = []
        with self._builder_lock:
            ok = True
            for product, path in removals:
                self._builder.remove_config(path)
                self._rc_products.get(product, set()).discard(path)
                if product == "ASM_DD":
                    self._asm_dd_cache.discard(path)
            for product, path, rules in updates:
                if product not in self._rc_products:
                    self._rc_products[product] = set()
                self._rc_products[product].add(path)
                if product == "ASM_DD":
                    if ASM_DD_DEFAULT in self._asm_dd_cache:
                        # Remove the default ruleset before adding the replacement.
                        ok &= self._builder.remove_config(ASM_DD_DEFAULT)
                        self._asm_dd_cache.discard(ASM_DD_DEFAULT)
                    self._asm_dd_cache.add(path)
                res, diagnostics = self._builder.add_or_update_config(path, encode_without_limits(self._backend, rules))
                pending_errors.extend(self._set_info(diagnostics, "update"))
                ok &= res
                if not res:
                    self._rc_products[product].discard(path)
                    if product == "ASM_DD":
                        self._asm_dd_cache.discard(path)
            if not self._asm_dd_cache:
                # Re-add the bundled default ruleset when no ASM_DD remote config remains.
                res, diagnostics = self._builder.add_or_update_config(ASM_DD_DEFAULT, self._default_ruleset_json)
                ok &= res
                pending_errors.extend(self._set_info(diagnostics, "update"))
                self._asm_dd_cache.add(ASM_DD_DEFAULT)
            new_handle = self._builder.build()
            self._rc_products_str = ",".join(f"{p}:{len(v)}" for p, v in sorted(self._rc_products.items()) if v)
            if new_handle is not None:
                self._handle = new_handle
                self._rc_updates += 1
        self._dispatch_errors(pending_errors)
        return ok

    def _at_request_start(self) -> Optional[DDWafContext]:
        handle = self._handle
        if handle is not None:
            self._lifespan += 1
            raw_ctx = handle.context()
            if raw_ctx is not None:
                rc_products = f"[{self._rc_products_str}] u:{self._rc_updates} r:{self._lifespan}"
                return DDWafContext(raw_ctx, rc_products)
        LOGGER.debug("DDWaf._at_request_start: failure to create the context.")
        return None

    def new_subcontext(self, ctx: Optional[DDWafContext]) -> Optional[DDWafSubContext]:
        """Create a fresh subcontext from the per-request main context."""
        if not ctx:
            return None
        subctx = ctx._ctx.subcontext()
        if subctx is None:
            LOGGER.debug("DDWaf.new_subcontext: failure to create the subcontext.")
            return None
        return DDWafSubContext(subctx)

    def run(
        self,
        target: Optional[Union[DDWafContext, DDWafSubContext]],
        data: DDWafInputType,
        timeout_ms: float = DEFAULT_WAF_TIMEOUT,
    ) -> DDWaf_result:
        # Single data object per call; persistence depends on the eval target chosen by the caller
        # (main context for request data, subcontext for non-persisting RASP data).
        start = time.monotonic()
        if not target:
            LOGGER.debug("DDWaf.run: dry run. no context created.")
            return DDWaf_result(0, [], {}, 0, (time.monotonic() - start) * 1e6, False, self.empty_observator, {})

        observator = _observator()
        payload = self._backend.encode_object(data, observator=observator)
        eval_res = target._ctx.eval(payload, int(timeout_ms * 1000))
        if eval_res.return_code < 0:
            LOGGER.debug("run DDWAF error: %d\ninput %s\nerror %s", eval_res.return_code, data, self.info.errors)
        if not eval_res.valid:
            return DDWaf_result(eval_res.return_code, [], {}, 0, 0, False, self.empty_observator, {})
        return DDWaf_result(
            eval_res.return_code,
            eval_res.events,
            eval_res.actions,
            eval_res.duration_ns / 1e3,
            (time.monotonic() - start) * 1e6,
            eval_res.timeout,
            observator,
            eval_res.attributes,
            eval_res.keep,
        )

    @property
    def initialized(self) -> bool:
        return self._handle is not None
