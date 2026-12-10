import functools
from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib._events.openai_live import OpenAILiveSessionEvent
from ddtrace.contrib._events.openai_realtime import OpenAIRealtimeSessionEvent
from ddtrace.contrib.internal.openai._constants import COMPONENT
from ddtrace.internal import core
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.openai import OpenAIIntegration
from ddtrace.llmobs._integrations.openai_live import LiveCaptureContext
from ddtrace.llmobs._integrations.openai_live import OpenAILiveObserver
from ddtrace.llmobs._integrations.openai_realtime import _RealtimeState
from ddtrace.llmobs._model_ab import acall_with_assignment
from ddtrace.llmobs._model_ab import call_with_assignment
from ddtrace.llmobs._model_ab.eligibility import OPENAI


def _enabled_integration() -> Optional[OpenAIIntegration]:
    integration = get_integration(COMPONENT)
    if not isinstance(integration, OpenAIIntegration) or not integration.llmobs_enabled:
        return None
    return integration


def _on_realtime_session(event: OpenAIRealtimeSessionEvent) -> None:
    # Realtime sessions are only observed for LLMObs, so leave the connection untouched while it is disabled.
    integration = _enabled_integration()
    if integration is not None:
        event.observer = _RealtimeState(integration, client=event.client, model=event.model)


def _on_request_send(event: LlmRequestSendEvent) -> None:
    """Take part in sending an OpenAI request when model A/B is on: swap the model, fall back once."""
    if event.component != COMPONENT or not config._llmobs_model_ab_enabled:
        return
    integration = _enabled_integration()
    if integration is None:
        return
    if event.span is None:
        # Raw-response streams are not traced here, so they are never swapped. Frameworks such as litellm stream
        # this way and trace the call themselves; a span of our own would record each call twice.
        return
    wrap = acall_with_assignment if event.is_async else call_with_assignment
    event.invoke = functools.partial(wrap, event.span, event.request_kwargs, provider=OPENAI)


def listen() -> None:
    register(COMPONENT, OpenAIIntegration)
    core.on(OpenAIRealtimeSessionEvent.event_name, _on_realtime_session)
    core.on(OpenAILiveSessionEvent.event_name, _on_live_session)
    core.on(LlmRequestSendEvent.event_name, _on_request_send)


def unlisten() -> None:
    unregister(COMPONENT)
    core.reset_listeners(OpenAIRealtimeSessionEvent.event_name, _on_realtime_session)
    core.reset_listeners(OpenAILiveSessionEvent.event_name, _on_live_session)
    core.reset_listeners(LlmRequestSendEvent.event_name, _on_request_send)


def _on_live_session(event: OpenAILiveSessionEvent) -> None:
    integration = _enabled_integration()
    if integration is not None:
        capture_context = event.capture_context
        if not isinstance(capture_context, LiveCaptureContext):
            capture_context = None
        observer = OpenAILiveObserver(integration, client=event.client, capture_context=capture_context)
        event.observer = observer
        event.capture_context = observer.capture_context
