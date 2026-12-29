from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from typing import Any
from typing import Callable
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanKind
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


class LlmEvents(Enum):
    LLM_REQUEST = "llm.request"
    LLM_CALL = "llm.call"
    LLM_REQUEST_SEND = "llm.request.send"


@dataclass
class LlmRequestEvent(TracingEvent):
    """LLM request event for all LLM integrations.

    Carries everything needed for span creation and for the products that tag the span
    through the SpanLifecycleEvents dispatched for llm.request.
    """

    event_name = LlmEvents.LLM_REQUEST.value
    span_kind = SpanKind.CLIENT

    # None when the request has no model provider (for example LangChain chains and tools).
    provider: Optional[str] = event_field()
    model: Optional[str] = event_field(default=None)
    # Positional request arguments, for integrations whose wrapped calls accept them.
    request_args: tuple[Any, ...] = event_field(default=())
    request_kwargs: dict[str, Any] = event_field(default_factory=dict)
    submit_to_llmobs: bool = event_field(default=False)
    instance: Optional[Any] = event_field(default=None)
    response: Optional[Any] = event_field(default=None)
    operation: str = event_field(default="")
    # Overrides the default "<component>.request" span name.
    span_name: Optional[str] = event_field(default=None)
    # True while another integration is expected to emit the LLM span and the provider call has not started.
    # When the request ends in that state, for example blocked, LLMObs submits this span as the LLM span.
    provider_span_pending: bool = event_field(default=False)

    # Override ClassVar from TracingEvent with an instance field so products can set the
    # span_type per request (for example LLMObs, when the request is submitted to it).
    span_type: Optional[str] = field(init=False)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.operation_name = self.span_name or f"{self.component}.request"
        self.span_type = None


@dataclass
class LlmCallEvent(Event):
    """One LLM call, for products that act on it with ContextSubscriber, for example to stop it before the provider.
    on_ended does not run when on_started raises, and must not block a stream: block in on_started.
    """

    event_name = LlmEvents.LLM_CALL.value

    # The integration making the call, so subscribers can read its request format.
    component: str = event_field()
    operation: str = event_field()
    request_args: tuple[Any, ...] = event_field(default=())
    request_kwargs: dict[str, Any] = event_field(default_factory=dict)
    stream: bool = event_field(default=False)
    # Another integration, for example OpenAI, is expected to emit the LLM span of this call.
    provider_span_expected: bool = event_field(default=False)
    response: Optional[Any] = event_field(default=None)


@dataclass
class LlmRequestSendEvent(Event):
    """Dispatched just before an integration sends an LLM request.

    A product that takes part in sending sets invoke; the integration then returns invoke(send)
    instead of send(). send issues one attempt and reads request_kwargs when called, so invoke may
    change them first, or call send once more after a failure. span is None when the integration
    does not trace the call (a raw-response stream), in which case invoke is ignored.
    """

    event_name = LlmEvents.LLM_REQUEST_SEND.value
    component: str
    request_kwargs: dict[str, Any]
    span: Optional[Any] = None
    instance: Optional[Any] = None
    operation_id: str = ""
    is_async: bool = False
    # send returns the stream without awaiting; the request goes out when it is first pulled.
    stream: bool = False
    invoke: Optional[Callable[[Callable[[], Any]], Any]] = None
