from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from typing import Awaitable
from typing import Callable
from typing import Optional

import vllm

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib.internal.trace_utils import int_service
from ddtrace.contrib.trace_utils import unwrap
from ddtrace.contrib.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import span_from_context
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import tracer


if TYPE_CHECKING:
    from vllm.v1.engine.output_processor import OutputProcessor

from ._constants import ADD_REQUEST_DROPS_TRACE_HEADERS_VERSION
from ._constants import ARG_POSITION_ADD_REQUEST_TRACE_HEADERS
from ._constants import ARG_POSITION_LOG_STATS
from ._constants import ARG_POSITION_TRACE_HEADERS
from ._constants import ATTR_DATADOG_PATCH
from ._constants import ATTR_MODEL_NAME
from ._constants import MIN_VERSION
from ._constants import OPERATION_ID
from ._constants import PROVIDER_NAME
from ._constants import TAG_MODEL
from ._constants import TAG_PROVIDER
from .extractors import extract_latency_metrics
from .extractors import extract_request_data
from .extractors import get_model_name
from .utils import inject_trace_context
from .utils import set_latency_metrics


logger = get_logger(__name__)

config._add("vllm", {})

# LLMObs subscribes to shared lifecycle events for this component; see ddtrace/llmobs/_contrib/vllm.
COMPONENT = "vllm"


def _supported_versions() -> dict[str, str]:
    return {"vllm": ">=0.10.2"}


def _vllm_at_least(minimum: str) -> bool:
    from packaging.version import InvalidVersion
    from packaging.version import parse as parse_version

    try:
        return parse_version(parse_version(getattr(vllm, "__version__", "0.0.0")).base_version) >= parse_version(
            minimum
        )
    except InvalidVersion:
        return False


def _uses_input_processor() -> bool:
    from packaging.version import InvalidVersion
    from packaging.version import parse as parse_version

    version_str = getattr(vllm, "__version__", "0.0.0")
    try:
        base_version = parse_version(version_str).base_version
        uses_new = parse_version(base_version) >= parse_version("0.14.0")
    except InvalidVersion:
        base_version = version_str
        uses_new = False

    logger.debug(
        "vLLM %s: using %s.process_inputs.",
        base_version,
        "vllm.v1.engine.input_processor.InputProcessor" if uses_new else "vllm.v1.engine.processor.Processor",
    )
    return uses_new


def traced_engine_init(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Inject model name into OutputProcessor and force-enable stats for tracing."""
    # Force log_stats=True to enable vLLM's internal stats collection.
    # We need these stats for:
    # - output_tokens (num_generation_tokens from stats)
    # - latency metrics (TTFT, queue time, prefill, decode, inference)
    if len(args) > ARG_POSITION_LOG_STATS:
        args = args[:ARG_POSITION_LOG_STATS] + (True,) + args[ARG_POSITION_LOG_STATS + 1 :]
    else:
        kwargs["log_stats"] = True

    result = func(*args, **kwargs)

    if hasattr(instance, "model_config") and hasattr(instance, "output_processor"):
        model_name = getattr(instance.model_config, "model", None)
        if model_name:
            setattr(instance.output_processor, ATTR_MODEL_NAME, model_name)

    return result


def _inject_trace_headers_arg(
    args: tuple[Any, ...], kwargs: dict[str, Any], position: int
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """Inject the active trace context into the trace_headers argument."""
    if len(args) > position:
        injected_headers = inject_trace_context(tracer, args[position])
        args = args[:position] + (injected_headers,) + args[position + 1 :]
    else:
        kwargs["trace_headers"] = inject_trace_context(tracer, kwargs.get("trace_headers"))
    return args, kwargs


def traced_processor_process_inputs(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Inject Datadog trace context into trace_headers for propagation."""
    args, kwargs = _inject_trace_headers_arg(args, kwargs, ARG_POSITION_TRACE_HEADERS)
    return func(*args, **kwargs)


async def traced_async_llm_add_request(
    func: Callable[..., Awaitable[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Inject Datadog trace context into trace_headers before AsyncLLM preprocesses the request.

    Skipped on vLLM >= 0.33: it drops trace_headers here when no OTLP traces endpoint is set (and logs a warning),
    and the process_inputs_async wrapper injects the context instead.
    """
    if _vllm_at_least(ADD_REQUEST_DROPS_TRACE_HEADERS_VERSION):
        return await func(*args, **kwargs)
    args, kwargs = _inject_trace_headers_arg(args, kwargs, ARG_POSITION_ADD_REQUEST_TRACE_HEADERS)
    return await func(*args, **kwargs)


def traced_input_processor_init(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    """Inject the trace context before process_inputs is handed to vLLM's thread pool.

    InputProcessor.process_inputs_async runs process_inputs in a thread that does not get the contextvars of the
    event loop, and newer vLLM drops trace_headers in AsyncLLM.add_request when no OTLP traces endpoint is set.
    Injecting in the async caller, which still sees the active span, covers both for every call.
    """
    func(*args, **kwargs)
    process_inputs_async = getattr(instance, "process_inputs_async", None)
    if process_inputs_async is None:
        return

    async def _traced_process_inputs_async(*a: Any, **kw: Any) -> Any:
        if getattr(vllm, ATTR_DATADOG_PATCH, False):
            a, kw = _inject_trace_headers_arg(a, kw, ARG_POSITION_TRACE_HEADERS)
        return await process_inputs_async(*a, **kw)

    instance.process_inputs_async = _traced_process_inputs_async


def _capture_request_states(
    instance: OutputProcessor,
    engine_core_outputs: Any,
) -> dict[str, dict[str, Any]]:
    """Capture request state data before original function removes them.

    Returns dict mapping request_id -> captured_data.
    """
    spans_data = {}
    for engine_core_output in engine_core_outputs:
        req_id = engine_core_output.request_id
        req_state = instance.request_states.get(req_id)

        if not req_state:
            continue

        # Catch errors per request, so that one failure does not drop the data of the other requests in the batch.
        try:
            spans_data[req_id] = {
                "trace_headers": engine_core_output.trace_headers,
                "arrival_time": req_state.stats.arrival_time if req_state.stats else None,
                "data": extract_request_data(req_state, engine_core_output),
                "stats": req_state.stats,
            }
        except Exception:
            logger.warning("Failed to capture vLLM request state for request %s", req_id, exc_info=True)

    return spans_data


def _request_event(model_name: Optional[str], trace_headers: Optional[dict[str, str]]) -> LlmRequestEvent:
    """Build the LlmRequestEvent for a finished request.

    The request runs outside the caller's context, so the parent comes from the trace headers
    injected by process_inputs when they are present.
    """
    parent_ctx = HTTPPropagator.extract(trace_headers) if trace_headers else None
    return LlmRequestEvent(
        component=COMPONENT,
        integration_config=config.vllm,
        service=int_service(None, config.vllm),
        resource=OPERATION_ID,
        provider=PROVIDER_NAME,
        model=model_name,
        tags={TAG_MODEL: model_name, TAG_PROVIDER: PROVIDER_NAME} if model_name else {},
        submit_to_llmobs=True,
        use_active_context=parent_ctx is None,
        distributed_context=parent_ctx,
    )


def _create_finished_spans(
    model_name: Optional[str],
    instance: OutputProcessor,
    spans_data: dict[str, dict[str, Any]],
) -> None:
    """Create and finish spans for completed requests."""
    for req_id, span_info in spans_data.items():
        if req_id in instance.request_states:
            continue

        event = _request_event(model_name, span_info["trace_headers"])

        # The span is active once created. Catch errors per request inside the context, so that an
        # error here cannot leave the span active as the parent of later spans, and so that one failure
        # does not drop the spans of the other finished requests in the batch.
        # LLMObs reads request_kwargs and operation from the event when the span finishes.
        with core.context_with_event(event) as ctx:
            span = span_from_context(ctx)
            try:
                if span_info["arrival_time"]:
                    span.start_ns = int(span_info["arrival_time"] * 1e9)

                data = span_info["data"]
                operation = "embedding" if data.embedding_dim is not None else "completion"

                if operation == "completion" and span_info["stats"]:
                    data.output_tokens = span_info["stats"].num_generation_tokens

                latency_metrics = extract_latency_metrics(span_info["stats"])

                event.operation = operation
                event.request_kwargs = {
                    "request_data": data,
                    "latency_metrics": latency_metrics,
                }

                set_latency_metrics(span, latency_metrics)
            except Exception:
                logger.warning("Failed to tag vLLM span for request %s", req_id, exc_info=True)


def traced_output_processor_process_outputs(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Create Datadog spans for finished requests."""
    engine_core_outputs = args[0] if args else kwargs.get("engine_core_outputs")

    if not engine_core_outputs:
        return func(*args, **kwargs)

    # This runs inside vLLM's output loop. An exception here stops the loop and fails all requests,
    # so tracing errors must never propagate.
    spans_data = None
    try:
        model_name = get_model_name(instance)
        spans_data = _capture_request_states(instance, engine_core_outputs)
    except Exception:
        logger.warning("Failed to capture vLLM request state for tracing", exc_info=True)

    result = func(*args, **kwargs)

    if spans_data:
        try:
            _create_finished_spans(model_name, instance, spans_data)
        except Exception:
            logger.warning("Failed to create vLLM spans", exc_info=True)

    return result


def patch() -> None:
    """Patch vLLM V1 library for Datadog tracing."""
    if getattr(vllm, ATTR_DATADOG_PATCH, False):
        return

    try:
        from packaging.version import parse as parse_version

        version_str = getattr(vllm, "__version__", "0.0.0")
        base_version = parse_version(version_str).base_version
        if parse_version(base_version) < parse_version(MIN_VERSION):
            logger.warning(
                "vLLM integration requires vLLM >= %s for V1 engine support. "
                "Found version %s. Skipping instrumentation.",
                MIN_VERSION,
                version_str,
            )
            return
    except (ImportError, AttributeError) as e:
        logger.debug(
            "Could not verify vLLM version (missing packaging library or __version__): %s. "
            "Proceeding with instrumentation - may fail if version < %s",
            e,
            MIN_VERSION,
        )
    except Exception as e:
        logger.warning(
            "Unexpected error verifying vLLM version: %s. "
            "Proceeding with instrumentation, but compatibility issues may occur.",
            e,
            exc_info=True,
        )

    setattr(vllm, ATTR_DATADOG_PATCH, True)

    wrap("vllm.v1.engine.llm_engine", "LLMEngine.__init__", traced_engine_init)
    wrap("vllm.v1.engine.async_llm", "AsyncLLM.__init__", traced_engine_init)
    wrap("vllm.v1.engine.async_llm", "AsyncLLM.add_request", traced_async_llm_add_request)
    if _uses_input_processor():
        wrap(
            "vllm.v1.engine.input_processor",
            "InputProcessor.process_inputs",
            traced_processor_process_inputs,
        )
        wrap("vllm.v1.engine.input_processor", "InputProcessor.__init__", traced_input_processor_init)
    else:
        wrap("vllm.v1.engine.processor", "Processor.process_inputs", traced_processor_process_inputs)
    wrap(
        "vllm.v1.engine.output_processor",
        "OutputProcessor.process_outputs",
        traced_output_processor_process_outputs,
    )

    # Let products (LLMObs) attach their shared lifecycle subscribers without this
    # module importing them.
    integration_hooks.on_patch(COMPONENT)


def unpatch() -> None:
    if not getattr(vllm, ATTR_DATADOG_PATCH, False):
        return

    setattr(vllm, ATTR_DATADOG_PATCH, False)

    integration_hooks.on_unpatch(COMPONENT)

    unwrap(vllm.v1.engine.llm_engine.LLMEngine, "__init__")
    unwrap(vllm.v1.engine.async_llm.AsyncLLM, "__init__")
    unwrap(vllm.v1.engine.async_llm.AsyncLLM, "add_request")
    if _uses_input_processor():
        unwrap(vllm.v1.engine.input_processor.InputProcessor, "process_inputs")
        unwrap(vllm.v1.engine.input_processor.InputProcessor, "__init__")
    else:
        unwrap(vllm.v1.engine.processor.Processor, "process_inputs")
    unwrap(vllm.v1.engine.output_processor.OutputProcessor, "process_outputs")
