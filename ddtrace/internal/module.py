"""Bridge: this module *is* ``_ddtrace_internal.module``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import defaultdict as defaultdict  # noqa: F401
    from contextvars import ContextVar as ContextVar  # noqa: F401
    from importlib._bootstrap import _init_module_attrs as _init_module_attrs  # noqa: F401
    from importlib.abc import Loader as Loader  # noqa: F401
    from importlib.machinery import ModuleSpec as ModuleSpec  # noqa: F401
    from importlib.util import find_spec as find_spec  # noqa: F401
    from importlib.util import spec_from_loader as spec_from_loader  # noqa: F401
    from pathlib import Path as Path  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.module import BaseModuleWatchdog as BaseModuleWatchdog  # noqa: F401
    from _ddtrace_internal.module import ImportExceptionHookCond as ImportExceptionHookCond  # noqa: F401
    from _ddtrace_internal.module import ImportExceptionHookType as ImportExceptionHookType  # noqa: F401
    from _ddtrace_internal.module import ModuleHookType as ModuleHookType  # noqa: F401
    from _ddtrace_internal.module import ModuleWatchdog as ModuleWatchdog  # noqa: F401
    from _ddtrace_internal.module import PreExecHookCond as PreExecHookCond  # noqa: F401
    from _ddtrace_internal.module import PreExecHookType as PreExecHookType  # noqa: F401
    from _ddtrace_internal.module import TransformerType as TransformerType  # noqa: F401
    from _ddtrace_internal.module import _active_exec as _active_exec  # noqa: F401
    from _ddtrace_internal.module import _ActiveExec as _ActiveExec  # noqa: F401
    from _ddtrace_internal.module import _ImportHookChainedLoader as _ImportHookChainedLoader  # noqa: F401
    from _ddtrace_internal.module import _patch_run_code as _patch_run_code  # noqa: F401
    from _ddtrace_internal.module import _post_run_module_hooks as _post_run_module_hooks  # noqa: F401
    from _ddtrace_internal.module import _resolve as _resolve  # noqa: F401
    from _ddtrace_internal.module import _run_code as _run_code  # noqa: F401
    from _ddtrace_internal.module import _UniversalModuleWatchdog as _UniversalModuleWatchdog  # noqa: F401
    from _ddtrace_internal.module import _wrap_loader_get_code as _wrap_loader_get_code  # noqa: F401
    from _ddtrace_internal.module import _wrapped_run_code as _wrapped_run_code  # noqa: F401
    from _ddtrace_internal.module import find_loader as find_loader  # noqa: F401
    from _ddtrace_internal.module import is_module_installed as is_module_installed  # noqa: F401
    from _ddtrace_internal.module import is_namespace_spec as is_namespace_spec  # noqa: F401
    from _ddtrace_internal.module import log as log  # noqa: F401
    from _ddtrace_internal.module import origin as origin  # noqa: F401
    from _ddtrace_internal.module import register_post_run_module_hook as register_post_run_module_hook  # noqa: F401
    from _ddtrace_internal.module import (
        unregister_post_run_module_hook as unregister_post_run_module_hook,  # noqa: F401
    )
    from _ddtrace_internal.utils import get_argument_value as get_argument_value  # noqa: F401
    from wrapt import importer as wrapt_importer  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.module")
