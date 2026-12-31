from typing import Optional
from typing import TypeVar

from ddtrace._trace.events import TracingEvent
from ddtrace.internal import core


_TracingEventType = TypeVar("_TracingEventType", bound=TracingEvent)


def context_with_late_service(
    event: _TracingEventType, service: Optional[str]
) -> core.ExecutionContext[_TracingEventType]:
    """Open the context of a span that gets its service right after it starts, and only then.

    A span that starts with its own service does not get the ``version`` tag of its parent.
    """
    event.resolve_service_on_end = False
    ctx = core.context_with_event(event)
    ctx.set_item("service", service)
    return ctx
