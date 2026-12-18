"""Bridge: this module *is* ``_ddtrace_coverage.instrumentation_py3_9``,
from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from abc import ABC as ABC  # noqa: F401
    from enum import Enum as Enum  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401

    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_internal.bytecode_injection import HookType as HookType  # noqa: F401
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code  # noqa: F401

    if sys.version_info < (3, 10):
        from _ddtrace_coverage.instrumentation_py3_9 import CALL as CALL  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import EXTENDED_ARG as EXTENDED_ARG  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import IMPORT_FROM as IMPORT_FROM  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import IMPORT_NAME as IMPORT_NAME  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import LOAD_CONST as LOAD_CONST  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import NO_OFFSET as NO_OFFSET  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import POP_TOP as POP_TOP  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import ABranch as ABranch  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import AJump as AJump  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import Branch as Branch  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import Instruction as Instruction  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import Jump as Jump  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import JumpDirection as JumpDirection  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import RBranch as RBranch  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import RJump as RJump  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import instr_with_arg as instr_with_arg  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import instrument_all_lines as instrument_all_lines  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import trap_call as trap_call  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_9 import update_location_data as update_location_data  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumentation_py3_9")
