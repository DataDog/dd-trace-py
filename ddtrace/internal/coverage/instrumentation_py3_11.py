"""Bridge: this module *is* ``_ddtrace_coverage.instrumentation_py3_11``,
from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from abc import ABC as ABC  # noqa: F401
    from dataclasses import dataclass as dataclass  # noqa: F401
    from enum import Enum as Enum  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401

    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_internal.bytecode_injection import HookType as HookType  # noqa: F401
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code  # noqa: F401

    if sys.version_info >= (3, 11) and sys.version_info < (3, 12):
        from _ddtrace_coverage.instrumentation_py3_11 import CACHE as CACHE  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import CALL as CALL  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import EMPTY_BYTECODE as EMPTY_BYTECODE  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import EXTENDED_ARG as EXTENDED_ARG  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import IMPORT_FROM as IMPORT_FROM  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import IMPORT_NAME as IMPORT_NAME  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import LOAD_CONST as LOAD_CONST  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import NO_OFFSET as NO_OFFSET  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import POP_TOP as POP_TOP  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import PRECALL as PRECALL  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import PUSH_NULL as PUSH_NULL  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import RESUME as RESUME  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import RETURN_VALUE as RETURN_VALUE  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import SKIP_LINES as SKIP_LINES  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import Branch as Branch  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import ExceptionTableEntry as ExceptionTableEntry  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import Instruction as Instruction  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import Jump as Jump  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import JumpDirection as JumpDirection  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import RJump as RJump  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import (
            compile_exception_table as compile_exception_table,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_11 import (
            consume_signed_varint as consume_signed_varint,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_11 import consume_varint as consume_varint  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import from_varint as from_varint  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import instr_with_arg as instr_with_arg  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import instrument_all_lines as instrument_all_lines  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import (
            parse_exception_table as parse_exception_table,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_11 import to_varint as to_varint  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import trap_call as trap_call  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_11 import update_location_data as update_location_data  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumentation_py3_11")
