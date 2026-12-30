"""LLMObs subscriber for the spans of every LLM integration, selected by the request's component."""

from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal.core.span_lifecycle import SpanLifecycleListener
from ddtrace.internal.span_bus import span_from_context
from ddtrace.llmobs._constants import GATEWAY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY
from ddtrace.llmobs._constants import PROXY_REQUEST
from ddtrace.llmobs._integration_api import start_span_as_llm
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._registration import LLM_SUBSCRIBERS


_CONTEXT_KEY = "llmobs.integration"

_integration_classes: dict[str, type[BaseLLMIntegration]] = {}
_integrations: dict[str, BaseLLMIntegration] = {}
_integration_lock = forksafe.RLock()


def register(component: str, integration_cls: type[BaseLLMIntegration]) -> None:
    with _integration_lock:
        _integration_classes[component] = integration_cls
    LLM_SUBSCRIBERS.register()


def unregister(component: str) -> None:
    with _integration_lock:
        _integration_classes.pop(component, None)
        _integrations.pop(component, None)
    # Shared listeners remain registered for other components and in-flight requests.


def integration_for(component: Optional[str]) -> Optional[BaseLLMIntegration]:
    if component is None:
        return None
    integration_cls = _integration_classes.get(component)
    if integration_cls is None:
        return None
    integration = _integrations.get(component)
    if integration is None:
        # Serialize creation with unpatch so an old request cannot repopulate a cleared cache.
        # Cached lookups retain a local reference and do not need the lock.
        with _integration_lock:
            integration_cls = _integration_classes.get(component)
            if integration_cls is None:
                return None
            integration = _integrations.get(component)
            if integration is None:
                integration = integration_cls(integration_config=getattr(config, component))
                _integrations[component] = integration
    return integration


class LLMObsLlmSubscriber(SpanLifecycleListener):
    """Tags the llm.request spans of every LLM integration, selected by the request's component.

    Runs whether or not LLMObs is enabled, so APM spans carry the LLMObs shadow tags either way.
    """

    event_names = (LlmRequestEvent.event_name,)

    @classmethod
    def on_starting(cls, ctx: core.ExecutionContext[LlmRequestEvent]) -> None:
        event = ctx.event
        integration = integration_for(event.component)
        if integration is None:
            return
        # Keep the request's integration on its context so the request finishes with the one it started with.
        ctx.set_item(_CONTEXT_KEY, integration)
        if not integration.llmobs_enabled:
            return
        if event.submit_to_llmobs:
            event.span_type = SpanTypes.LLM
        gateway = integration._llmobs_gateway(event.request_kwargs)
        if gateway:
            # Set it also when this span is not submitted: another integration can emit the llm span below it.
            ctx.set_item(GATEWAY, gateway)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[LlmRequestEvent]) -> None:
        integration: Optional[BaseLLMIntegration] = ctx.get_item(_CONTEXT_KEY)
        if integration is None:
            return
        event = ctx.event
        span = span_from_context(ctx)
        if event.submit_to_llmobs:
            span._set_attribute(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY, 1 if integration.llmobs_enabled else 0)
        integration._set_base_span_tags(
            span,
            model=event.model,
            provider=event.provider,
            instance=event.instance,
        )
        base_url = integration._get_base_url(instance=event.instance, request_kwargs=event.request_kwargs)
        if integration._is_instrumented_proxy_url(base_url):
            span._set_ctx_item(PROXY_REQUEST, True)
        integration._annotate_integration_tag(span)
        integration._stamp_llmobs_span_kind_at_start(
            span, event.operation, operation=event.operation, instance=event.instance
        )
        integration._on_request_span_started(
            span, instance=event.instance, operation=event.operation, request_kwargs=event.request_kwargs
        )

    @classmethod
    def on_finishing(cls, ctx: core.ExecutionContext[LlmRequestEvent]) -> None:
        integration: Optional[BaseLLMIntegration] = ctx.get_item(_CONTEXT_KEY)
        if integration is None:
            return
        event = ctx.event
        span = span_from_context(ctx)
        if event.provider_span_pending and not event.submit_to_llmobs:
            # The request ended before its provider call, so the LLM span expected from another integration
            # does not exist: submit this span as the LLM span instead.
            span._set_attribute(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY, 1 if integration.llmobs_enabled else 0)
            if integration.llmobs_enabled:
                start_span_as_llm(span)
        integration.llmobs_set_tags(
            span,
            args=list(event.request_args),
            kwargs=event.request_kwargs,
            response=event.response,
            operation=event.operation,
        )
