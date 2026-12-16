"""Bridge: this module *is* ``_ddtrace_coverage.instrumentation_py3_12``,
from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from types import CodeType as CodeType  # noqa: F401

    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import ImportName as ImportName  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import ImportNamesByLine as ImportNamesByLine  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import (
        import_names_by_line as import_names_by_line,  # noqa: F401
    )
    from _ddtrace_coverage.import_instrumentation_py3_12 import inject_import_hooks as inject_import_hooks  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import iter_import_events as iter_import_events  # noqa: F401
    from _ddtrace_coverage.instrumentation_py3_12 import log as log  # noqa: F401
    from _ddtrace_coverage.util import is_file_level_coverage_enabled as is_file_level_coverage_enabled  # noqa: F401
    from _ddtrace_internal.bytecode_injection import HookType as HookType  # noqa: F401
    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings.env import dd_environ as env  # noqa: F401
    from _ddtrace_internal.utils.formats import asbool as asbool  # noqa: F401
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code  # noqa: F401
    from bytecode import Bytecode as Bytecode  # noqa: F401

    if sys.version_info >= (3, 12):
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _ACCURATE_IMPORTS_REQUESTED as _ACCURATE_IMPORTS_REQUESTED,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import _BRANCH_HOOKS as _BRANCH_HOOKS
        from _ddtrace_coverage.instrumentation_py3_12 import _CODE_HOOKS as _CODE_HOOKS  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import _DD_CANDIDATE_SLOTS as _DD_CANDIDATE_SLOTS  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import _DD_TOOL_ID as _DD_TOOL_ID  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _IMPORT_NAME_ARG_SHIFT as _IMPORT_NAME_ARG_SHIFT,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _USE_ACCURATE_IMPORTS as _USE_ACCURATE_IMPORTS,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _USE_FILE_LEVEL_COVERAGE as _USE_FILE_LEVEL_COVERAGE,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import CACHE as CACHE  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import EMPTY_MODULE_BYTES as EMPTY_MODULE_BYTES  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import EVENT as EVENT  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import EXTENDED_ARG as EXTENDED_ARG  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import IMPORT_FROM as IMPORT_FROM  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import IMPORT_NAME as IMPORT_NAME  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import LOAD_CONST as LOAD_CONST  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import LOAD_SMALL_INT as LOAD_SMALL_INT  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import RESUME as RESUME  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import CodeHookData as CodeHookData  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import FileHookType as FileHookType  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import ImportHookType as ImportHookType  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import LineHookType as LineHookType  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _add_package_dependency as _add_package_dependency,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import _ensure_registered as _ensure_registered  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import _event_handler as _event_handler  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _extract_lines_and_imports as _extract_lines_and_imports,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _instrument_with_monitoring as _instrument_with_monitoring,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import _rearm_all_events as _rearm_all_events  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _use_disable_optimization as _use_disable_optimization,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import (
            has_other_monitoring_tools as has_other_monitoring_tools,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import instrument_all_lines as instrument_all_lines  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import (
            update_disable_optimization as update_disable_optimization,  # noqa: F401
        )
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumentation_py3_12")
