"""Data that integrations learn about an operation while its context is open."""

from dataclasses import dataclass
from typing import Any
from typing import NamedTuple
from typing import Optional
from typing import Union

from ddtrace.internal import core
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


class OperationError(NamedTuple):
    """An error that the library reported without an exception."""

    type: Optional[str] = None
    message: Optional[str] = None


@dataclass
class ContextUpdateEvent(Event):
    """Report data now instead of when the context ends. Only the fields that are set are reported.

    Use it if the data must be visible before the end, for example to sampling, to child operations, or because the
    operation can last for hours. Otherwise, change the event of the context: what differs when the context ends is
    reported then.
    """

    event_name = "context.update"

    # None: whatever span is active, which can be one that the application opened.
    context: Optional[core.ExecutionContext[Any]] = event_field(default=None)
    resource: Optional[str] = event_field(default=None)
    tags: dict[str, Union[str, int, float]] = event_field(default_factory=dict)
    error: Optional[Union[BaseException, OperationError]] = event_field(default=None)
    # Keep the trace whatever the sampling rules say.
    keep: bool = event_field(default=False)
