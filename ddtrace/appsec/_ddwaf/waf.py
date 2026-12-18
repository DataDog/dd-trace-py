from _thread import allocate_lock as _default_lock_factory
from collections.abc import Callable
from collections.abc import Sequence
import ctypes
import json
import time
from types import TracebackType
from typing import Any
from typing import Optional
from typing import Protocol
from typing import Union

from ddtrace.appsec._constants import DEFAULT
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_RET_CODE
from ddtrace.appsec._ddwaf.ddwaf_types import DEFAULT_ALLOCATOR
from ddtrace.appsec._ddwaf.ddwaf_types import DDWafInputType
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder_add_or_update_config
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder_build_instance
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder_destroy
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder_get_config_paths
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder_init
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_builder_remove_config
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_context
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_context_destroy
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_context_eval
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_context_init
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_destroy
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_handle
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_known_addresses
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_object
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_object_free
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_subcontext
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_subcontext_destroy
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_subcontext_eval
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_subcontext_init
from ddtrace.appsec._metrics import report_error
from ddtrace.appsec._utils import DDWaf_info
from ddtrace.appsec._utils import DDWaf_result
from ddtrace.appsec._utils import _observator
from ddtrace.internal.logger import get_logger
from ddtrace.internal.remoteconfig import PayloadType


LOGGER = get_logger(__name__)


ASM_DD_DEFAULT = "ASM_DD/default"
OBFUSCATOR_CONFIG = "obfuscator/config"


class LockLike(Protocol):
    def __enter__(self) -> Any: ...
    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
        /,
    ) -> Any: ...


LockFactory = Callable[[], LockLike]


class DDWafHandle:
    def __init__(self, handle: ddwaf_handle) -> None:
        self.handle: ddwaf_handle = handle

    def __del__(self) -> None:
        if self.handle:
            try:
                ddwaf_destroy(self.handle)
            except TypeError:
                LOGGER.debug("Failed to free handle", exc_info=True)

    def __bool__(self) -> bool:
        return bool(self.handle)


def py_ddwaf_known_addresses(handle: DDWafHandle) -> list[str]:
    size = ctypes.c_uint32()
    obj = ddwaf_known_addresses(handle.handle, size)
    return [obj[i].decode("UTF-8") for i in range(size.value)]


class DDWafContext:
    def __init__(self, ctx: ddwaf_context, lock: Optional[LockLike] = None) -> None:
        self.ctx: ddwaf_context = ctx
        self.rc_products: str = ""
        # Serializes concurrent ddwaf_context_eval calls on the same context: ctypes releases the
        # GIL, so thread-pool workers and the event loop can hit a shared context at once, which
        # libddwaf does not allow.
        self._lock: LockLike = lock if lock is not None else _default_lock_factory()

    def __del__(self) -> None:
        if self.ctx:
            try:
                ddwaf_context_destroy(self.ctx)
            except TypeError:
                LOGGER.debug("Failed to free context", exc_info=True)

    def __bool__(self) -> bool:
        return bool(self.ctx)


class DDWafSubContext:
    # Subcontexts (libddwaf 2.0) evaluate non-persisting RASP data, inheriting the parent
    # context's persistent data. In v2.0 a subcontext is independent of its parent context (the
    # context may be destroyed first; shared objects are reference counted), so we don't need to
    # keep a reference to the parent. Own lock to serialize eval/destroy on the same subcontext.
    def __init__(self, subctx: ddwaf_subcontext, lock: Optional[LockLike] = None) -> None:
        self.subctx: ddwaf_subcontext = subctx
        self._lock: LockLike = lock if lock is not None else _default_lock_factory()

    def __del__(self) -> None:
        if self.subctx:
            try:
                ddwaf_subcontext_destroy(self.subctx)
            except TypeError:
                LOGGER.debug("Failed to free subcontext", exc_info=True)

    def __bool__(self) -> bool:
        return bool(self.subctx)


class DDWafBuilder:
    def __init__(self, builder: ddwaf_builder) -> None:
        self.builder: ddwaf_builder = builder

    def __del__(self) -> None:
        if self.builder:
            try:
                ddwaf_builder_destroy(self.builder)
            except TypeError:
                LOGGER.debug("Failed to free builder", exc_info=True)

    def __bool__(self) -> bool:
        return bool(self.builder)


def py_ddwaf_builder_init() -> DDWafBuilder:
    return DDWafBuilder(ddwaf_builder_init())


def py_add_or_update_config(builder: DDWafBuilder, path: str, config: ddwaf_object, diagnostics: ddwaf_object) -> bool:
    bin_path = path.encode()
    return ddwaf_builder_add_or_update_config(builder.builder, bin_path, len(bin_path), config, diagnostics)


def py_remove_config(builder: DDWafBuilder, path: str) -> bool:
    bin_path = path.encode()
    return ddwaf_builder_remove_config(builder.builder, bin_path, len(bin_path))


def py_ddwaf_builder_build_instance(builder: DDWafBuilder) -> DDWafHandle:
    return DDWafHandle(ddwaf_builder_build_instance(builder.builder))


def py_ddwaf_builder_get_config_paths(builder: DDWafBuilder, filter_str: str) -> int:
    return ddwaf_builder_get_config_paths(builder.builder, None, filter_str.encode(), len(filter_str))


class DDWaf:
    empty_observator = _observator()

    def __init__(
        self,
        ruleset_json_str: bytes,
        obfuscation_parameter_key_regexp: bytes,
        obfuscation_parameter_value_regexp: bytes,
        *,
        lock_factory: LockFactory = _default_lock_factory,
        builder_lock_factory: Optional[LockFactory] = None,
    ) -> None:
        diagnostics = ddwaf_object()
        ruleset_map_object = ddwaf_object.from_json_bytes(ruleset_json_str)
        if not ruleset_map_object:
            raise ValueError("Invalid ruleset provided to DDWaf constructor")
        self._lock_factory: LockFactory = lock_factory
        self._builder = py_ddwaf_builder_init()
        self._builder_lock: LockLike = (builder_lock_factory or lock_factory)()
        # libddwaf 2.0 has no ddwaf_config: obfuscator regexes are a builder config. Both keys are
        # optional (defaults apply when omitted), so only add it when a regex is set. The builder
        # copies the config, so the source can be freed right after.
        obfuscator = {}
        if obfuscation_parameter_key_regexp:
            obfuscator["key_regex"] = obfuscation_parameter_key_regexp
        if obfuscation_parameter_value_regexp:
            obfuscator["value_regex"] = obfuscation_parameter_value_regexp
        if obfuscator:
            obfuscator_config = ddwaf_object.create_without_limits({"obfuscator": obfuscator})
            obfuscator_diagnostics = ddwaf_object()
            py_add_or_update_config(self._builder, OBFUSCATOR_CONFIG, obfuscator_config, obfuscator_diagnostics)
            ddwaf_object_free(obfuscator_diagnostics)
            ddwaf_object_free(obfuscator_config)
        py_add_or_update_config(self._builder, ASM_DD_DEFAULT, ruleset_map_object, diagnostics)
        self._handle = py_ddwaf_builder_build_instance(self._builder)
        self._cached_version = ""
        self._asm_dd_cache = {ASM_DD_DEFAULT}
        self._set_info(diagnostics, "init")
        info = self.info
        if not self._handle or info.failed:
            # We keep the handle alive in case of errors, as some valid rules can be loaded
            # at the same time some invalid ones are rejected
            LOGGER.debug(
                "DDWAF.__init__: invalid rules\n ruleset: %s\nloaded:%s\nerrors:%s\n",
                ruleset_map_object.struct,
                info.failed,
                info.errors,
            )
        self._default_ruleset = ruleset_map_object
        self._rc_products: dict[str, set[str]] = {}
        self._rc_products_str: str = ""
        self._rc_updates: int = 0
        self._lifespan: int = 0

    @property
    def required_data(self) -> list[str]:
        return py_ddwaf_known_addresses(self._handle) if self._handle else []

    def _set_info(self, diagnostics: ddwaf_object, action: str) -> None:
        info_struct: dict[str, Any] = diagnostics.struct or {}  # type: ignore
        rules = info_struct.get("rules", {})
        errors_result = rules.get("errors", {})
        version = info_struct.get("ruleset_version", self._cached_version)
        self._cached_version = version
        for key, value in info_struct.items():
            if isinstance(value, dict):
                if error := value.get("error", False):
                    report_error(f"appsec.waf.error::{action}::{key}::{error}", self._cached_version, action)
                elif errors := value.get("errors", False):
                    report_error(
                        f"appsec.waf.error::{action}::{key}::{str(errors)}",
                        self._cached_version,
                        action,
                        False,
                    )
        self._info = DDWaf_info(
            len(rules.get("loaded", [])),
            len(rules.get("failed", [])),
            json.dumps(errors_result, separators=(",", ":")) if errors_result else "",
            version,
        )
        ddwaf_object_free(diagnostics)

    @property
    def info(self) -> DDWaf_info:
        return self._info

    def update_rules(
        self, removals: Sequence[tuple[str, str]], updates: Sequence[tuple[str, str, PayloadType]]
    ) -> bool:
        """update the rules of the WAF instance. return False if an error occurs."""
        # ctypes releases the GIL, and libddwaf requires external synchronization for builder access.
        # Keep native operations and their Python-side bookkeeping in the same critical section.
        with self._builder_lock:
            ok = True
            for product, path in removals:
                py_remove_config(self._builder, path)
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
                        ok &= py_remove_config(self._builder, ASM_DD_DEFAULT)
                        self._asm_dd_cache.discard(ASM_DD_DEFAULT)
                    self._asm_dd_cache.add(path)
                diagnostics = ddwaf_object()
                ruleset_object = ddwaf_object.create_without_limits(rules)
                res = py_add_or_update_config(self._builder, path, ruleset_object, diagnostics)
                self._set_info(diagnostics, "update")
                ddwaf_object_free(ruleset_object)
                ok &= res
                if not res:
                    self._rc_products[product].discard(path)
                    if product == "ASM_DD":
                        self._asm_dd_cache.discard(path)
            if not self._asm_dd_cache:
                # we need to add the default ruleset back
                diagnostics = ddwaf_object()
                ok &= py_add_or_update_config(self._builder, ASM_DD_DEFAULT, self._default_ruleset, diagnostics)
                self._set_info(diagnostics, "update")
                self._asm_dd_cache.add(ASM_DD_DEFAULT)
            new_handle = py_ddwaf_builder_build_instance(self._builder)
            self._rc_products_str = ",".join(f"{p}:{len(v)}" for p, v in sorted(self._rc_products.items()) if v)
            if new_handle:
                self._handle = new_handle
                self._rc_updates += 1
            return ok

    def _at_request_start(self) -> Optional[DDWafContext]:
        ctx = None
        # Keep the DDWafHandle wrapper alive in a local for the full ddwaf_context_init call:
        # ctypes releases the GIL, so a concurrent update_rules() replacing self._handle could
        # otherwise drop the last ref and invoke ddwaf_destroy() mid-init.
        handle = self._handle
        if handle:
            self._lifespan += 1
            ctx = DDWafContext(
                ddwaf_context_init(handle.handle, DEFAULT_ALLOCATOR),
                lock=self._lock_factory(),
            )
            ctx.rc_products = f"[{self._rc_products_str}] u:{self._rc_updates} r:{self._lifespan}"
        if not ctx:
            LOGGER.debug("DDWaf._at_request_start: failure to create the context.")
        return ctx

    def new_subcontext(self, ctx: DDWafContext) -> Optional[DDWafSubContext]:
        """Create a fresh subcontext from the per-request main context.

        Subcontexts are libddwaf 2.0's replacement for ephemeral data: they inherit the
        context's persistent data but evaluate non-persisting data (used for RASP, one
        subcontext per guarded operation). Subcontexts may then be evaluated concurrently with
        each other and with the parent context (each capsule has its own lock), but creating one
        derives from the parent, so we serialize init under the parent context lock.
        """
        if not ctx:
            return None
        with ctx._lock:
            subctx = DDWafSubContext(ddwaf_subcontext_init(ctx.ctx), lock=self._lock_factory())
        if not subctx:
            LOGGER.debug("DDWaf.new_subcontext: failure to create the subcontext.")
            return None
        return subctx

    def run(
        self,
        target: Union[DDWafContext, DDWafSubContext],
        data: DDWafInputType,
        timeout_ms: float = DEFAULT.WAF_TIMEOUT,
    ) -> DDWaf_result:
        # Single data object per call; persistence depends on the eval target chosen by the caller
        # (main context for request data, subcontext for non-persisting RASP data).
        start = time.monotonic()
        if not target:
            LOGGER.debug("DDWaf.run: dry run. no context created.")
            return DDWaf_result(0, [], {}, 0, (time.monotonic() - start) * 1e6, False, self.empty_observator, {})

        result_obj = ddwaf_object()
        observator = _observator()
        wrapper = ddwaf_object(data, observator=observator)
        if isinstance(target, DDWafSubContext):
            handle, eval_fn = target.subctx, ddwaf_subcontext_eval
        else:
            handle, eval_fn = target.ctx, ddwaf_context_eval
        with target._lock:
            error = eval_fn(handle, wrapper, DEFAULT_ALLOCATOR, result_obj, int(timeout_ms * 1000))
        # Input ownership after eval (ddwaf.h): OK/MATCH -> context owns it (freed on context
        # destroy); INVALID_OBJECT(-2) -> libddwaf already freed it (don't read/free);
        # INVALID_ARGUMENT(-1) -> not taken, free here; INTERNAL(-3) -> undefined, leave alone.
        if error < 0:
            # Log the source dict, never wrapper.struct (the wrapper may already be freed).
            LOGGER.debug("run DDWAF error: %d\ninput %s\nerror %s", error, data, self.info.errors)
            if error == DDWAF_RET_CODE.DDWAF_ERR_INVALID_ARGUMENT:
                ddwaf_object_free(wrapper)
        result = result_obj.struct
        if error == DDWAF_RET_CODE.DDWAF_ERR_INTERNAL or not isinstance(result, dict):
            # result is not valid
            ddwaf_object_free(result_obj)
            return DDWaf_result(error, [], {}, 0, 0, False, self.empty_observator, {})
        main_res = DDWaf_result(
            error,
            result["events"],  # type: ignore[arg-type]
            result["actions"],  # type: ignore[arg-type]
            result["duration"] / 1e3,  # type: ignore[operator]
            (time.monotonic() - start) * 1e6,
            result["timeout"],  # type: ignore[arg-type]
            observator,
            result["attributes"],  # type: ignore[arg-type]
            result["keep"],  # type: ignore[arg-type]
        )
        ddwaf_object_free(result_obj)
        return main_res

    @property
    def initialized(self) -> bool:
        return bool(self._handle)

    def __del__(self) -> None:
        if hasattr(self, "_default_ruleset"):
            ddwaf_object_free(self._default_ruleset)
