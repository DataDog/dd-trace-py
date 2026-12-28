from collections.abc import Sequence
import json
from typing import Any
from typing import Optional

from ddtrace.appsec._ddwaf import DDWaf_info
from ddtrace.appsec._ddwaf import DDWafBuilder
from ddtrace.appsec._ddwaf import DDWafContext
from ddtrace.appsec._ddwaf import DDWafInputType
from ddtrace.appsec._metrics import report_error
from ddtrace.internal import forksafe
from ddtrace.internal import threads


ASM_DD_DEFAULT = "ASM_DD/default"
OBFUSCATOR_CONFIG = "obfuscator/config"


def _report_waf_error(action: str, key: str, error: Any, version: str, is_error: bool) -> None:
    report_error(f"appsec.waf.error::{action}::{key}::{error}", version, action, is_error)


class WAFManager:
    """Owns the WAF configuration and the handle built from it.

    Applies remote configuration updates, and falls back to the default ruleset when no ASM_DD
    configuration is loaded.
    """

    def __init__(
        self,
        ruleset_json_str: bytes,
        obfuscation_parameter_key_regexp: bytes,
        obfuscation_parameter_value_regexp: bytes,
    ) -> None:
        self._builder = DDWafBuilder()
        self._builder_lock = forksafe.Lock()
        # libddwaf 2.0 has no ddwaf_config: obfuscator regexes are a builder config. Both keys are
        # optional (defaults apply when omitted), so only add it when a regex is set.
        obfuscator = {}
        if obfuscation_parameter_key_regexp:
            obfuscator["key_regex"] = obfuscation_parameter_key_regexp
        if obfuscation_parameter_value_regexp:
            obfuscator["value_regex"] = obfuscation_parameter_value_regexp
        if obfuscator:
            self._builder.add_or_update_config(OBFUSCATOR_CONFIG, {"obfuscator": obfuscator})
        _, diagnostics = self._builder.add_or_update_config(ASM_DD_DEFAULT, ruleset_json_str)
        self._handle = self._builder.build()
        self._cached_version = ""
        self._asm_dd_cache = {ASM_DD_DEFAULT}
        self._set_info(diagnostics, "init")
        self._default_ruleset = ruleset_json_str
        self._rc_products: dict[str, set[str]] = {}
        self._rc_products_str: str = ""
        self._rc_updates: int = 0
        self._lifespan: int = 0

    @property
    def required_data(self) -> list[str]:
        return self._handle.known_addresses() if self._handle is not None else []

    def _set_info(self, diagnostics: dict[str, Any], action: str) -> None:
        rules = diagnostics.get("rules", {})
        errors_result = rules.get("errors", {})
        version = diagnostics.get("ruleset_version", self._cached_version)
        self._cached_version = version
        for key, value in diagnostics.items():
            if isinstance(value, dict):
                if error := value.get("error", False):
                    _report_waf_error(action, key, error, version, True)
                elif errors := value.get("errors", False):
                    _report_waf_error(action, key, errors, version, False)
        self._info = DDWaf_info(
            len(rules.get("loaded", [])),
            len(rules.get("failed", [])),
            json.dumps(errors_result, separators=(",", ":")) if errors_result else "",
            version,
        )

    @property
    def info(self) -> DDWaf_info:
        return self._info

    def update_rules(
        self, removals: Sequence[tuple[str, str]], updates: Sequence[tuple[str, str, DDWafInputType]]
    ) -> bool:
        """update the rules of the WAF instance. return False if an error occurs."""
        # ctypes releases the GIL, and libddwaf requires external synchronization for builder access.
        # Keep native operations and their Python-side bookkeeping in the same critical section.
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
                        # we need to remove the default ruleset before adding the new one
                        ok &= self._builder.remove_config(ASM_DD_DEFAULT)
                        self._asm_dd_cache.discard(ASM_DD_DEFAULT)
                    self._asm_dd_cache.add(path)
                res, diagnostics = self._builder.add_or_update_config(path, rules)
                self._set_info(diagnostics, "update")
                ok &= res
                if not res:
                    self._rc_products[product].discard(path)
                    if product == "ASM_DD":
                        self._asm_dd_cache.discard(path)
            if not self._asm_dd_cache:
                # we need to add the default ruleset back
                res, diagnostics = self._builder.add_or_update_config(ASM_DD_DEFAULT, self._default_ruleset)
                ok &= res
                self._set_info(diagnostics, "update")
                self._asm_dd_cache.add(ASM_DD_DEFAULT)
            new_handle = self._builder.build()
            self._rc_products_str = ",".join(f"{p}:{len(v)}" for p, v in sorted(self._rc_products.items()) if v)
            if new_handle is not None:
                self._handle = new_handle
                self._rc_updates += 1
            return ok

    def new_context(self) -> tuple[Optional[DDWafContext], str]:
        """Create the WAF context of a request, and describe the configuration it runs with."""
        # Read once: update_rules() may replace it concurrently.
        handle = self._handle
        if handle is None:
            return None, ""
        self._lifespan += 1
        # Not the default lock of the bindings, which is a gevent one if they are loaded after monkey-patching.
        ctx = handle.new_context(lock_factory=threads.Lock)
        if ctx is None:
            return None, ""
        return ctx, f"[{self._rc_products_str}] u:{self._rc_updates} r:{self._lifespan}"

    @property
    def initialized(self) -> bool:
        return self._handle is not None
