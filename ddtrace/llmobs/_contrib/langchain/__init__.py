from typing import Any
from typing import Optional

from ddtrace.contrib.internal.langchain.constants import STREAM_PULL_AFTER_EVENT
from ddtrace.contrib.internal.langchain.constants import STREAM_PULL_BEFORE_EVENT
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.core import ContextVarKey
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.langchain import LangChainIntegration
from ddtrace.llmobs._utils import activate_llmobs_context
from ddtrace.llmobs._utils import get_llmobs_context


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
        state[_LLMOBS_CALLER_CONTEXT_KEY] = get_llmobs_context(ContextVarKey.LLMOBS)
        activate_llmobs_context(ContextVarKey.LLMOBS, span)


def _on_stream_pull_after(span: Any, state: dict[str, Any]) -> None:
    # Only restore what the before hook saved, so a pull that started while LLMObs was disabled
    # leaves the LLMObs context alone.
    if _LLMOBS_CALLER_CONTEXT_KEY in state:
        activate_llmobs_context(ContextVarKey.LLMOBS, state[_LLMOBS_CALLER_CONTEXT_KEY])


def listen() -> None:
    register("langchain", LangChainIntegration)
    # Prompt templates are not spans, so they reach LLMObs through plain core events. The
    # listeners are deduplicated by identity and no-op once the component is unregistered.
    core.on("langchain.prompt_template.invoke.after", _on_prompt_template_invoked)
    core.on("langchain.language_model.invoke.before", _on_language_model_invoke)
    core.on(STREAM_PULL_BEFORE_EVENT, _on_stream_pull_before)
    core.on(STREAM_PULL_AFTER_EVENT, _on_stream_pull_after)


def unlisten() -> None:
    unregister("langchain")
