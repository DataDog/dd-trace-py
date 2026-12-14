"""Bridge to ``_ddtrace_internal.module`` from the ``ddtrace-internal`` package.

The package module replaces this one in ``sys.modules`` at import time, so both import paths name the
same module object: one copy of its state, and patching either path patches both. ``import_module`` is
used rather than ``import a.b as c``, which can return a package attribute instead of the submodule
(``ddtrace.internal.settings.env`` is shadowed that way). The ``TYPE_CHECKING`` block only declares
the module's names for type checkers.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.module import BaseModuleWatchdog as BaseModuleWatchdog
    from _ddtrace_internal.module import ImportExceptionHookCond as ImportExceptionHookCond
    from _ddtrace_internal.module import ImportExceptionHookType as ImportExceptionHookType
    from _ddtrace_internal.module import ModuleHookType as ModuleHookType
    from _ddtrace_internal.module import ModuleWatchdog as ModuleWatchdog
    from _ddtrace_internal.module import PreExecHookCond as PreExecHookCond
    from _ddtrace_internal.module import PreExecHookType as PreExecHookType
    from _ddtrace_internal.module import TransformerType as TransformerType
    from _ddtrace_internal.module import _active_exec as _active_exec
    from _ddtrace_internal.module import _ActiveExec as _ActiveExec
    from _ddtrace_internal.module import _ImportHookChainedLoader as _ImportHookChainedLoader
    from _ddtrace_internal.module import _patch_run_code as _patch_run_code
    from _ddtrace_internal.module import _post_run_module_hooks as _post_run_module_hooks
    from _ddtrace_internal.module import _resolve as _resolve
    from _ddtrace_internal.module import _run_code as _run_code
    from _ddtrace_internal.module import _UniversalModuleWatchdog as _UniversalModuleWatchdog
    from _ddtrace_internal.module import _wrap_loader_get_code as _wrap_loader_get_code
    from _ddtrace_internal.module import _wrapped_run_code as _wrapped_run_code
    from _ddtrace_internal.module import find_loader as find_loader
    from _ddtrace_internal.module import is_module_installed as is_module_installed
    from _ddtrace_internal.module import is_namespace_spec as is_namespace_spec
    from _ddtrace_internal.module import log as log
    from _ddtrace_internal.module import origin as origin
    from _ddtrace_internal.module import register_post_run_module_hook as register_post_run_module_hook
    from _ddtrace_internal.module import unregister_post_run_module_hook as unregister_post_run_module_hook
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.module")
