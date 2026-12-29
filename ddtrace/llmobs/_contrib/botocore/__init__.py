import functools
from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.botocore.constants import BEDROCK_COMPONENT
from ddtrace.internal import core
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations import BedrockIntegration
from ddtrace.llmobs._model_ab import call_with_assignment
from ddtrace.llmobs._model_ab.providers import BEDROCK


# Converse takes the same request for every model. InvokeModel bodies are model-family specific, so a model
# from another family would get a body it cannot read: those requests never have their model swapped.
_SWAPPABLE_OPERATIONS = frozenset({"Converse", "ConverseStream"})


def _enabled_integration() -> Optional[BedrockIntegration]:
    integration = get_integration(BEDROCK_COMPONENT)
    if not isinstance(integration, BedrockIntegration) or not integration.llmobs_enabled:
        return None
    return integration


def _on_request_send(event: LlmRequestSendEvent) -> None:
    """Take part in sending a Bedrock Converse request when model A/B is on: swap the model, fall back once.

    ConverseStream sends its HTTP request in the API call and returns the open event stream, so errors that
    reject the model surface there and are retried like Converse's. Errors inside the stream are not retried.
    """
    if event.component != BEDROCK_COMPONENT or event.span is None or not config._llmobs_model_ab_enabled:
        return
    if event.operation_id not in _SWAPPABLE_OPERATIONS:
        return
    integration = _enabled_integration()
    if integration is None:
        return
    # Eligibility judges the provider by the endpoint the request goes to.
    base_url = integration._get_base_url(instance=event.instance)
    if base_url:
        event.span._set_ctx_item(REQUEST_BASE_URL, base_url)
    event.invoke = functools.partial(call_with_assignment, event.span, event.request_kwargs, provider=BEDROCK)


def listen() -> None:
    register(BEDROCK_COMPONENT, BedrockIntegration)
    core.on(LlmRequestSendEvent.event_name, _on_request_send)


def unlisten() -> None:
    unregister(BEDROCK_COMPONENT)
    core.reset_listeners(LlmRequestSendEvent.event_name, _on_request_send)
