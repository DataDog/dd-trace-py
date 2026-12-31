"""The tracer callables that datadog-profiling's profiler and collectors take instead of the tracer."""

import typing as t

import ddtrace
from ddtrace.internal import core
from ddtrace.internal.datadog.profiling import context_meta
from ddtrace.internal.datadog.profiling import stack
from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import Context
from ddtrace.internal.native._native import SpanData


_SpanOrContext = t.Optional[t.Union[Context, SpanData]]


def _unlink_finished_span(span: SpanData) -> None:
    """Remove physical-thread attribution derived from a finished span."""
    stack.unlink_finished_span(span.span_id)


def link_spans(tracer: t.Any) -> t.Callable[[], t.Callable[[], None]]:
    """Return the link_spans callable of StackCollector for tracer.

    Calling it links the spans tracer activates to the stack samples, and returns the function that stops it.
    """

    def link() -> t.Callable[[], None]:
        def _link_span(provider: BaseContextProvider, span: _SpanOrContext) -> None:
            if provider is not tracer.context_provider:
                return
            if isinstance(span, SpanData):
                span_id = span.span_id
                local_root = t.cast(t.Any, span)._local_root
                # A Span whose _parent is None but parent_id is set was created with child_of=Context. Its local root
                # is the new span, so read the distributed local-root metadata directly from the parent Context. This
                # works across both thread and greenlet context propagation without relying on physical-thread-local
                # state.
                if span._parent is None and span.parent_id is not None and span._parent_context is not None:
                    propagated_root_span_id, propagated_root_span_type = context_meta.read_profiler_link(
                        span._parent_context
                    )
                    local_root_span_id = propagated_root_span_id or local_root.span_id
                    local_root_span_type = propagated_root_span_type or local_root.span_type
                else:
                    local_root_span_id = local_root.span_id
                    local_root_span_type = local_root.span_type
                stack.link_span(span_id, local_root_span_id, local_root_span_type)
            elif isinstance(span, Context) and span.span_id is not None:
                local_root_span_id, span_type = context_meta.read_profiler_link(span)
                stack.link_span(span.span_id, local_root_span_id, span_type)
            else:
                stack.clear_span()

        def unlink() -> None:
            core.reset_listeners("ddtrace.context_provider.activate", _link_span)
            core.reset_listeners("trace.span_finish", _unlink_finished_span)
            core.reset_listeners("trace.span_discard", _unlink_finished_span)

        try:
            core.on("ddtrace.context_provider.activate", _link_span)
            core.on("trace.span_finish", _unlink_finished_span)
            # Spans discarded by a MicroVM identity refresh skip trace.span_finish.
            core.on("trace.span_discard", _unlink_finished_span)
        except Exception:
            unlink()
            raise

        return unlink

    return link


def profiler_hooks(tracer: t.Optional[t.Any]) -> dict[str, t.Any]:
    """Return the keyword arguments of datadog-profiling's profiler that connect it to tracer.

    Without a tracer, spans are not linked, but uploads still use the global tracer's agent URL and endpoint counts,
    as ddup.upload did when given no tracer.
    """
    upload_tracer = tracer if tracer is not None else ddtrace.tracer

    def set_endpoint_collection_enabled(enabled: bool) -> None:
        if tracer is None:
            return
        processor = tracer._endpoint_call_counter_span_processor
        if enabled:
            processor.enable()
        else:
            processor.disable()

    return {
        "current_span": tracer.current_span if tracer is not None else None,
        "link_spans": link_spans(tracer) if tracer is not None else None,
        "agent_url": lambda: upload_tracer.agent_trace_url,
        "drain_endpoint_counts": lambda: upload_tracer._endpoint_call_counter_span_processor.reset(),
        "set_endpoint_collection_enabled": set_endpoint_collection_enabled,
    }
