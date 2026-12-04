"""Bridge: this module *is* ``_ddtrace_internal.forksafe``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal import _unpatched as _unpatched  # noqa: F401
    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py  # noqa: F401
    from _ddtrace_internal.forksafe import _H as _H  # noqa: F401
    from _ddtrace_internal.forksafe import _R as _R  # noqa: F401
    from _ddtrace_internal.forksafe import _T as _T  # noqa: F401
    from _ddtrace_internal.forksafe import Event as Event  # noqa: F401
    from _ddtrace_internal.forksafe import Lock as Lock  # noqa: F401
    from _ddtrace_internal.forksafe import ResetObject as ResetObject  # noqa: F401
    from _ddtrace_internal.forksafe import RLock as RLock  # noqa: F401
    from _ddtrace_internal.forksafe import _call_hook as _call_hook  # noqa: F401
    from _ddtrace_internal.forksafe import _fork_generation as _fork_generation  # noqa: F401
    from _ddtrace_internal.forksafe import _fork_lock as _fork_lock  # noqa: F401
    from _ddtrace_internal.forksafe import _forked as _forked  # noqa: F401
    from _ddtrace_internal.forksafe import _in_child_hook as _in_child_hook  # noqa: F401
    from _ddtrace_internal.forksafe import _raise_errors as _raise_errors  # noqa: F401
    from _ddtrace_internal.forksafe import _registry as _registry  # noqa: F401
    from _ddtrace_internal.forksafe import _registry_after_parent as _registry_after_parent  # noqa: F401
    from _ddtrace_internal.forksafe import _registry_before_fork as _registry_before_fork  # noqa: F401
    from _ddtrace_internal.forksafe import _registry_child_wrappers as _registry_child_wrappers  # noqa: F401
    from _ddtrace_internal.forksafe import _reset_objects as _reset_objects  # noqa: F401
    from _ddtrace_internal.forksafe import _resetable_objects as _resetable_objects  # noqa: F401
    from _ddtrace_internal.forksafe import _resume_wrapper as _resume_wrapper  # noqa: F401
    from _ddtrace_internal.forksafe import _soft as _soft  # noqa: F401
    from _ddtrace_internal.forksafe import _start_wrapper as _start_wrapper  # noqa: F401
    from _ddtrace_internal.forksafe import ddtrace_after_in_child as ddtrace_after_in_child  # noqa: F401
    from _ddtrace_internal.forksafe import ddtrace_after_in_parent as ddtrace_after_in_parent  # noqa: F401
    from _ddtrace_internal.forksafe import ddtrace_before_fork as ddtrace_before_fork  # noqa: F401
    from _ddtrace_internal.forksafe import get_generation as get_generation  # noqa: F401
    from _ddtrace_internal.forksafe import has_forked as has_forked  # noqa: F401
    from _ddtrace_internal.forksafe import in_child_hook as in_child_hook  # noqa: F401
    from _ddtrace_internal.forksafe import is_fork_child as is_fork_child  # noqa: F401
    from _ddtrace_internal.forksafe import log as log  # noqa: F401
    from _ddtrace_internal.forksafe import register as register  # noqa: F401
    from _ddtrace_internal.forksafe import register_after_parent as register_after_parent  # noqa: F401
    from _ddtrace_internal.forksafe import register_before_fork as register_before_fork  # noqa: F401
    from _ddtrace_internal.forksafe import register_hook as register_hook  # noqa: F401
    from _ddtrace_internal.forksafe import run_child_hooks as run_child_hooks  # noqa: F401
    from _ddtrace_internal.forksafe import run_hooks as run_hooks  # noqa: F401
    from _ddtrace_internal.forksafe import set_fork_child as set_fork_child  # noqa: F401
    from _ddtrace_internal.forksafe import set_forked as set_forked  # noqa: F401
    from _ddtrace_internal.forksafe import unregister as unregister  # noqa: F401
    from _ddtrace_internal.forksafe import unregister_before_fork as unregister_before_fork  # noqa: F401
    from _ddtrace_internal.forksafe import unregister_parent as unregister_parent  # noqa: F401
    from _ddtrace_internal.locks import RLock as _RLock  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.native_exceptions import is_panic_exception as is_panic_exception  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.forksafe")
