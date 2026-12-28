"""Keep the legacy import path for :mod:`_ddtrace_internal.forksafe`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import functools as functools
    import inspect as inspect
    import logging as logging
    import os as os
    import typing as typing
    import weakref as weakref

    from _ddtrace_internal.forksafe import _H as _H
    from _ddtrace_internal.forksafe import _R as _R
    from _ddtrace_internal.forksafe import _T as _T
    from _ddtrace_internal.forksafe import Event as Event
    from _ddtrace_internal.forksafe import Lock as Lock
    from _ddtrace_internal.forksafe import ResetObject as ResetObject
    from _ddtrace_internal.forksafe import RLock as RLock
    from _ddtrace_internal.forksafe import _call_hook as _call_hook
    from _ddtrace_internal.forksafe import _fork_generation as _fork_generation
    from _ddtrace_internal.forksafe import _fork_lock as _fork_lock
    from _ddtrace_internal.forksafe import _forked as _forked
    from _ddtrace_internal.forksafe import _in_child_hook as _in_child_hook
    from _ddtrace_internal.forksafe import _raise_errors as _raise_errors
    from _ddtrace_internal.forksafe import _registry as _registry
    from _ddtrace_internal.forksafe import _registry_after_parent as _registry_after_parent
    from _ddtrace_internal.forksafe import _registry_before_fork as _registry_before_fork
    from _ddtrace_internal.forksafe import _registry_child_wrappers as _registry_child_wrappers
    from _ddtrace_internal.forksafe import _reset_objects as _reset_objects
    from _ddtrace_internal.forksafe import _resetable_objects as _resetable_objects
    from _ddtrace_internal.forksafe import _resume_wrapper as _resume_wrapper
    from _ddtrace_internal.forksafe import _soft as _soft
    from _ddtrace_internal.forksafe import _start_wrapper as _start_wrapper
    from _ddtrace_internal.forksafe import ddtrace_after_in_child as ddtrace_after_in_child
    from _ddtrace_internal.forksafe import ddtrace_after_in_parent as ddtrace_after_in_parent
    from _ddtrace_internal.forksafe import ddtrace_before_fork as ddtrace_before_fork
    from _ddtrace_internal.forksafe import get_generation as get_generation
    from _ddtrace_internal.forksafe import has_forked as has_forked
    from _ddtrace_internal.forksafe import in_child_hook as in_child_hook
    from _ddtrace_internal.forksafe import is_fork_child as is_fork_child
    from _ddtrace_internal.forksafe import log as log
    from _ddtrace_internal.forksafe import register as register
    from _ddtrace_internal.forksafe import register_after_parent as register_after_parent
    from _ddtrace_internal.forksafe import register_before_fork as register_before_fork
    from _ddtrace_internal.forksafe import register_hook as register_hook
    from _ddtrace_internal.forksafe import run_child_hooks as run_child_hooks
    from _ddtrace_internal.forksafe import run_hooks as run_hooks
    from _ddtrace_internal.forksafe import set_fork_child as set_fork_child
    from _ddtrace_internal.forksafe import set_forked as set_forked
    from _ddtrace_internal.forksafe import unregister as unregister
    from _ddtrace_internal.forksafe import unregister_before_fork as unregister_before_fork
    from _ddtrace_internal.forksafe import unregister_parent as unregister_parent
    import wrapt as wrapt

    from ddtrace.internal import _unpatched as _unpatched
    from ddtrace.internal.compat import is_at_least_py as is_at_least_py
    from ddtrace.internal.locks import RLock as _RLock  # noqa: F401
    from ddtrace.internal.logger import logger_name as logger_name
    from ddtrace.internal.native_exceptions import is_panic_exception as is_panic_exception
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.forksafe")
