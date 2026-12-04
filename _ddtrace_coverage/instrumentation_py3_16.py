"""Extracted from dd-trace-py (``ddtrace/internal/coverage/instrumentation_py3_16.py`` at
DataDog/dd-trace-py@1d6d27488d463e2489ee99007cff3e3f0e0a640e).
"""

import dis
import sys
from types import CodeType

from _ddtrace_coverage.coverage_lines import CoverageLines
from _ddtrace_internal.bytecode_injection import HookType


# This is primarily to make mypy happy without having to nest the rest of this module behind a version check
assert sys.version_info >= (3, 16)  # nosec

EXTENDED_ARG = dis.EXTENDED_ARG
IMPORT_NAME = dis.opmap["IMPORT_NAME"]
IMPORT_FROM = dis.opmap["IMPORT_FROM"]
RESUME = dis.opmap["RESUME"]


def instrument_all_lines(code: CodeType, hook: HookType, path: str, package: str) -> tuple[CodeType, CoverageLines]:
    # No-op
    return code, CoverageLines()
