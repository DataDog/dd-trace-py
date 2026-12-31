from types import TracebackType
from typing import Any
from typing import Optional
from urllib import parse

from ddtrace import config
from ddtrace._trace.context import Context
from ddtrace._trace.function import FunctionInvocationEvent
from ddtrace._trace.http_meta import set_http_meta
from ddtrace._trace.http_tags import set_instrumentation_resource
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace._trace.subscribers.messaging import _populate_messaging_tags
from ddtrace._trace.subscribers.messaging import link_message_carriers
from ddtrace.constants import AUTO_KEEP
from ddtrace.internal import core
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_IGNORE
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_RESTART
from ddtrace.internal.constants import _PROPAGATION_STYLE_W3C_TRACECONTEXT
from ddtrace.internal.span_bus import span_from_context
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.propagation.http import _TraceContext


def _context_from_carrier(carrier: dict[str, str]) -> Optional[Context]:
    if config._propagation_behavior_extract == _PROPAGATION_BEHAVIOR_IGNORE:
        return None

    context = _TraceContext._extract(carrier)
    if context is None or not context.trace_id:
        return None

    if config._propagation_behavior_extract == _PROPAGATION_BEHAVIOR_RESTART:
        link = HTTPPropagator._context_to_span_link(
            context, _PROPAGATION_STYLE_W3C_TRACECONTEXT, "propagation_behavior_extract"
        )
        return Context(span_links=[link] if link is not None else [])

    tracestate = carrier.get("tracestate")
    if context.sampling_priority is not None and context.sampling_priority < AUTO_KEEP and tracestate:
        try:
            propagated_priority, _, _, _ = _TraceContext._get_tracestate_values(
                [member.strip() for member in tracestate.split(",")]
            )
        except (TypeError, ValueError):
            pass
        else:
            # The Durable host can clear the W3C sampled flag while retaining a
            # Datadog keep decision in tracestate. Preserve that decision, as the
            # JavaScript tracer does, so the reconnected trace is not dropped.
            if propagated_priority is not None and propagated_priority >= AUTO_KEEP:
                context.sampling_priority = propagated_priority

    return context


class FunctionInvocationSubscriber(TracingSubscriber[FunctionInvocationEvent]):
    event_names = (FunctionInvocationEvent.event_name,)

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: FunctionInvocationEvent = ctx.event
        event.tags["aas.function.name"] = event.function_name  # codespell:ignore
        event.tags["aas.function.trigger"] = event.trigger  # codespell:ignore
        if event.trigger != "Http":
            event.resource = f"{event.trigger} {event.function_name}"
        _populate_messaging_tags(event)
        for carrier in event.parent_carriers:
            parent_context = _context_from_carrier(carrier)
            if parent_context is not None:
                event.distributed_context = parent_context
                event.use_active_context = False
                break
        super()._on_context_started(ctx)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: FunctionInvocationEvent = ctx.event
        link_message_carriers(ctx)
        if event.trigger == "Http":
            span = span_from_context(ctx)
            req = event.http_request
            path = parse.urlparse(req.url).path
            set_instrumentation_resource(span, f"{req.method} {path}")
            set_http_meta(
                span,
                event.integration_config,
                method=req.method,
                url=req.url,
                request_headers=event.request_headers,
                request_body=req.get_body(),
                route=path,
            )

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: FunctionInvocationEvent = ctx.event
        if event.trigger == "Http":
            res = event.http_response
            set_http_meta(
                span_from_context(ctx),
                event.integration_config,
                # The function can return any value, such as a str, which the host converts to a response.
                status_code=getattr(res, "status_code", None) if res else None,
                response_headers=getattr(res, "headers", None) if res else None,
            )
