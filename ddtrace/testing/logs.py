"""Bridge: this module *is* ``_ddtrace_testing.logs``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.constants import LOG_ATTR_VALUE_ZERO as LOG_ATTR_VALUE_ZERO  # noqa: F401
    from _ddtrace_testing.internal.http import BackendConnectorSetup as BackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.logs import LogsHandler as LogsHandler  # noqa: F401
    from _ddtrace_testing.internal.logs import LogsWriter as LogsWriter  # noqa: F401
    from _ddtrace_testing.logs import CorrelationFilter as CorrelationFilter  # noqa: F401
    from _ddtrace_testing.logs import DDTestLogsHandler as DDTestLogsHandler  # noqa: F401
    from _ddtrace_testing.logs import ThreadLocalCorrelationFilter as ThreadLocalCorrelationFilter  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.logs")
