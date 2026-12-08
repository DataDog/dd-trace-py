import sys
from time import perf_counter_ns


_import_start_ns = perf_counter_ns()

LOADED_MODULES = frozenset(sys.modules.keys())


# Ensure we capture references to unpatched modules as early as possible
import ddtrace.internal._unpatched  # noqa
from .internal.logger.setup import configure_ddtrace_logger  # noqa: E402

# configure ddtrace logger before other modules log
configure_ddtrace_logger()  # noqa: E402

# Enable telemetry writer and excepthook as early as possible to ensure we capture any exceptions from initialization
import ddtrace.internal.telemetry  # noqa: E402, F401

from ._monkey import patch  # noqa: E402
from ._monkey import patch_all  # noqa: E402
from .internal.compat import PYTHON_VERSION_INFO  # noqa: E402
from .internal.compat import is_at_least_py  # noqa: E402
from .internal.settings import env  # noqa: E402
from .internal.settings._config import config  # noqa: E402
from .internal.utils.deprecations import DDTraceDeprecationWarning  # noqa: E402
from .internal.utils.deprecations import deprecate  # noqa: E402
from .version import __version__  # noqa: E402


# TODO: Deprecate accessing tracer from ddtrace.__init__ module in v4.0
if env.get("_DD_GLOBAL_TRACER_INIT", "true").lower() in ("1", "true"):
    from wrapt.importer import when_imported as _when_imported

    from ddtrace._trace._registration import register_subscribers as _register_subscribers
    from ddtrace.trace import tracer  # noqa: E402, F401

    # Manual instrumentation does not run the product manager. Activate its
    # listeners after the subscriber package finishes loading with integrations.
    # Bare tracer imports stay lightweight, and subscriber bases are ready first.
    _when_imported("ddtrace._trace.subscribers")(lambda _: _register_subscribers())

# Initialize DSM support and register DSM handlers (if enabled)
import ddtrace.internal.datastreams as _  # noqa: E402, F401


__all__ = [
    "__version__",
    "patch",
    "patch_all",
    "config",
    "DDTraceDeprecationWarning",
]


def check_supported_python_version():
    if not is_at_least_py(3, 10):
        deprecation_message = (
            "Support for ddtrace with Python version %d.%d is deprecated and will be removed in 5.0.0."
        )
        if not is_at_least_py(3, 9):
            deprecation_message = "Support for ddtrace with Python version %d.%d was removed in 4.0.0."
        deprecate(
            (deprecation_message % (PYTHON_VERSION_INFO[0], PYTHON_VERSION_INFO[1])),
            category=DDTraceDeprecationWarning,
        )


check_supported_python_version()

ddtrace.internal.telemetry.telemetry_writer.add_distribution_metric(
    ddtrace.internal.telemetry.TELEMETRY_NAMESPACE.GENERAL,
    "init_time",
    (perf_counter_ns() - _import_start_ns) / 1_000_000,
    (("component", "import"),),
)
del _import_start_ns
