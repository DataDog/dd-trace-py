"""Data that integrations learn about an operation while its context is open."""

from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.internal import core
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


@dataclass
class ContextUpdateEvent(Event):
    """Add tags, or change the resource, of an operation that has started. Only the fields that are set are reported.

    This is the way to report what the integration learns during the operation, for example from the response. The span
    does not get later changes to the tags of the event that started it.
    """

    event_name = "context.update"

    # None: whatever span is active, which can be one that the application opened.
    context: Optional[core.ExecutionContext[Any]] = event_field(default=None)
    resource: Optional[str] = event_field(default=None)
    tags: dict[str, Union[str, int, float]] = event_field(default_factory=dict)
