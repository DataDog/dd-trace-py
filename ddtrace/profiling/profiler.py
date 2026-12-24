"""The profiler of datadog-profiling, connected to the tracer and configured from ddtrace.config."""

from typing import Any
from typing import Optional

from _datadog_profiling import profiler as _profiler

import ddtrace
from ddtrace import config
from ddtrace.internal.profiling.tracer_hooks import profiler_hooks


# The callables built from the tracer. copy() builds them again from the tracer, and __eq__ compares the tracer.
_TRACER_HOOKS = frozenset(
    {"current_span", "link_spans", "agent_url", "drain_endpoint_counts", "set_endpoint_collection_enabled"}
)


class Profiler(_profiler.Profiler):
    """Run profiling while code is executed.

    Note that the whole Python process is profiled, not only the code executed. Data from all running threads are
    caught.

    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._profiler = _ProfilerInstance(*args, **kwargs)


class _ProfilerInstance(_profiler._ProfilerInstance):
    """An instance of the profiler that reads the service, env, version and spans from the tracer.

    Each process must manage its own instance.

    """

    _COPY_IGNORE_ATTRIBUTES = _profiler._ProfilerInstance._COPY_IGNORE_ATTRIBUTES | _TRACER_HOOKS

    def __init__(
        self,
        service: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        env: Optional[str] = None,
        version: Optional[str] = None,
        tracer: Any = ddtrace.tracer,
        api_key: Optional[str] = None,
        _memory_collector_enabled: Optional[bool] = None,
        _stack_collector_enabled: Optional[bool] = None,
        _lock_collector_enabled: Optional[bool] = None,
        _pytorch_collector_enabled: Optional[bool] = None,
        _exception_profiling_enabled: Optional[bool] = None,
        enable_code_provenance: Optional[bool] = None,
        endpoint_collection_enabled: Optional[bool] = None,
        _gc_collector_enabled: Optional[bool] = None,
    ) -> None:
        # Set before the base constructor, which creates the collectors.
        self.tracer: Any = tracer
        super().__init__(
            service=service if service is not None else config.service,
            tags=tags,
            env=env if env is not None else config.env,
            version=version if version is not None else config.version,
            api_key=api_key if api_key is not None else config._dd_api_key,
            _memory_collector_enabled=_memory_collector_enabled,
            _stack_collector_enabled=_stack_collector_enabled,
            _lock_collector_enabled=_lock_collector_enabled,
            _pytorch_collector_enabled=_pytorch_collector_enabled,
            _exception_profiling_enabled=_exception_profiling_enabled,
            enable_code_provenance=enable_code_provenance,
            endpoint_collection_enabled=endpoint_collection_enabled,
            _gc_collector_enabled=_gc_collector_enabled,
            **profiler_hooks(tracer),
        )
