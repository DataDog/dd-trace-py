from _thread import allocate_lock as _default_lock_factory
from collections.abc import Callable
import ctypes
import time
from types import TracebackType
from typing import Any
from typing import Optional
from typing import Protocol
from typing import TypeVar
from typing import Union

from .ddwaf_types import DDWAF_RET_CODE
from .ddwaf_types import DEFAULT_ALLOCATOR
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


DEFAULT_WAF_TIMEOUT_MS = 5.0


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
    """Mutable set of configurations, keyed by path, that handles are built from.

    Not thread-safe: libddwaf requires callers to serialize every access to a builder.
    """

    def __init__(self) -> None:
        self.builder: ddwaf_builder = ddwaf_builder_init()

    def add_or_update_config(self, path: str, config: Union[bytes, DDWafInputType]) -> tuple[bool, dict[str, Any]]:
        """Load a configuration, given as JSON bytes or as a Python structure.

        Returns whether libddwaf accepted it, and its diagnostics. Raises ValueError on malformed JSON.
        """
        if isinstance(config, bytes):
            config_object = ddwaf_object.from_json_bytes(config)
            if config_object is None:
                raise ValueError(f"Invalid JSON in WAF configuration {path!r}")
        else:
            config_object = ddwaf_object.create_without_limits(config)
        bin_path = path.encode()
        # The builder copies the configuration, so the source can be freed right after.
        with config_object, ddwaf_object() as diagnostics:
            ok = ddwaf_builder_add_or_update_config(self.builder, bin_path, len(bin_path), config_object, diagnostics)
            decoded: Any = diagnostics.struct
        return ok, decoded or {}

    def remove_config(self, path: str) -> bool:
        """Remove a configuration. Returns False if there was none at this path."""
        bin_path = path.encode()
        return ddwaf_builder_remove_config(self.builder, bin_path, len(bin_path))

    def config_paths_count(self, path_filter: str) -> int:
        """Number of loaded configurations whose path matches the `path_filter` regex."""
        bin_filter = path_filter.encode()
        return ddwaf_builder_get_config_paths(self.builder, None, bin_filter, len(bin_filter))

    def build(self) -> Optional[DDWafHandle]:
        """Compile the current configurations. Returns None if they do not make a usable ruleset."""
        raw = ddwaf_builder_build_instance(self.builder)
        return DDWafHandle(raw) if raw else None

    def __del__(self) -> None:
        if self.builder and ddwaf_builder_destroy is not None:
            try:
                ddwaf_builder_destroy(self.builder)
            except TypeError:
                pass

    def __bool__(self) -> bool:
        return bool(self.builder)
