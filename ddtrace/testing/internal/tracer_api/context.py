"""Bridge: this module *is* ``_ddtrace_testing.internal.tracer_api.context``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_testing.internal.tracer_api.context import (
        enable_all_ddtrace_integrations as enable_all_ddtrace_integrations,
    )  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import (
        enable_log_correlation as enable_log_correlation,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.context import (
        enable_selenium_integration as enable_selenium_integration,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.context import get_tracer as get_tracer  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import (
        install_global_trace_filter as install_global_trace_filter,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.context import trace_context as trace_context  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import (
        uninstall_global_trace_filter as uninstall_global_trace_filter,
    )  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.integration import (
        load_tracer_integration as load_tracer_integration,  # noqa: F401
    )
    from _ddtrace_testing.internal.utils import TestContext as TestContext  # noqa: F401
    from _ddtrace_testing.internal.writer import TestOptWriter as TestOptWriter  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.tracer_api.context")
