"""Send a traced LangChain model call, letting a product take part in sending it."""

from collections.abc import Callable
from typing import Any

from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.langchain.constants import COMPONENT
from ddtrace.contrib.internal.langchain.constants import MODEL_TAG
from ddtrace.internal import core
from ddtrace.internal.span_bus import span_from_context


def send_request(
    ctx: core.ExecutionContext[Any],
    func: Callable[..., Any],
    instance: Any,
    operation: str,
    args: Any,
    kwargs: dict[str, Any],
    is_async: bool = False,
    stream: bool = False,
) -> Any:
    """Call the model, letting a product that takes part in sending (model A/B) wrap the attempt.

    The product changes a copy of kwargs, so the span's own request data (read at finish) keeps what the
    application passed. Each attempt records the model it sends once a product has changed it, so a
    fallback to the application's model is recorded too.
    """
    if not core.has_listeners(LlmRequestSendEvent.event_name):
        return func(*args, **kwargs)
    span = span_from_context(ctx)
    request_kwargs = dict(kwargs)
    # A model the product added to the request when the application passed none.
    added_model: Any = None
    tagged = False

    def send() -> Any:
        nonlocal tagged
        model = request_kwargs.get("model")
        if span is not None and model is not None and (tagged or model != kwargs.get("model")):
            span._set_attribute(MODEL_TAG, str(model))
            tagged = True
        if added_model is not None and model == added_model:
            # Unchanged, the added model is left out: LangChain keys its LLM cache on the call's kwargs.
            return func(*args, **{key: value for key, value in request_kwargs.items() if key != "model"})
        return func(*args, **request_kwargs)

    event = LlmRequestSendEvent(
        component=COMPONENT,
        request_kwargs=request_kwargs,
        span=span,
        instance=instance,
        operation_id=operation,
        is_async=is_async,
        stream=stream,
    )
    core.dispatch_event(event)
    if "model" not in kwargs:
        added_model = request_kwargs.get("model")
    return event.invoke(send) if event.invoke is not None and span is not None else send()
