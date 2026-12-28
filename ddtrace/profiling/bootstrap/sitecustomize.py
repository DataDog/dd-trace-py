"""Bootstrapping code that is run when using `ddtrace.profiling.auto`."""

import sys
from typing import Optional

from ddtrace.internal.logger import get_logger
from ddtrace.internal.profiling import DATADOG_PROFILING_INSTALLED
from ddtrace.internal.profiling import lifecycle
import ddtrace.profiling as profiling


_load_error: Optional[str] = None
if DATADOG_PROFILING_INSTALLED:
    # A broken datadog-profiling install must not stop the application that imports ddtrace.profiling.auto.
    try:
        from ddtrace.internal.settings.profiling import _is_platform_supported
        from ddtrace.internal.settings.profiling import config as profiling_config
    except Exception as e:
        _load_error = "the datadog-profiling package failed to load (%s)" % e


LOG = get_logger(__name__)


def start_profiler() -> None:
    if not profiling.is_available:
        LOG.warning(
            "The Datadog Profiler could not be started because native extensions are not "
            "available on this Python version: %s",
            profiling.failure_msg,
        )
        return
    if _load_error is not None:
        LOG.warning("The Datadog Profiler could not be started: %s", _load_error)
        return

    from ddtrace.profiling import profiler

    with lifecycle.lock:
        lifecycle.stop_profiler()

        # The Profiler can be enabled but all Collectors disabled.
        # A profiler without collectors would still upload empty profiles.
        if not any(
            (
                profiling_config.stack.enabled,
                profiling_config.memory.enabled,
                profiling_config.lock.enabled,
                profiling_config.exception.enabled,
                profiling_config.gc_time.enabled,
                profiling_config.pytorch.enabled,
                # Native heap does not use a collector, but is also started by the
                # Profiler object, so for the time being we include it here.
                profiling_config.native_heap.enabled,
            )
        ):
            LOG.debug("[profiling] No collector is enabled, not starting the profiler")
            return

        # Export the profiler so we can introspect it if needed
        new_profiler = profiler.Profiler()
        lifecycle.set_profiler(new_profiler)
        new_profiler.start()


if sys.platform == "win32":
    # The message _is_platform_supported returns on Windows.
    _platform_unsupported_msg, _platform_is_supported = "profiling is not supported on Windows", False
elif not DATADOG_PROFILING_INSTALLED:
    _platform_unsupported_msg, _platform_is_supported = "the datadog-profiling package is not installed", False
elif _load_error is not None:
    _platform_unsupported_msg, _platform_is_supported = _load_error, False
else:
    _platform_unsupported_msg, _platform_is_supported = _is_platform_supported()

if not _platform_is_supported:
    LOG.error(
        "The Datadog Profiler is not supported on this platform: %s. "
        "To use the profiler, please use a supported Python version on a 64-bit Linux or macOS system. "
        "If you believe this is an error or need assistance, please report it at "
        "https://github.com/DataDog/dd-trace-py/issues",
        _platform_unsupported_msg,
    )
else:
    # A failure to start, e.g. with a datadog-profiling release that lacks a setting this module reads, must not stop
    # the application that imports ddtrace.profiling.auto.
    try:
        start_profiler()
    except Exception:
        LOG.error("The Datadog Profiler failed to start", exc_info=True)
