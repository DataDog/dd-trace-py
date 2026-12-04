"""Bridge: this module *is* ``_ddtrace_coverage.instrumentation``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    if sys.version_info >= (3, 16):
        from _ddtrace_coverage.instrumentation_py3_16 import instrument_all_lines as instrument_all_lines  # noqa: F401
    else:
        if sys.version_info >= (3, 12):
            from _ddtrace_coverage.instrumentation_py3_12 import (
                instrument_all_lines as instrument_all_lines,  # noqa: F401
            )
        else:
            if sys.version_info >= (3, 11):
                from _ddtrace_coverage.instrumentation_py3_11 import (
                    instrument_all_lines as instrument_all_lines,  # noqa: F401
                )
            else:
                if sys.version_info >= (3, 10):
                    from _ddtrace_coverage.instrumentation_py3_10 import (
                        instrument_all_lines as instrument_all_lines,  # noqa: F401
                    )
                else:
                    from _ddtrace_coverage.instrumentation_py3_9 import (
                        instrument_all_lines as instrument_all_lines,  # noqa: F401
                    )
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumentation")
