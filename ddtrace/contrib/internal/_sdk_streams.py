"""Core event on the event source of Anthropic and OpenAI SDK streams.

Every SDK consumer reads the events of Stream.__stream__(), which the SDK calls once per stream.
"""

from typing import Any
from typing import Callable

from ddtrace.internal import core


ANTHROPIC_STREAM_CREATED = "anthropic.stream.created"
OPENAI_STREAM_CREATED = "openai.stream.created"


class StreamEvents:
    """The event source of a new SDK stream; a listener may replace iterator.

    response is the httpx response of the stream, whose request is the one the SDK sent.
    """

    __slots__ = ("response", "iterator", "is_async")

    def __init__(self, response: Any, iterator: Any, is_async: bool) -> None:
        self.response = response
        self.iterator = iterator
        self.is_async = is_async


def traced_stream_events(created_event: str, is_async: bool) -> Callable[..., Any]:
    """Wrapper for Stream.__stream__ that dispatches created_event and returns the events a listener leaves."""

    def wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
        events = func(*args, **kwargs)
        if not core.has_listeners(created_event):
            return events
        carrier = StreamEvents(getattr(instance, "response", None), events, is_async)
        core.dispatch(created_event, (carrier,))
        return carrier.iterator

    return wrapper
