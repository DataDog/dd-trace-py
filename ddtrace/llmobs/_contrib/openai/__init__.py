from typing import Any
from typing import Optional

from ddtrace.contrib._events.openai_realtime import OpenAIRealtimeSessionEvent
from ddtrace.contrib.internal.openai._constants import BASE_URL
from ddtrace.contrib.internal.openai._constants import COMPONENT
from ddtrace.contrib.internal.openai._constants import provider_name
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.llmobs._constants import PROXY_REQUEST
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.openai import OpenAIIntegration
from ddtrace.llmobs._integrations.openai_realtime import _RealtimeState
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data


_V2_INTEGRATION = "v2.openai.llmobs.integration"


def _on_v2_started(span: _LLMObsSpan, instance: Any, kwargs: dict[str, Any], operation: str) -> None:
    integration = _enabled_integration()
    if integration is None:
        return
    base_url = integration._get_base_url(instance=instance)
    if integration._is_instrumented_proxy_url(base_url):
        span._set_ctx_item(PROXY_REQUEST, True)
    span._set_ctx_item(BASE_URL, base_url)
    span._set_ctx_item(_V2_INTEGRATION, integration)
    span._set_attribute("component", COMPONENT)
    span._set_attribute("openai.request.provider", provider_name(base_url or ""))
    if isinstance(kwargs.get("model"), str):
        span._set_attribute("openai.request.model", kwargs["model"])
    span.span_type = SpanTypes.LLM
    _annotate_llmobs_span_data(span, kind="workflow" if span._get_ctx_item(PROXY_REQUEST) else "llm")
    integration._annotate_integration_tag(span)
    # The native start callback ran before the OTel-created span could be classified.
    core.dispatch("v2.llmobs.span.start", (span,))


def _on_v2_finished(
    span: _LLMObsSpan, args: tuple[Any, ...], kwargs: dict[str, Any], response: Any, operation: str
) -> None:
    integration = span._get_ctx_item(_V2_INTEGRATION)
    if integration is None:
        return
    model = getattr(response, "model", None)
    if isinstance(model, str):
        span._set_attribute("openai.response.model", model)
    integration.llmobs_set_tags(span, list(args), kwargs, response=response, operation=operation)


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


def listen() -> None:
    register(COMPONENT, OpenAIIntegration)
    core.on(OpenAIRealtimeSessionEvent.event_name, _on_realtime_session)
    core.on("v2.openai.request.started", _on_v2_started)
    core.on("v2.openai.request.finished", _on_v2_finished)


def unlisten() -> None:
    unregister(COMPONENT)
    core.reset_listeners(OpenAIRealtimeSessionEvent.event_name, _on_realtime_session)
    core.reset_listeners("v2.openai.request.started", _on_v2_started)
    # The finish listener retains each admitted request's integration across unpatch.
