"""Bridge: this module *is* ``_ddtrace_coverage.instrumentation_py3_10``,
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
    from _ddtrace_internal.bytecode_injection import HookType as HookType  # noqa: F401
    from _ddtrace_internal.bytecode_injection.core import InjectionContext as InjectionContext  # noqa: F401
    from _ddtrace_internal.bytecode_injection.core import inject_invocation as inject_invocation  # noqa: F401

    if sys.version_info[:2] == (3, 10):
        from _ddtrace_coverage.instrumentation_py3_10 import instrument_all_lines as instrument_all_lines  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumentation_py3_10")
