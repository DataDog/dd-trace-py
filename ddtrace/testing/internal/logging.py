"""Bridge: this module *is* ``_ddtrace_testing.internal.logging``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from functools import wraps as wraps  # noqa: F401

    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.internal.logging import F as F  # noqa: F401
    from _ddtrace_testing.internal.logging import _DDTraceClosedStreamFilter as _DDTraceClosedStreamFilter  # noqa: F401
    from _ddtrace_testing.internal.logging import _SafeStreamHandler as _SafeStreamHandler  # noqa: F401
    from _ddtrace_testing.internal.logging import catch_and_log_exceptions as catch_and_log_exceptions  # noqa: F401
    from _ddtrace_testing.internal.logging import (
        protect_ddtrace_stream_handlers as protect_ddtrace_stream_handlers,  # noqa: F401
    )
    from _ddtrace_testing.internal.logging import setup_logging as setup_logging  # noqa: F401
    from _ddtrace_testing.internal.logging import testing_logger as testing_logger  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.logging")
