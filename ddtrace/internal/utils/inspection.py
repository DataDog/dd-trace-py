"""Bridge: this module *is* ``_ddtrace_internal.utils.inspection``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import deque as deque  # noqa: F401
    from collections.abc import Iterator as Iterator  # noqa: F401
    from dis import findlinestarts as findlinestarts  # noqa: F401
    from functools import partial as partial  # noqa: F401
    from functools import singledispatch as singledispatch  # noqa: F401
    from pathlib import Path as Path  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import FunctionType as FunctionType  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_internal.module import BaseModuleWatchdog as BaseModuleWatchdog  # noqa: F401
    from _ddtrace_internal.safety import _isinstance as _isinstance  # noqa: F401
    from _ddtrace_internal.utils.cache import IdentityWeakKeyDictionary as IdentityWeakKeyDictionary  # noqa: F401
    from _ddtrace_internal.utils.cache import cached as cached  # noqa: F401
    from _ddtrace_internal.utils.cache import miss as miss  # noqa: F401
    from _ddtrace_internal.utils.inspection import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_internal.utils.inspection import _ as _  # noqa: F401
    from _ddtrace_internal.utils.inspection import (
        _filename_to_resolved_path as _filename_to_resolved_path,  # noqa: F401
    )
    from _ddtrace_internal.utils.inspection import _functions_for_code_gc as _functions_for_code_gc  # noqa: F401
    from _ddtrace_internal.utils.inspection import (
        _functions_for_code_gc_cache as _functions_for_code_gc_cache,  # noqa: F401
    )
    from _ddtrace_internal.utils.inspection import clear as clear  # noqa: F401
    from _ddtrace_internal.utils.inspection import collect_code_objects as collect_code_objects  # noqa: F401
    from _ddtrace_internal.utils.inspection import functions_for_code as functions_for_code  # noqa: F401
    from _ddtrace_internal.utils.inspection import linenos as linenos  # noqa: F401
    from _ddtrace_internal.utils.inspection import resolved_code_origin as resolved_code_origin  # noqa: F401
    from _ddtrace_internal.utils.inspection import undecorated as undecorated  # noqa: F401
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code  # noqa: F401
    from _ddtrace_internal.wrapping import _code_to_fn as _CODE_TO_ORIGINAL_FUNCTION_MAPPING  # noqa: F401
    from _ddtrace_internal.wrapping import is_wrapped as _dd_is_wrapped  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.inspection")
