from importlib.util import find_spec


# datadog-profiling provides the profiler and its settings. It has no Windows wheels, and an application can install
# ddtrace without it. Without it, tracing still starts and profiling stays off.
DATADOG_PROFILING_INSTALLED: bool = find_spec("_datadog_profiling") is not None
