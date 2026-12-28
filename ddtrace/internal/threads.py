from _queue import Empty
from _queue import SimpleQueue
from _thread import get_ident as _get_ident
import atexit
import threading as _threading
from time import monotonic_ns
from types import ModuleType
import typing as t

from ddtrace.internal import forksafe
from ddtrace.internal.locks import Lock
from ddtrace.internal.locks import RLock
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.native import _threads
from ddtrace.internal.native._threads import PERIODIC_STOP
from ddtrace.internal.native._threads import PeriodicThread as _PeriodicThread
from ddtrace.internal.native._threads import periodic_threads


log = get_logger(__name__)


__all__ = [
    "Empty",
    "Lock",
    "Thread",
    "PeriodicThread",
    "RLock",
    "Event",
    "SimpleQueue",
    "current_thread",
    "is_main_thread",
    "get_ident",
    "local",
    "original_Event",
    "original_local",
]


# The objects from the copy of threading ddtrace was loaded with. Unlike the
# application's copy, they are never monkey-patched, so they always refer to OS
# threads.
original_Event = _threading.Event
original_local = _threading.local

# Module cloning makes the application import a copy of threading distinct from
# the one ddtrace was loaded with, and only the former knows about the threads
# the application starts, and is the one that gets monkey-patched. Follow it
# once it is imported. Until then use ours, rather than importing threading from
# wherever we are, which could be one of our own threads. Attributes are looked
# up on each call because patching happens after the module has been imported.
_app_threading = _threading

# The identifier of the current OS thread. Unlike the one of the application's copy of _thread, it is never
# monkey-patched, so it is not a greenlet identifier.
get_ident = _get_ident

# The main thread is the one that loaded ddtrace. On Python < 3.13, the
# application's copy of threading takes the thread that imports it as the main
# one, which might not be.
_main_thread_ident = _threading.main_thread().ident


def _on_threading_imported(threading: ModuleType) -> None:
    global _app_threading

    # Same module, as far as typing is concerned.
    _app_threading = t.cast(t.Any, threading)


def register_threading_hook() -> None:
    """Register the import hook that follows the application's copy of threading.

    Only the bootstrap enables module cloning, which is what gives the application a copy of
    threading distinct from ours, and it registers this hook when it does. Registering it here
    unconditionally would install the module watchdog, a process-wide import hook, in every
    process that imports this module without the tracer (e.g. the extracted testing package).
    """
    ModuleWatchdog.register_module_hook("threading", _on_threading_imported)


if ModuleWatchdog.is_installed():
    # With the watchdog installed, cloning may give the application its own copy of threading
    # at any time: follow it. Without it there is no cloning, so the copy imported above is the
    # application's and no hook is needed.
    register_threading_hook()


def current_thread() -> _threading.Thread:
    """The current thread, as known to the application."""
    return _app_threading.current_thread()


def is_main_thread() -> bool:
    """Whether the current OS thread is the main one, e.g. to install signal handlers."""
    return _get_ident() == _main_thread_ident


def Event() -> _threading.Event:
    """An event from the application's threading, e.g. to wait in application code."""
    return _app_threading.Event()


def local() -> _threading.local:
    """Thread-local storage from the application's threading, e.g. for per-request state."""
    return _app_threading.local()


# Forking state management. This is a barrier to either prevent new threads
# from being started while forking, or to allow a thread to be started
# completely if a fork comes in the middle of it. The forksafe hooks are
# serialized, so at most one fork is in progress at any time.
_forking = False
_forking_lock = Lock()


class BoundMethod(t.Protocol):
    __self__: t.Any

    def __call__(self) -> None: ...


# List of threads that have requested to be started while forking. These will
# be started after the fork is complete.
_threads_to_start_after_fork: list[BoundMethod] = []


class ExitHooks:
    """The exit sequence of the periodic threads, which replaces the exit hook of the native threads module."""

    def __init__(self) -> None:
        self._after_threads_stopped: list[t.Callable[[], None]] = []

    def register_after_threads_stopped(self, func: t.Callable[[], None]) -> None:
        """Register a function to run at exit, right after the periodic threads have been stopped and joined.

        Use it to handle what those threads produced while stopping, which a function registered with
        ``ddtrace.internal.atexit.register`` runs too early for.
        """
        self._after_threads_stopped.append(func)

    def unregister_after_threads_stopped(self, func: t.Callable[[], None]) -> None:
        try:
            self._after_threads_stopped.remove(func)
        except ValueError:
            pass

    def __call__(self) -> None:
        _threads._at_exit()  # Stops and joins the periodic threads.
        for func in list(self._after_threads_stopped):
            try:
                func()
            except Exception:
                log.debug("failed to run %r after the threads stopped", func, exc_info=True)


exit_hooks = ExitHooks()
# The native module registered its hook when it was first imported. Replace it, so that the order is explicit.
atexit.unregister(_threads._at_exit)
atexit.register(exit_hooks)


def _safe_restart(start: t.Callable[[], None]) -> t.Optional[Exception]:
    """Invoke a post-fork thread-start callable, returning resource errors instead of raising.

    The native layer translates pthread_create failures (EAGAIN, ENOMEM) into
    OSError. Post-fork restart is triggered automatically by forksafe hooks —
    there is no explicit caller that can handle the error, so losing a
    periodic thread to resource exhaustion must not crash the host.
    Explicit start() calls let OSError propagate so the caller can react.
    The error is returned rather than logged so the caller can log it after
    releasing _forking_lock.
    """
    try:
        start()
    except Exception as e:
        return e
    return None


class PeriodicThread(_PeriodicThread):
    """A fork-safe periodic thread."""

    __autorestart__ = True

    def start(self) -> None:
        with _forking_lock:
            # We cannot start a new thread while we are forking, because we are
            # trying to stop them all. In that case, we take note of the thread
            # and start it after the fork.
            if not _forking:
                super().start()
            else:
                _threads_to_start_after_fork.append(t.cast(BoundMethod, super().start))

    def shut_down(self) -> None:
        """Stop the thread, which then runs its shutdown callback.

        A thread that a fork stopped waits for ThreadRestartTimer, which restarts it only to run the shutdown
        callback. Restart it now instead, so that callers that join it, e.g. at exit, see the callback run even when
        the process exits before the timer runs.
        """
        self.stop()
        with _forking_lock:
            if not _forking and self in _threads_to_restart_after_fork:
                _threads_to_restart_after_fork.discard(self)
                self._after_fork(force=True)

    def cancel_if_not_started(self) -> bool:
        """Return True if the thread is not running, cancelling any start deferred by a fork so it never runs.

        ThreadRestartTimer runs deferred starts under _forking_lock, so holding it here makes the check and the
        cancellation atomic: the thread cannot start in between.
        """
        with _forking_lock:
            if self.is_started():
                return False

            _threads_to_start_after_fork[:] = [s for s in _threads_to_start_after_fork if s.__self__ is not self]
            return True


class Thread(PeriodicThread):
    """A fork-safe thread."""

    # A one-shot thread runs its target exactly once, ever. _before_fork()
    # joins it to completion before the fork happens, so by the time restart
    # decisions are made it has already done its job. __autorestart__ = False
    # stops the child from restarting it; the parent path also skips it
    # explicitly (see ThreadRestartTimer._restart_threads) since force=True
    # there bypasses __autorestart__ by design for genuinely periodic threads.
    __autorestart__ = False

    def __init__(self, target: t.Callable[[], None], name: t.Optional[str] = None) -> None:
        super().__init__(0.0, self._run_once, name=name, no_wait_at_start=True)
        self._target = target

    def _run_once(self) -> object:
        self._target()
        return PERIODIC_STOP


# Set of running periodic threads that need to be restarted after a fork.
_threads_to_restart_after_fork: set[_PeriodicThread] = set()


# A typical scenario is that of forking worker threads in a loop. For the
# parent process, this would mean having to stop and restart the threads in
# between forks, which is not ideal. Instead, we can use a timer to restart
# the threads after a certain amount of time has passed since the last fork.
# This way, we can avoid stopping and restarting the threads in between forks.
class ThreadRestartTimer(PeriodicThread):
    __timeout__ = int(1e8)  # nanoseconds

    _instance: t.Optional["ThreadRestartTimer"] = None
    _timestamp = 0

    def __init__(self, force_restart: bool = True):
        self._force_restart = force_restart
        super().__init__(self.__timeout__ / 1e9, self._restart_threads, name=f"{__name__}:{self.__class__.__name__}")

    def _restart_threads(self) -> None:
        # Restart the threads after we have stopped calling fork for a while.
        # Errors are logged only after _forking_lock is released: a log handler
        # (e.g. telemetry log forwarding) can take a lock whose holder is itself
        # waiting for _forking_lock, such as a thread stopping a periodic service.
        # Each entry is (failed_after_fork_restart, thread name, error).
        errors: list[tuple[bool, str, Exception]] = []
        try:
            self._restart_threads_locked(errors)
        finally:
            for restarting, name, error in errors:
                if restarting:
                    log.error("failed to restart periodic thread %s after fork: %s", name, error)
                else:
                    log.error("failed to start periodic thread %s: %s", name, error)

    def _restart_threads_locked(self, errors: list[tuple[bool, str, Exception]]) -> None:
        with _forking_lock:
            # If we are forking, we will try again later.
            if _forking:
                return

            # If we haven't have calls to fork for a while, we can restart the
            # threads. This way we avoid stopping and restarting the threads
            # in between forks.
            if monotonic_ns() >= self._timestamp:  # 100ms
                for thread in _threads_to_restart_after_fork.copy():
                    if isinstance(thread, ThreadRestartTimer):
                        # Skip any ThreadRestartTimer instance,
                        # to avoid restarting orphaned timer instances that were
                        # caught in periodic_threads during a fork.
                        continue
                    if isinstance(thread, Thread):
                        # One-shot threads already ran to completion during
                        # _before_fork()'s join. force=True below bypasses
                        # __autorestart__, so they must be excluded explicitly
                        # to avoid re-running their target in the parent.
                        continue
                    log.debug("Restarting thread %s after fork", thread.name)
                    try:
                        thread._after_fork(force=self._force_restart)
                    except Exception as e:
                        errors.append((True, thread.name, e))
                _threads_to_restart_after_fork.clear()

                for thread_start in _threads_to_start_after_fork:
                    if not self._force_restart and not thread_start.__self__.__autorestart__:
                        # The start() call was queued while forking, so the thread never
                        # actually ran in the parent. Same __autorestart__ contract as
                        # above: don't start it in the child either.
                        continue
                    log.debug("Starting thread %s after fork", thread_start.__self__.name)
                    error = _safe_restart(thread_start)
                    if error is not None:
                        errors.append((False, thread_start.__self__.name, error))
                _threads_to_start_after_fork.clear()

                # We no longer need this thread so we clear it.
                self.clear()

    @classmethod
    def clear(cls):
        """Clear the timer and stop it if it is running."""
        if cls._instance is not None:
            cls._instance.stop()
            cls._instance = None

    @classmethod
    def touch(cls):
        """Set the new expiration time for the timer."""
        cls._timestamp = monotonic_ns() + cls.__timeout__

    @classmethod
    def set(cls, force_restart: bool = True):
        """Set the timer to restart the threads after a fork."""
        if cls._instance is None:
            cls._instance = cls(force_restart=force_restart)
            cls._instance.start()
        else:
            cls._instance._force_restart = force_restart
            # We have already created the timer, so we let the forksafe logic
            # handle the restart instead of creating a new instance.
            cls._instance._after_fork()


@forksafe.register
def _after_fork_child():
    global _forking

    _forking = False

    # Clean up child-ineligible workers now and remove them from the pending set.
    # A nested fork may promote the timer to the parent-side force policy, which must only apply
    # to workers that were actually running in that intermediate parent.
    for thread in _threads_to_restart_after_fork.copy():
        if not getattr(thread, "__autorestart__", True):
            log.debug("Cleaning up non-restartable thread %s after fork in child", thread.name)
            try:
                thread._after_fork()
            except Exception as e:
                log.error("failed to clean up periodic thread %s after fork: %s", thread.name, e)
            finally:
                _threads_to_restart_after_fork.discard(thread)

    # Process managers can close inherited file descriptors after Python's at-fork callbacks
    # return. Delay autorestarting periodic threads so none of them rebuilds a native runtime
    # before that cleanup completes. ThreadRestartTimer forces eligible child threads to restart
    # after the same 100 ms quiet period used for parent-side fork storms. force_restart=False
    # makes _restart_threads() respect __autorestart__ for both the pending-restart and
    # pending-start threads, same as the immediate child-side restart used to.
    if _threads_to_restart_after_fork or _threads_to_start_after_fork:
        ThreadRestartTimer.set(force_restart=False)


@forksafe.register_after_parent
def _after_fork_parent() -> None:
    global _forking

    _forking = False

    if _threads_to_restart_after_fork or _threads_to_start_after_fork:
        ThreadRestartTimer.set()


@forksafe.register_before_fork
def _before_fork() -> None:
    global _threads_to_restart_after_fork, _forking_lock, _forking

    ThreadRestartTimer.touch()

    with _forking_lock:
        _forking = True

    # Take note of all the periodic threads that are running and will need to be
    # restarted.
    _threads_to_restart_after_fork.update(periodic_threads.values())

    # Stop all the periodic threads that are still running, without executing
    # the shutdown methods, if any. This ensures that we can stop the threads
    # more promptly.
    for thread in _threads_to_restart_after_fork:
        log.debug("Stopping thread %s before fork", thread.name)
        thread._before_fork()

    # Join all the threads to ensure they are stopped before the fork.
    for thread in _threads_to_restart_after_fork:
        log.debug("Joining thread %s before fork", thread.name)
        thread.join()
