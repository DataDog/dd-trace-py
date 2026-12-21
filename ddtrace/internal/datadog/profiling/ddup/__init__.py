from collections.abc import Mapping
import sys
from typing import Optional
from typing import Union

import ddtrace
from ddtrace.internal._runtime_id import get_process_role as get_process_role
from ddtrace.internal._runtime_id import get_runtime_id
from ddtrace.internal.constants import DEFAULT_SERVICE_NAME
from ddtrace.internal.datadog.profiling._types import ProfilerTracer
from ddtrace.internal.datadog.profiling._types import StringType
from ddtrace.internal.datadog.profiling.code_provenance import get_code_provenance_file
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.version import __version__


# Profiling settings check these when the wheel does not include the native profiler.
is_available = False
failure_msg = ""

try:
    from _ddtrace_native.profiling.ddup import _ddup
    from _ddtrace_native.profiling.ddup._ddup import SampleHandle as SampleHandle
    from _ddtrace_native.profiling.ddup._ddup import set_profiler_settings_json as set_profiler_settings_json
    from _ddtrace_native.profiling.ddup._ddup import start as start
    from _ddtrace_native.profiling.ddup._ddup import start_gc_monitor as start_gc_monitor
    from _ddtrace_native.profiling.ddup._ddup import stop_gc_monitor as stop_gc_monitor

    sys.modules[f"{__name__}._ddup"] = _ddup
    is_available = True
except Exception as e:
    failure_msg = str(e)


def config(
    service: StringType = None,
    env: StringType = None,
    version: StringType = None,
    tags: Optional[Mapping[Union[str, bytes], Union[str, bytes]]] = None,
    max_nframes: Optional[int] = None,
    timeline_enabled: Optional[bool] = None,
    output_filename: StringType = None,
    sample_pool_capacity: Optional[int] = None,
    timeout: Optional[int] = None,
    process_tags: StringType = None,
) -> None:
    _ddup.config(
        service=service or DEFAULT_SERVICE_NAME,
        env=env,
        version=version,
        tags=tags,
        max_nframes=max_nframes,
        timeline_enabled=timeline_enabled,
        output_filename=output_filename,
        sample_pool_capacity=sample_pool_capacity,
        timeout=timeout,
        process_tags=process_tags,
        profiler_version=__version__,
    )


def upload(
    tracer: Optional[ProfilerTracer] = None, enable_code_provenance: Optional[bool] = None
) -> tuple[str, Optional[str]]:
    """Upload the profile and return the completed period's stats JSON and any upload failure reason."""
    if tracer is None:
        tracer = ddtrace.tracer
    runtime_id = get_runtime_id()
    role = get_process_role()
    endpoint_counts, endpoint_to_span_ids = tracer._endpoint_call_counter_span_processor.reset()
    # TODO(taegyunkim): support agentless mode by modifying uploader_builder to
    # build exporter for agentless mode too.
    endpoint = tracer.agent_trace_url or agent_config.trace_agent_url
    code_provenance_file = get_code_provenance_file() if enable_code_provenance else None
    return _ddup.upload(
        runtime_id=runtime_id,
        endpoint=endpoint,
        process_role=role,
        endpoint_counts=endpoint_counts,
        endpoint_to_span_ids=endpoint_to_span_ids,
        code_provenance_file=code_provenance_file,
    )


def reset(tracer: Optional[ProfilerTracer] = getattr(ddtrace, "tracer", None)) -> None:
    """Discard everything recorded since the last upload and start the next profile window."""
    if tracer is not None:
        tracer._endpoint_call_counter_span_processor.reset()
    _ddup.reset()
