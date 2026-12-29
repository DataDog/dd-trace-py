from collections.abc import Mapping
import functools
from typing import Any
from typing import Callable
from typing import NamedTuple
from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.langchain.constants import COMPONENT
from ddtrace.contrib.internal.langchain.constants import STREAM_PULL_AFTER_EVENT
from ddtrace.contrib.internal.langchain.constants import STREAM_PULL_BEFORE_EVENT
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.llmobs._constants import PROXY_REQUEST
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.langchain import LangChainIntegration
from ddtrace.llmobs._llmobs import LLMObs
from ddtrace.llmobs._model_ab import acall_with_assignment
from ddtrace.llmobs._model_ab import astream_with_assignment
from ddtrace.llmobs._model_ab import call_with_assignment
from ddtrace.llmobs._model_ab import stream_with_assignment
from ddtrace.llmobs._model_ab.providers import ANTHROPIC
from ddtrace.llmobs._model_ab.providers import OPENAI


def _enabled_integration() -> Optional[LangChainIntegration]:
    integration = get_integration("langchain")
    if not isinstance(integration, LangChainIntegration) or not integration.llmobs_enabled:
        return None
    return integration


def _on_prompt_template_invoked(instance: Any, prompt: Any, args: Any, kwargs: dict[str, Any]) -> None:
    integration = _enabled_integration()
    if integration is not None:
        integration.handle_prompt_template_invoke(instance, prompt, args, kwargs)


def _on_language_model_invoke(instance: Any, args: Any, kwargs: dict[str, Any]) -> None:
    integration = _enabled_integration()
    if integration is not None:
        integration.handle_llm_invoke(instance, args, kwargs)


_LLMOBS_CALLER_CONTEXT_KEY = "llmobs"


def _on_stream_pull_before(span: Any, state: dict[str, Any]) -> None:
    # The tracer activates the stream's span for each pull; mirror it on the LLMObs context so spans
    # started while pulling the chunk keep the stream's span as their LLMObs parent.
    if span.span_type == SpanTypes.LLM and not span.finished and _enabled_integration() is not None:
        provider = LLMObs._instance._llmobs_context_provider
        state[_LLMOBS_CALLER_CONTEXT_KEY] = provider.active()
        provider.activate(span)


def _on_stream_pull_after(span: Any, state: dict[str, Any]) -> None:
    # Only restore what the before hook saved, so a pull that started while LLMObs was disabled
    # leaves the LLMObs context alone.
    if _LLMOBS_CALLER_CONTEXT_KEY in state:
        LLMObs._instance._llmobs_context_provider.activate(state[_LLMOBS_CALLER_CONTEXT_KEY])


def _on_request_send(event: LlmRequestSendEvent) -> None:
    """Take part in sending a LangChain model call when its span is the LLM span: swap the model, fall back once.

    With the provider's own integration on, or behind an instrumented proxy, the LangChain span is a workflow and
    the provider's span is the LLM span, which is swapped there; swapping here as well would swap twice. This is
    the rule LangChainIntegration applies at span finish.
    """
    if event.component != COMPONENT or event.span is None or not config._llmobs_model_ab_enabled:
        return
    if _enabled_integration() is None:
        return
    span, instance, kwargs = event.span, event.instance, event.request_kwargs
    if _handed_off_from_stream(span, instance):
        # stream() hands off to invoke() when the model doesn't stream; the stream already took part.
        return
    rules = _LANGCHAIN_PROVIDERS.get(str(getattr(instance, "_llm_type", "")))
    if rules is None:
        return
    if LLMObs._integration_is_enabled(rules.integration) or span._get_ctx_item(PROXY_REQUEST) is True:
        return
    # LangChain merges these over the request, so a model in them is the one sent, whatever we swap.
    model_kwargs = getattr(instance, "model_kwargs", None)
    for value in (model_kwargs, getattr(instance, "extra_body", None), _get(model_kwargs, "extra_body")):
        if isinstance(value, Mapping) and "model" in value:
            return
    model = kwargs.get("model") or getattr(instance, rules.model_attr, None)
    base_url = rules.base_url(instance, event.is_async)
    if not isinstance(model, str) or base_url is None:
        return
    # Eligibility judges the provider by the base URL of the client that sends the request.
    span._set_ctx_item(REQUEST_BASE_URL, base_url)
    # A model kwarg overrides the instance's for this call only; the instance is shared across threads.
    kwargs["model"] = model
    if event.stream:
        wrap: Any = astream_with_assignment if event.is_async else stream_with_assignment
    else:
        wrap = acall_with_assignment if event.is_async else call_with_assignment
    if event.stream:
        span._set_ctx_item(_STREAMING_MODEL_KEY, instance)
    event.invoke = functools.partial(wrap, span, kwargs, provider=rules.provider)


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else None


# The model whose stream takes part in sending, on that stream's span.
_STREAMING_MODEL_KEY = "_llmobs.model_ab.langchain_streaming_model"


def _handed_off_from_stream(span: Any, instance: Any) -> bool:
    """Whether this call is the invoke() that an enclosing stream() of the same model handed off to.

    Other model calls made while the stream runs, such as one from a callback, are independent requests.
    """
    parent = span._parent
    while parent is not None:
        if parent._get_ctx_item(_STREAMING_MODEL_KEY) is instance:
            return True
        parent = parent._parent
    return False


def _openai_base_url(instance: Any, is_async: bool) -> Optional[str]:
    """The base URL of the OpenAI client the call goes through, or None if it cannot be found."""
    client = getattr(instance, "root_async_client" if is_async else "root_client", None)
    if client is None:
        # The completions LLM, or a client passed in by the application, holds only an API resource.
        resource = getattr(instance, "async_client" if is_async else "client", None)
        client = getattr(resource, "_client", None)
    return _base_url_of(client)


def _anthropic_base_url(instance: Any, is_async: bool) -> Optional[str]:
    """The base URL of the Anthropic client the call goes through (the application's own, if it passed one)."""
    return _base_url_of(getattr(instance, "_async_client" if is_async else "_client", None))


def _base_url_of(client: Any) -> Optional[str]:
    base_url = getattr(client, "base_url", None)
    return str(base_url) if base_url else None


class _LangChainProvider(NamedTuple):
    # The model A/B provider whose rules judge the call.
    provider: str
    # The integration whose own span is the LLM span when it is enabled, as LangChainIntegration maps it.
    integration: str
    # The model's attribute, when the call passes no model.
    model_attr: str
    base_url: Callable[[Any, bool], Optional[str]]


_OPENAI = _LangChainProvider(OPENAI, "openai", "model_name", _openai_base_url)

# By _llm_type: models that apply a per-call model kwarg to the request. Bedrock and Gemini models don't, so only
# their own integrations swap them.
_LANGCHAIN_PROVIDERS: dict[str, _LangChainProvider] = {
    # langchain_openai's ChatOpenAI, OpenAI and AzureChatOpenAI. Azure's completions LLM ("azure") always names
    # its deployment in the URL, so eligibility would reject it anyway.
    "openai-chat": _OPENAI,
    "openai": _OPENAI,
    "azure-openai-chat": _OPENAI,
    # langchain_anthropic's ChatAnthropic only: AnthropicLLM is deprecated, and LangChainIntegration keeps its span
    # an LLM span even with the anthropic integration on, so both would swap.
    "anthropic-chat": _LangChainProvider(ANTHROPIC, "anthropic", "model", _anthropic_base_url),
}


def listen() -> None:
    register("langchain", LangChainIntegration)
    # Prompt templates are not spans, so they reach LLMObs through plain core events. The
    # listeners are deduplicated by identity and no-op once the component is unregistered.
    core.on("langchain.prompt_template.invoke.after", _on_prompt_template_invoked)
    core.on("langchain.language_model.invoke.before", _on_language_model_invoke)
    core.on(STREAM_PULL_BEFORE_EVENT, _on_stream_pull_before)
    core.on(STREAM_PULL_AFTER_EVENT, _on_stream_pull_after)
    core.on(LlmRequestSendEvent.event_name, _on_request_send)


def unlisten() -> None:
    unregister("langchain")
    # Unlike the listeners above, this one changes how calls are sent, so it does not linger.
    core.reset_listeners(LlmRequestSendEvent.event_name, _on_request_send)
