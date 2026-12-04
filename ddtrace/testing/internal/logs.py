"""Bridge: this module *is* ``_ddtrace_testing.internal.logs``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.constants import LOG_ATTR_VALUE_ZERO as LOG_ATTR_VALUE_ZERO  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_testing.internal.http import BackendConnectorSetup as BackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.http import Subdomain as Subdomain  # noqa: F401
    from _ddtrace_testing.internal.logs import _TRUNCATION_SUFFIX as _TRUNCATION_SUFFIX  # noqa: F401
    from _ddtrace_testing.internal.logs import LogsHandler as LogsHandler  # noqa: F401
    from _ddtrace_testing.internal.logs import LogsWriter as LogsWriter  # noqa: F401
    from _ddtrace_testing.internal.logs import _log as _log  # noqa: F401
    from _ddtrace_testing.internal.writer import BaseWriter as BaseWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import Event as Event  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.logs")
