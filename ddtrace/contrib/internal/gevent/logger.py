"""Handles the records that ddtrace threads log under gevent on the main hub.

Module cloning shares logging with the application, so once gevent has patched threading, the logging lock and the
handler locks are gevent locks. A ddtrace thread that waits for one depends on the main thread's hub, which might
itself be waiting for that thread, e.g. to join it before a fork. Records logged off the main thread are queued
instead, and a single greenlet on the main hub handles them in order.

The ddtrace loggers are patched per instance, wherever they are created, so that nothing changes the class of a logger
and loggers of the application are left alone. The exception is the logger of logging.captureWarnings, which also gets
the warnings that ddtrace threads emit: only the records of those threads are queued there.
"""

import logging
import os
import sys
import traceback
from typing import Any
from typing import Callable
from typing import Optional
import weakref

from ddtrace.internal import forksafe
from ddtrace.internal import threads
from ddtrace.internal.locks import RLock
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.native._threads import periodic_threads


get_ident = threads.get_ident  # Not the one of gevent, which is greenlet-based once it patches _thread.

# logging.captureWarnings sends the warnings of all threads to this logger, which the application shares with ddtrace.
WARNINGS_LOGGER = "py.warnings"


class MainHubLogging:
    """Runs the logging handlers of ddtrace loggers on the main thread once gevent has a hub there."""

    # A main hub that doesn't run, e.g. busy with CPU work, makes threads log inline past this many records.
    max_records = 1000

    def __init__(self) -> None:
        self._threading_patched = False
        self._installed = False
        # The methods this install replaced on each logger, which uninstall restores.
        self._patched: weakref.WeakKeyDictionary[logging.Logger, tuple[str, ...]] = weakref.WeakKeyDictionary()
        self._get_logger: Optional[Callable[..., logging.Logger]] = None
        self._hub_init: Optional[Callable[..., None]] = None
        self._gevent_hub: Any = None
        self.reset()

    def reset(self) -> None:
        """Log inline in a fork child until a main hub runs there: the parent emits the records it had queued, and
        the child might exit with os._exit before. The thread that forked is the main thread of the child.
        """
        self._pid = os.getpid()
        self._main_thread_ident = get_ident()
        # Reentrant, since a finalizer that logs can run while the lock is held, e.g. when allocating the queue entry.
        self._lock = RLock()
        self._records: threads.SimpleQueue[tuple[logging.Logger, logging.LogRecord]] = threads.SimpleQueue()
        self._draining = False
        # The main hub, and the function that spawns the drainer on it.
        self._hub: Optional[tuple[Any, Callable[..., Any]]] = None

    def set_hub(self, hub: Any, spawn_raw: Callable[..., Any]) -> None:
        """Hand records to the hub created on the main thread, which owns the gevent locks of logging."""
        if get_ident() != self._main_thread_ident:
            return
        with self._lock:
            self._hub = (hub, spawn_raw)
            # A hub that was destroyed never runs the drainer scheduled on it, so schedule it again on this one.
            self._draining = pending = not self._records.empty()
        if pending:
            self._schedule_drain(hub, spawn_raw)

    def runs_inline(self) -> bool:
        # Until the main hub exists nothing can wait for it, and without patched threading the locks are native.
        return self._hub is None or get_ident() == self._main_thread_ident or not self._is_threading_patched()

    def _is_threading_patched(self) -> bool:
        if not self._threading_patched:
            monkey = sys.modules.get("gevent.monkey")
            self._threading_patched = monkey is not None and monkey.is_module_patched("threading")
        return self._threading_patched

    def put(self, logger: logging.Logger, record: logging.LogRecord) -> bool:
        """Queue the record for the main hub. Returns False when the caller should handle it inline."""
        if os.getpid() != self._pid:
            return False  # In a fork child before reset: the lock and the hub belong to the parent.
        with self._lock:
            if self._hub is None or self._records.qsize() >= self.max_records:
                return False
            hub, spawn_raw = self._hub
            self._records.put((logger, record))
            if self._draining:
                return True
            self._draining = True
        self._schedule_drain(hub, spawn_raw)
        return True

    def _schedule_drain(self, hub: Any, spawn_raw: Callable[..., Any]) -> None:
        try:
            # Spawning needs the hub's own thread. This only wakes up its loop, and doesn't block.
            hub.loop.run_callback_threadsafe(spawn_raw, self._drain)
        except Exception:
            # The hub is gone; the records are emitted at exit.
            with self._lock:
                self._draining = False

    def flush(self) -> None:
        """Handle the queued records on the current thread."""
        while True:
            try:
                logger, record = self._records.get_nowait()
            except threads.Empty:
                return
            try:
                type(logger).handle(logger, record)
            except Exception:
                if logging.raiseExceptions:
                    traceback.print_exc()

    def flush_at_exit(self) -> None:
        # Runs after the native threads have joined, so it emits what they logged while stopping.
        with self._lock:
            # Nothing will run the hub anymore, so log inline from now on.
            self._hub = None
        self.flush()

    def _drain(self) -> None:
        try:
            while True:
                self.flush()
                with self._lock:
                    if self._records.empty():
                        self._draining = False
                        return
        except BaseException:
            with self._lock:
                self._draining = False
            raise

    def install(self, gevent_hub: Any) -> None:
        """Hand the records of ddtrace threads to the main hub once gevent creates it. Called when gevent is patched."""
        if self._installed:
            return
        self._installed = True

        forksafe.register(self._reset_after_fork)
        threads.exit_hooks.register_after_threads_stopped(self.flush_at_exit)

        @ModuleWatchdog.after_module_imported("multiprocessing.util")
        def _(mp_util: Any) -> None:
            # A multiprocessing child exits with os._exit once these finalizers have run, and skips atexit.
            if self._installed:

                def register(m: "MainHubLogging") -> None:
                    # Before the finalizer that closes a multiprocessing.Queue, which has priority 10.
                    mp_util.Finalize(m, m.flush_at_exit, exitpriority=11)

                # Also now, for a process that is already a multiprocessing child, e.g. one patching in its
                # initializer. Not in the main process: its exit hook could run before the native threads stop.
                if mp_util.process.parent_process() is not None:
                    register(self)
                mp_util.register_after_fork(self, register)

        # The single entry point that creates loggers, which also covers modules that call logging.getLogger directly.
        self._get_logger = get_logger = logging.Manager.getLogger

        def getLogger(manager: logging.Manager, name: str) -> logging.Logger:
            logger = get_logger(manager, name)
            if _gets_ddtrace_records(name):
                self._patch_logger(logger)
            return logger

        logging.Manager.getLogger = getLogger  # type: ignore[method-assign,assignment]  # ty: ignore[invalid-assignment]
        for logger in _loggers():
            self._patch_logger(logger)

        self._gevent_hub = gevent_hub
        self._hub_init = hub_init = gevent_hub.Hub.__init__

        def __init__(hub: Any, *args: Any, **kwargs: Any) -> None:
            hub_init(hub, *args, **kwargs)
            self.set_hub(hub, gevent_hub.spawn_raw)

        gevent_hub.Hub.__init__ = __init__
        # gevent might have been imported, and its main hub created, before ddtrace patched it.
        if (hub := gevent_hub._get_hub()) is not None:
            self.set_hub(hub, gevent_hub.spawn_raw)

    def uninstall(self) -> None:
        """Handle the loggers inline again, and emit the records queued. Called when gevent is unpatched."""
        if not self._installed:
            return
        self._installed = False

        logging.Manager.getLogger = self._get_logger  # type: ignore[method-assign,assignment]  # ty: ignore[invalid-assignment]
        self._gevent_hub.Hub.__init__ = self._hub_init
        self._get_logger = self._hub_init = self._gevent_hub = None
        forksafe.unregister(self._reset_after_fork)
        threads.exit_hooks.unregister_after_threads_stopped(self.flush_at_exit)
        for logger, names in list(self._patched.items()):
            for name in names:
                vars(logger).pop(name, None)
        self._patched.clear()
        self.flush_at_exit()

    def _reset_after_fork(self) -> None:
        self.reset()
        # The thread that forked is the main thread of the child. gevent reinitializes the loop of its hub after the
        # fork hooks, so records go to that hub again once it runs.
        gevent_hub = sys.modules.get("gevent.hub")
        if gevent_hub is not None and (hub := gevent_hub._get_hub()) is not None:
            hub.loop.run_callback(self.set_hub, hub, gevent_hub.spawn_raw)

    def _patch_logger(self, logger: logging.Logger) -> None:
        """Hand the records of a ddtrace logger to the main hub when they are logged off the main thread."""
        cls = type(logger)
        shared = logger.name == WARNINGS_LOGGER
        names = []

        # The two patches are independent: handle keeps the thread off the handler locks, and has to be there even
        # when isEnabledFor is not, since the base-class cache would bypass an override of it.
        if "handle" not in vars(logger):

            def handle(record: logging.LogRecord) -> None:
                inline = self.runs_inline() or (shared and get_ident() not in periodic_threads)
                if inline or not self.put(logger, record):
                    cls.handle(logger, record)

            logger.handle = handle  # type: ignore[method-assign]
            names.append("handle")

        if "isEnabledFor" not in vars(logger) and cls.isEnabledFor is logging.Logger.isEnabledFor:

            def is_enabled_for(level: int) -> bool:
                if logger.disabled:
                    return False
                try:
                    return bool(logger._cache[level])  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
                except KeyError:
                    pass
                if self.runs_inline():
                    return cls.isEnabledFor(logger, level)
                # Same as the base class, without the logging lock it takes to fill the cache.
                return level > logger.manager.disable and level >= logger.getEffectiveLevel()

            logger.isEnabledFor = is_enabled_for  # type: ignore[method-assign]
            names.append("isEnabledFor")

        if names:
            self._patched[logger] = tuple(names)


def _gets_ddtrace_records(name: str) -> bool:
    return name == "ddtrace" or name.startswith("ddtrace.") or name == WARNINGS_LOGGER


def _loggers() -> list[logging.Logger]:
    return [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger) and _gets_ddtrace_records(logger.name)
    ]
