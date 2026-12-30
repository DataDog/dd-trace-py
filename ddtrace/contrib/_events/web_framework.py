"""Shared event definitions, and the response of a request that a product blocked."""

from typing import Any
from typing import Callable
from typing import Optional

from ddtrace._trace.web_framework import WebFrameworkEvents as WebFrameworkEvents
from ddtrace._trace.web_framework import WebFrameworkRequestEvent as WebFrameworkRequestEvent
from ddtrace._trace.web_framework import WebFrameworkResponseStartedEvent as WebFrameworkResponseStartedEvent
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal._exceptions import find_exception
from ddtrace.internal.core.events.web import ResponseOverride
from ddtrace.internal.core.events.web import WebRequestBlockedEvent
from ddtrace.internal.settings.integration import IntegrationConfig


def blocked_response(
    context: core.ExecutionContext[Any],
    exception: Optional[BaseException] = None,
    *,
    method: Optional[str],
    get_url: Callable[[], Optional[str]],
    query: Optional[str],
    raw_uri: Optional[str] = None,
    integration_config: Optional[IntegrationConfig] = None,
) -> Optional[ResponseOverride]:
    """Return the response to send if a product blocked the request, None otherwise.

    context is the request context, whose event is a WebFrameworkRequestEvent. integration_config is only needed if
    another integration opened that context, or if it can have ended.

    Pass the exception raised by the application to learn whether a product raised it (possibly in an exception group)
    to block the request. Such an exception blocks even if no product provides the response. For any other exception,
    this returns None and the integration raises it again.
    """
    blocking_exception = None
    if exception is not None:
        blocking_exception = find_exception(exception, BlockingException)
        if blocking_exception is None:
            return None
    elif not core.has_listeners(WebRequestBlockedEvent.event_name):
        return None
    event = WebRequestBlockedEvent(
        context=context,
        exception=blocking_exception,
        method=method,
        get_url=get_url,
        query=query,
        raw_uri=raw_uri,
        integration_config=integration_config,
    )
    core.dispatch_event(event)
    if event.response_override is None and blocking_exception is not None:
        return 403, {}, b""
    return event.response_override
