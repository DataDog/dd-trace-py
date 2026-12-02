"""
Bootstrapping code that is run when using the `ddtrace-run` Python entrypoint
Add all monkey-patching that needs to run by default here
"""

import typing as t

from ddtrace import config  # noqa:F401
from ddtrace.internal.logger import get_logger  # noqa:F401
from ddtrace.internal.module import ModuleWatchdog  # noqa:F401
from ddtrace.internal.packages import prefetch_distributions
from ddtrace.internal.products import manager  # noqa:F401
from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker  # noqa:F401
from ddtrace.internal.serverless import _deferred_start
from ddtrace.internal.settings.crashtracker import config as crashtracker_config
from ddtrace.internal.settings.profiling import config as profiling_config  # noqa:F401
from ddtrace.trace import tracer


# Register operations to be performned after the preload is complete. In
# general, we might need to perform some cleanup operations after the
# initialisation of the library, while also execute some more code after that.
#  _____ ___  _________  _____ ______  _____   ___   _   _  _____
# |_   _||  \/  || ___ \|  _  || ___ \|_   _| / _ \ | \ | ||_   _|
#   | |  | .  . || |_/ /| | | || |_/ /  | |  / /_\ \|  \| |  | |
#   | |  | |\/| ||  __/ | | | ||    /   | |  |  _  || . ` |  | |
#  _| |_ | |  | || |    \ \_/ /| |\ \   | |  | | | || |\  |  | |
#  \___/ \_|  |_/\_|     \___/ \_| \_|  \_/  \_| |_/\_| \_/  \_/
# Do not register any functions that import ddtrace modules that have not been
# imported yet.
post_preload = []


def register_post_preload(func: t.Callable) -> None:
    post_preload.append(func)


log = get_logger(__name__)

# DEV: We want to start the crashtracker as early as possible, before the
# products, so that native crashes during their startup are reported.
if crashtracker_config.enabled:
    try:
        from ddtrace.internal.core import crashtracking

        crashtracking.start()
    except Exception:
        log.error("failed to enable crashtracking", exc_info=True)

# Run the product manager protocol
manager.run_protocol()

# Post preload operations
register_post_preload(manager.post_preload_products)

# Scan installed distributions in the background, at the end of the bootstrap.
register_post_preload(prefetch_distributions)


# TODO: Migrate the following product logic to the new product plugin interface

if config._runtime_metrics_enabled:
    RuntimeWorker.enable()


@ModuleWatchdog.after_module_imported("opentelemetry")
def _otel_signals(_):
    if config._otel_trace_enabled:
        from opentelemetry.trace import set_tracer_provider

        from ddtrace.opentelemetry import TracerProvider

        set_tracer_provider(TracerProvider())

    # The OTLP log and metric exporters run threads, so a MicroVM sets these providers on /run.
    if config._otel_logs_enabled:
        from ddtrace.internal.opentelemetry.logs import set_otel_logs_provider

        _deferred_start.defer_until_run(set_otel_logs_provider)

    if config._otel_metrics_enabled:
        from ddtrace.internal.opentelemetry.metrics import set_otel_meter_provider

        _deferred_start.defer_until_run(set_otel_meter_provider)


@ModuleWatchdog.after_module_imported("gevent.monkey")
def _(_):
    # uWSGI + gevent support: when the application module is imported, the
    # internal module lock of importlib._bootstrap gets a thread ID that does
    # not match what is returned by get_ident when the lock is being released.
    # We wrap the lock release method to fix the owner and undo the patch as
    # soon as we have dealt with the expected failure.
    import sys

    if "uwsgi" not in sys.modules:
        # Not running under uWSGI, nothing to do
        return

    import importlib._bootstrap as bs

    if (bst := bs._thread) is None:
        return

    original_release = (ml := bs._ModuleLock).release

    def ModuleLock_release(self, *args, **kwargs):
        if self.owner != (tid := bst.get_ident()):
            # Fix the owner
            self.owner = tid

            # Undo the patching as we don't expect any more bad cases.
            ml.release = original_release

        # Call the original function
        return original_release(self, *args, **kwargs)

    ml.release = ModuleLock_release


@register_post_preload
def _():
    # The startup log queries the agent, so a MicroVM writes it on /run.
    _deferred_start.defer_until_run(tracer._generate_diagnostic_logs)
