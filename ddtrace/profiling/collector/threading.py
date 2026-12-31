from types import ModuleType
import typing

from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading as ddtrace_threading
from ddtrace.internal.datadog.profiling import stack
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._threads import periodic_threads
from ddtrace.internal.settings.profiling import config
from ddtrace.profiling._threading import get_thread_by_id

from . import _lock


log = get_logger(__name__)


class _ProfiledThreadingLock(_lock._ProfiledLock):
    pass


class _ProfiledThreadingRLock(_lock._ProfiledLock):
    pass


class _ProfiledThreadingSemaphore(_lock._ProfiledLock):
    pass


class _ProfiledThreadingBoundedSemaphore(_lock._ProfiledLock):
    pass


class _ProfiledThreadingCondition(_lock._ProfiledLock):
    pass


class _ThreadingLockCollectorBase(_lock.LockCollector):
    def __init__(self, *args: typing.Any, module: ModuleType, **kwargs: typing.Any) -> None:
        # The threading module is passed in. It is imported at startup, and importing threading there would
        # load it before the application can e.g. monkey-patch it with gevent.
        # Importing it on construction is not safe either, as collectors are created while holding the
        # service lock, and the import could wait for another thread that holds the threading module lock while
        # waiting for the service lock, which would deadlock.
        type(self).MODULE = module
        super().__init__(*args, **kwargs)


class ThreadingLockCollector(_ThreadingLockCollectorBase):
    """Record threading.Lock usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledThreadingLock] = _ProfiledThreadingLock
    PATCHED_LOCK_NAME: str = "Lock"


class ThreadingRLockCollector(_ThreadingLockCollectorBase):
    """Record threading.RLock usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledThreadingRLock] = _ProfiledThreadingRLock
    PATCHED_LOCK_NAME: str = "RLock"


class ThreadingSemaphoreCollector(_ThreadingLockCollectorBase):
    """Record threading.Semaphore usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledThreadingSemaphore] = _ProfiledThreadingSemaphore
    PATCHED_LOCK_NAME: str = "Semaphore"


class ThreadingBoundedSemaphoreCollector(_ThreadingLockCollectorBase):
    """Record threading.BoundedSemaphore usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledThreadingBoundedSemaphore] = _ProfiledThreadingBoundedSemaphore
    PATCHED_LOCK_NAME: str = "BoundedSemaphore"


class ThreadingConditionCollector(_ThreadingLockCollectorBase):
    """Record threading.Condition usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledThreadingCondition] = _ProfiledThreadingCondition
    PATCHED_LOCK_NAME: str = "Condition"


# Latest hook installed for each Thread method, keyed by method name.
_installed_thread_hooks: dict[str, typing.Callable[..., None]] = {}

# Method names whose hook is currently running in this thread.
_active_thread_hooks = ddtrace_threading.local()


def _install_thread_hook(name: str, after: typing.Callable[[ddtrace_threading.Thread], None]) -> None:
    Thread = ddtrace_threading.Thread
    original = typing.cast(typing.Callable[..., None], getattr(Thread, name))
    # The hooks are never removed, so installing them again on every profiler restart would nest
    # another layer of wrappers around each thread start and exit.
    if original is _installed_thread_hooks.get(name):
        return

    def hook(self: ddtrace_threading.Thread, *args: typing.Any, **kwargs: typing.Any) -> None:
        # Another library may have wrapped a previous hook, which then stays in the call chain beneath the new one.
        # Only the outermost hook of the call chain acts so that each thread is registered and unregistered once.
        # This is decided per call, because a thread that started before a restart only has the previous hooks
        # in its call chain.
        if getattr(_active_thread_hooks, name, False):
            original(self, *args, **kwargs)
            return

        setattr(_active_thread_hooks, name, True)
        try:
            original(self, *args, **kwargs)
        finally:
            setattr(_active_thread_hooks, name, False)

        after(self)

    _installed_thread_hooks[name] = hook
    setattr(Thread, name, hook)


def _is_ddtrace_periodic_thread(thread_id: int) -> bool:
    # threading.current_thread() on a periodic thread, e.g. from logging, registers a _DummyThread for it.
    return thread_id in periodic_threads


def _register_thread(thread: ddtrace_threading.Thread) -> None:
    if thread.ident is not None and thread.native_id is not None and not _is_ddtrace_periodic_thread(thread.ident):
        # CPython calls _set_native_id before setting the started event, so an exception here
        # would make Thread.start block forever.
        try:
            stack.register_thread(thread.ident, thread.native_id, thread.name)
        except Exception:
            log.debug("[profiling] Failed to register thread %r with the stack profiler", thread.ident, exc_info=True)


def _unregister_thread(thread: ddtrace_threading.Thread) -> None:
    if thread.ident is not None:
        stack.unregister_thread(thread.ident)


def _install_thread_hooks() -> None:
    _install_thread_hook("_set_native_id", _register_thread)
    _install_thread_hook("_bootstrap_inner", _unregister_thread)


@forksafe.register
def _refresh_native_id_after_fork() -> None:
    # Python does this itself only from 3.13, and only when it runs its own fork hooks, which it does not in uWSGI
    # workers. Otherwise, init_stack would register the forking thread with the native id it had in the parent when
    # another thread starts the profiler in the child, and its CPU time would be missing.
    thread = get_thread_by_id(ddtrace_threading.get_ident())
    if thread is not None:
        typing.cast(typing.Any, thread)._native_id = ddtrace_threading.get_native_id()


# Also patch threading.Thread so echion can track thread lifetimes
def init_stack() -> None:
    if (config.install or config.stack.enabled) and stack.is_available:
        from ddtrace.profiling._threading import get_thread_native_id

        # The hooks take native locks, so the fork cleanup must be in
        # place before the sampler starts.
        stack.register_fork_cleanup()
        _install_thread_hooks()

        # Instrument any living threads
        for thread_id, thread in ddtrace_threading._active.items():  # type: ignore[attr-defined]
            if not _is_ddtrace_periodic_thread(thread_id):
                stack.register_thread(thread_id, get_thread_native_id(thread_id), thread.name)

        # Import _faulthandler to ensure faulthandler.enable wrapper is initialised.
        # This reinstalls our SIGSEGV handler when faulthandler overwrites it.
        # Import _asyncio to ensure asyncio post-import wrappers are initialised
        from ddtrace.profiling import _asyncio  # noqa: F401
        from ddtrace.profiling import _faulthandler  # noqa: F401

        _asyncio.link_existing_loop_to_current_thread()
