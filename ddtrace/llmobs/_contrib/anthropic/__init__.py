import functools
from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.anthropic._constants import COMPONENT
from ddtrace.internal import core
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration
from ddtrace.llmobs._model_ab import acall_with_assignment
from ddtrace.llmobs._model_ab import call_with_assignment
from ddtrace.llmobs._model_ab.providers import ANTHROPIC


def _enabled_integration() -> Optional[AnthropicIntegration]:
    integration = get_integration(COMPONENT)
    if not isinstance(integration, AnthropicIntegration) or not integration.llmobs_enabled:
        return None
    return integration


def _on_request_send(event: LlmRequestSendEvent) -> None:
    """Take part in sending an Anthropic messages request when model A/B is on: swap the model, fall back once."""
    if event.component != COMPONENT or event.span is None or not config._llmobs_model_ab_enabled:
        return
    integration = _enabled_integration()
    if integration is None:
        return
    # Eligibility judges the provider by the base URL of the client that sends the request, which also tells
    # Anthropic's API apart from Bedrock, Vertex AI and proxies reached through the same SDK.
    base_url = integration._get_base_url(instance=event.instance)
    if base_url is None:
        return
    event.span._set_ctx_item(REQUEST_BASE_URL, base_url)
    wrap = acall_with_assignment if event.is_async else call_with_assignment
    event.invoke = functools.partial(wrap, event.span, event.request_kwargs, provider=ANTHROPIC)


def listen() -> None:
    register(COMPONENT, AnthropicIntegration)
    core.on(LlmRequestSendEvent.event_name, _on_request_send)


def unlisten() -> None:
    unregister(COMPONENT)
    core.reset_listeners(LlmRequestSendEvent.event_name, _on_request_send)
