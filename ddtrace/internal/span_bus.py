import logging
import typing as t

from ddtrace.internal import core


if t.TYPE_CHECKING:
    from ddtrace._trace.span import Span  # noqa:F401

log = logging.getLogger(__name__)


def find_context_with_span() -> t.Optional[core.ExecutionContext[t.Any]]:
    """Return the current context or its nearest parent that has a span. Spans of the application have no context."""
    current: t.Optional[core.ExecutionContext[t.Any]] = core.current
    while current is not None and find_span_on_context(current) is None:
        current = current._parent
    return current


def get_span() -> t.Optional["Span"]:
    ctx = find_context_with_span()
    return None if ctx is None else find_span_on_context(ctx)


def get_root_span() -> t.Optional["Span"]:
    span = get_span()
    tracer = core.root.get_item("tracer")
    if span is None:
        return None if tracer is None else tracer.current_root_span()
    return span._local_root or span


def find_span_on_context(ctx: core.ExecutionContext[t.Any]) -> t.Optional["Span"]:
    """Return the context's own span without creating one or searching parents."""
    span: t.Optional[Span] = ctx.get_item("_inner_span")
    return span


def span_from_context(ctx: core.ExecutionContext[t.Any]) -> "Span":
    if ctx.get_item("_inner_span") is None:
        log.warning(
            "No span found in %s. "
            "This may indicate the context.started event handler did not set a span. "
            "Creating fallback 'default' span.",
            ctx,
        )
        tracer = ctx.find_item("tracer")
        ctx.set_item("_inner_span", tracer.current_span() or tracer.trace("default"))
    return ctx["_inner_span"]  # type: ignore


def store_span_on_context(ctx: core.ExecutionContext[t.Any], value: "Span") -> None:
    ctx.set_item("_inner_span", value)
    if "span_key" in ctx._data:
        ctx._data[ctx._data["span_key"]] = value
