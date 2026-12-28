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
from typing import TypeVar

from .ddwaf_types import DDWAF_RET_CODE
from .ddwaf_types import DEFAULT_ALLOCATOR
from .ddwaf_types import DDWaf_info
from .ddwaf_types import DDWaf_result
from .ddwaf_types import DDWafInputType
from .ddwaf_types import _observator
from .ddwaf_types import ddwaf_builder
from .ddwaf_types import ddwaf_builder_add_or_update_config
from .ddwaf_types import ddwaf_builder_build_instance
from .ddwaf_types import ddwaf_builder_destroy
from .ddwaf_types import ddwaf_builder_get_config_paths
from .ddwaf_types import ddwaf_builder_init
from .ddwaf_types import ddwaf_builder_remove_config
from .ddwaf_types import ddwaf_context
from .ddwaf_types import ddwaf_context_destroy
from .ddwaf_types import ddwaf_context_eval
from .ddwaf_types import ddwaf_context_init
from .ddwaf_types import ddwaf_destroy
from .ddwaf_types import ddwaf_handle
from .ddwaf_types import ddwaf_known_addresses
from .ddwaf_types import ddwaf_object
from .ddwaf_types import ddwaf_object_free
from .ddwaf_types import ddwaf_subcontext
from .ddwaf_types import ddwaf_subcontext_destroy
from .ddwaf_types import ddwaf_subcontext_eval
from .ddwaf_types import ddwaf_subcontext_init


ASM_DD_DEFAULT = "ASM_DD/default"
OBFUSCATOR_CONFIG = "obfuscator/config"
DEFAULT_WAF_TIMEOUT_MS = 5.0

OnErrorCallback = Callable[[str, str, Any, str, bool], None]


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


_RunnableT = TypeVar("_RunnableT", bound="_RunnableContext")


class _RunnableContext:
    """Base for libddwaf evaluation contexts (`DDWafContext` and `DDWafSubContext`)."""

    _raw: ctypes.c_void_p
    _lock: LockLike

    def _eval_raw(self, raw: ctypes.c_void_p, data: ddwaf_object, result: ddwaf_object, timeout_us: int) -> int:
        raise NotImplementedError

    def _destroy_raw(self, raw: ctypes.c_void_p) -> None:
        raise NotImplementedError

    def run(self, data: DDWafInputType, timeout_ms: float = DEFAULT_WAF_TIMEOUT_MS) -> DDWaf_result:
        start = time.monotonic()
        if not self._raw:
            return DDWaf_result.empty((time.monotonic() - start) * 1e6)

        observator = _observator()
        wrapper = ddwaf_object(data, observator=observator)
        with ddwaf_object() as result_obj:
            with self._lock:
                if not self._raw:
                    ddwaf_object_free(wrapper)
                    return DDWaf_result.empty((time.monotonic() - start) * 1e6)
                error = self._eval_raw(self._raw, wrapper, result_obj, int(timeout_ms * 1000))
            # Input ownership after eval (ddwaf.h): OK/MATCH -> context owns it (freed on context
            # destroy); INVALID_OBJECT(-2) -> libddwaf already freed it (don't read/free);
            # INVALID_ARGUMENT(-1) -> not taken, free here; INTERNAL(-3) -> undefined, leave alone.
            # Leave it alone on exceptions too: a signal handler can raise once the eval is done.
            if error == DDWAF_RET_CODE.DDWAF_ERR_INVALID_ARGUMENT:
                ddwaf_object_free(wrapper)
            return DDWaf_result.from_waf_output(error, result_obj.struct, (time.monotonic() - start) * 1e6, observator)

    def close(self) -> None:
        with self._lock:
            raw = self._raw
            self._raw = ctypes.c_void_p()
        if raw:
            try:
                self._destroy_raw(raw)
            except TypeError:
                pass

    def __enter__(self: _RunnableT) -> _RunnableT:
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        self.close()

    def __del__(self) -> None:
        if self._raw:
            try:
                self._destroy_raw(self._raw)
            except TypeError:
                pass

    def __bool__(self) -> bool:
        return bool(self._raw)


class DDWafSubContext(_RunnableContext):
    # Subcontexts (libddwaf 2.0) evaluate non-persisting RASP data, inheriting the parent
    # context's persistent data. In v2.0 a subcontext is independent of its parent context (the
    # context may be destroyed first; shared objects are reference counted), so we don't need to
    # keep a reference to the parent. Own lock to serialize eval/destroy on the same subcontext.
    def __init__(self, subctx: ddwaf_subcontext, lock: Optional[LockLike] = None) -> None:
        self._raw = subctx
        self._lock: LockLike = lock if lock is not None else _default_lock_factory()

    def _eval_raw(self, raw: ctypes.c_void_p, data: ddwaf_object, result: ddwaf_object, timeout_us: int) -> int:
        return ddwaf_subcontext_eval(raw, data, DEFAULT_ALLOCATOR, result, timeout_us)

    def _destroy_raw(self, raw: ctypes.c_void_p) -> None:
        if ddwaf_subcontext_destroy is not None:
            ddwaf_subcontext_destroy(raw)


class DDWafContext(_RunnableContext):
    def __init__(self, ctx: ddwaf_context, lock_factory: LockFactory = _default_lock_factory) -> None:
        self._raw = ctx
        self.rc_products: str = ""
        self._lock_factory: LockFactory = lock_factory
        # Serializes concurrent ddwaf_context_eval calls on the same context: ctypes releases the
        # GIL, so thread-pool workers and the event loop can hit a shared context at once, which
        # libddwaf does not allow.
        self._lock: LockLike = lock_factory()

    def _eval_raw(self, raw: ctypes.c_void_p, data: ddwaf_object, result: ddwaf_object, timeout_us: int) -> int:
        return ddwaf_context_eval(raw, data, DEFAULT_ALLOCATOR, result, timeout_us)

    def _destroy_raw(self, raw: ctypes.c_void_p) -> None:
        if ddwaf_context_destroy is not None:
            ddwaf_context_destroy(raw)

    def new_subcontext(self) -> Optional[DDWafSubContext]:
        """Create a fresh subcontext from this context.

        Subcontexts inherit the context's persistent data while evaluating non-persisting data
        (such as RASP). Creating one derives from the parent, so init is serialized under the
        parent context lock.
        """
        with self._lock:
            if not self._raw:
                return None
            raw = ddwaf_subcontext_init(self._raw)
        if not raw:
            return None
        return DDWafSubContext(raw, lock=self._lock_factory())


class DDWafHandle:
    """Compiled ruleset. Threads can share it to create contexts."""

    # No close(): destroying the handle while another thread is in new_context() would be a use
    # after free. Dropping the last reference is what makes the destruction safe.

    def __init__(self, handle: ddwaf_handle) -> None:
        self.handle: ddwaf_handle = handle

    def known_addresses(self) -> list[str]:
        """Addresses the ruleset reads. Not thread-safe: libddwaf computes them on the first call."""
        size = ctypes.c_uint32()
        obj = ddwaf_known_addresses(self.handle, size)
        return [obj[i].decode("UTF-8") for i in range(size.value)]

    def new_context(self, lock_factory: LockFactory = _default_lock_factory) -> Optional[DDWafContext]:
        """Create an evaluation context. Its lock, and those of its subcontexts, come from `lock_factory`."""
        raw = ddwaf_context_init(self.handle, DEFAULT_ALLOCATOR)
        if not raw:
            return None
        return DDWafContext(raw, lock_factory=lock_factory)

    def __del__(self) -> None:
        if self.handle and ddwaf_destroy is not None:
            try:
                ddwaf_destroy(self.handle)
            except TypeError:
                pass

    def __bool__(self) -> bool:
        return bool(self.handle)


class DDWafBuilder:
    def __init__(self, builder: ddwaf_builder) -> None:
        self.builder: ddwaf_builder = builder

    def __del__(self) -> None:
        if self.builder and ddwaf_builder_destroy is not None:
            try:
                ddwaf_builder_destroy(self.builder)
            except TypeError:
                pass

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
    def __init__(
        self,
        ruleset_json_str: bytes,
        obfuscation_parameter_key_regexp: bytes,
        obfuscation_parameter_value_regexp: bytes,
        *,
        lock_factory: LockFactory = _default_lock_factory,
        builder_lock_factory: Optional[LockFactory] = None,
        on_error: Optional[OnErrorCallback] = None,
    ) -> None:
        diagnostics = ddwaf_object()
        ruleset_map_object = ddwaf_object.from_json_bytes(ruleset_json_str)
        if not ruleset_map_object:
            raise ValueError("Invalid ruleset provided to DDWaf constructor")
        self._lock_factory: LockFactory = lock_factory
        self._on_error = on_error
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
        self._default_ruleset = ruleset_map_object
        self._rc_products: dict[str, set[str]] = {}
        self._rc_products_str: str = ""
        self._rc_updates: int = 0
        self._lifespan: int = 0

    @property
    def required_data(self) -> list[str]:
        return self._handle.known_addresses() if self._handle else []

    def _set_info(self, diagnostics: ddwaf_object, action: str) -> None:
        try:
            info_struct: dict[str, Any] = diagnostics.struct or {}  # type: ignore
        finally:
            ddwaf_object_free(diagnostics)
        rules = info_struct.get("rules", {})
        errors_result = rules.get("errors", {})
        version = info_struct.get("ruleset_version", self._cached_version)
        self._cached_version = version
        if self._on_error is not None:
            for key, value in info_struct.items():
                if isinstance(value, dict):
                    if error := value.get("error", False):
                        self._on_error(action, key, error, self._cached_version, True)
                    elif errors := value.get("errors", False):
                        self._on_error(action, key, errors, self._cached_version, False)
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
        # Keep the DDWafHandle wrapper alive in a local for the full ddwaf_context_init call:
        # ctypes releases the GIL, so a concurrent update_rules() replacing self._handle could
        # otherwise drop the last ref and invoke ddwaf_destroy() mid-init.
        handle = self._handle
        if not handle:
            return None
        self._lifespan += 1
        ctx = handle.new_context(self._lock_factory)
        if ctx is not None:
            ctx.rc_products = f"[{self._rc_products_str}] u:{self._rc_updates} r:{self._lifespan}"
        return ctx

    @property
    def initialized(self) -> bool:
        return bool(self._handle)

    def __del__(self) -> None:
        if hasattr(self, "_default_ruleset"):
            ddwaf_object_free(self._default_ruleset)
