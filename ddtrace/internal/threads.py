"""Keep the legacy import path for :mod:`_ddtrace_internal.threads`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _queue import SimpleQueue as SimpleQueue
    from _thread import get_ident as _get_ident  # noqa: F401
    import threading as _threading  # noqa: F401
    from time import monotonic_ns as monotonic_ns
    from types import ModuleType as ModuleType
    import typing as t  # noqa: F401

    from _ddtrace_internal.threads import BoundMethod as BoundMethod
    from _ddtrace_internal.threads import Event as Event
    from _ddtrace_internal.threads import PeriodicThread as PeriodicThread
    from _ddtrace_internal.threads import Thread as Thread
    from _ddtrace_internal.threads import ThreadRestartTimer as ThreadRestartTimer
    from _ddtrace_internal.threads import _after_fork_child as _after_fork_child
    from _ddtrace_internal.threads import _after_fork_parent as _after_fork_parent
    from _ddtrace_internal.threads import _app_threading as _app_threading
    from _ddtrace_internal.threads import _before_fork as _before_fork
    from _ddtrace_internal.threads import _forking as _forking
    from _ddtrace_internal.threads import _forking_lock as _forking_lock
    from _ddtrace_internal.threads import _main_thread_ident as _main_thread_ident
    from _ddtrace_internal.threads import _on_threading_imported as _on_threading_imported
    from _ddtrace_internal.threads import _safe_restart as _safe_restart
    from _ddtrace_internal.threads import _threads_to_restart_after_fork as _threads_to_restart_after_fork
    from _ddtrace_internal.threads import _threads_to_start_after_fork as _threads_to_start_after_fork
    from _ddtrace_internal.threads import current_thread as current_thread
    from _ddtrace_internal.threads import is_main_thread as is_main_thread
    from _ddtrace_internal.threads import local as local
    from _ddtrace_internal.threads import log as log
    from _ddtrace_internal.threads import original_Event as original_Event
    from _ddtrace_internal.threads import original_local as original_local
    from _ddtrace_internal.threads import register_threading_hook as register_threading_hook

    from ddtrace.internal import forksafe as forksafe
    from ddtrace.internal.locks import Lock as Lock
    from ddtrace.internal.locks import RLock as RLock
    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.module import ModuleWatchdog as ModuleWatchdog
    from ddtrace.internal.native._threads import PERIODIC_STOP as PERIODIC_STOP
    from ddtrace.internal.native._threads import PeriodicThread as _PeriodicThread  # noqa: F401
    from ddtrace.internal.native._threads import periodic_threads as periodic_threads
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.threads")
