"""Bridge: this module *is* ``_ddtrace_internal.threads``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _thread import get_ident as _get_ident  # noqa: F401
    from time import monotonic_ns as monotonic_ns  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.module import ModuleWatchdog as ModuleWatchdog  # noqa: F401
    from _ddtrace_internal.threads import BoundMethod as BoundMethod  # noqa: F401
    from _ddtrace_internal.threads import Event as Event  # noqa: F401
    from _ddtrace_internal.threads import Lock as Lock  # noqa: F401
    from _ddtrace_internal.threads import PeriodicThread as PeriodicThread  # noqa: F401
    from _ddtrace_internal.threads import RLock as RLock  # noqa: F401
    from _ddtrace_internal.threads import SimpleQueue as SimpleQueue  # noqa: F401
    from _ddtrace_internal.threads import Thread as Thread  # noqa: F401
    from _ddtrace_internal.threads import ThreadRestartTimer as ThreadRestartTimer  # noqa: F401
    from _ddtrace_internal.threads import _after_fork_child as _after_fork_child  # noqa: F401
    from _ddtrace_internal.threads import _after_fork_parent as _after_fork_parent  # noqa: F401
    from _ddtrace_internal.threads import _app_threading as _app_threading  # noqa: F401
    from _ddtrace_internal.threads import _before_fork as _before_fork  # noqa: F401
    from _ddtrace_internal.threads import _forking as _forking  # noqa: F401
    from _ddtrace_internal.threads import _forking_lock as _forking_lock  # noqa: F401
    from _ddtrace_internal.threads import _main_thread_ident as _main_thread_ident  # noqa: F401
    from _ddtrace_internal.threads import _on_threading_imported as _on_threading_imported  # noqa: F401
    from _ddtrace_internal.threads import _safe_restart as _safe_restart  # noqa: F401
    from _ddtrace_internal.threads import _threads_to_restart_after_fork as _threads_to_restart_after_fork  # noqa: F401
    from _ddtrace_internal.threads import _threads_to_start_after_fork as _threads_to_start_after_fork  # noqa: F401
    from _ddtrace_internal.threads import current_thread as current_thread  # noqa: F401
    from _ddtrace_internal.threads import is_main_thread as is_main_thread  # noqa: F401
    from _ddtrace_internal.threads import local as local  # noqa: F401
    from _ddtrace_internal.threads import log as log  # noqa: F401
    from _ddtrace_internal.threads import original_Event as original_Event  # noqa: F401
    from _ddtrace_internal.threads import original_local as original_local  # noqa: F401
    from _ddtrace_internal.threads import register_threading_hook as register_threading_hook  # noqa: F401
    from _ddtrace_native._threads import PERIODIC_STOP as PERIODIC_STOP  # noqa: F401
    from _ddtrace_native._threads import PeriodicThread as _PeriodicThread  # noqa: F401
    from _ddtrace_native._threads import periodic_threads as periodic_threads  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.threads")
