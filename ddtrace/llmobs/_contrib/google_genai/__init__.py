from collections.abc import Mapping
import functools
from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.google_genai._constants import COMPONENT
from ddtrace.internal import core
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.llmobs._constants import PROXY_REQUEST
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.google_genai import GoogleGenAIIntegration
from ddtrace.llmobs._model_ab import acall_with_assignment
from ddtrace.llmobs._model_ab import astream_with_assignment
from ddtrace.llmobs._model_ab import call_with_assignment
from ddtrace.llmobs._model_ab import stream_with_assignment
from ddtrace.llmobs._model_ab.providers import GOOGLE


def _on_request_send(event: LlmRequestSendEvent) -> None:
    """Take part in sending a google-genai generate request when model A/B is on: swap the model, fall back once."""
    if event.component != COMPONENT or event.span is None or not config._llmobs_model_ab_enabled:
        return
    integration = get_integration(COMPONENT)
    if not isinstance(integration, GoogleGenAIIntegration) or not integration.llmobs_enabled:
        return
    span, kwargs = event.span, event.request_kwargs
    if span._get_ctx_item(PROXY_REQUEST) is True or not _is_swappable_model(kwargs.get("model")):
        return
    request_config = kwargs.get("config")
    # A context cache is created for one model; another model cannot read it.
    if _get_attr(request_config, "cached_content", None):
        return
    # Automatic function calling runs the app's tools between requests; a fallback would run them again.
    if _runs_automatic_function_calling(request_config):
        return
    base_url = _request_base_url(event.instance, request_config)
    if base_url is None:
        return
    # Eligibility judges the provider by the base URL the request goes to.
    span._set_ctx_item(REQUEST_BASE_URL, base_url)
    if event.stream:
        wrap: Any = astream_with_assignment if event.is_async else stream_with_assignment
    else:
        wrap = acall_with_assignment if event.is_async else call_with_assignment
    event.invoke = functools.partial(wrap, span, kwargs, provider=GOOGLE)


def _is_swappable_model(model: Any) -> bool:
    """A Gemini model id, bare or as models/<id>.

    Tuned models, endpoints and partner models (tunedModels/..., projects/..., publishers/...) belong to one
    project or publisher, so no other model is a drop-in for them.
    """
    return isinstance(model, str) and "/" not in model.removeprefix("models/")


def _runs_automatic_function_calling(request_config: Any) -> bool:
    """Whether the SDK may run tools itself between requests: a tool it executes, with AFC not disabled.

    Only declarations (google-genai types, or dicts) are safe; Python callables and MCP sessions are run by the SDK.
    """
    tools = _get_attr(request_config, "tools", None) or ()
    if all(_is_declaration(tool) for tool in tools):
        return False
    afc = _get_attr(request_config, "automatic_function_calling", None)
    return _get_attr(afc, "disable", None) is not True


def _is_declaration(tool: Any) -> bool:
    return isinstance(tool, Mapping) or type(tool).__module__.startswith("google.genai")


def _request_base_url(instance: Any, request_config: Any) -> Optional[str]:
    """The base URL this request goes to: the request's own http_options override the client's."""
    base_url = _get_attr(_get_attr(request_config, "http_options", None), "base_url", None)
    if not base_url:
        client_options = getattr(getattr(instance, "_api_client", None), "_http_options", None)
        base_url = _get_attr(client_options, "base_url", None)
    return str(base_url) if base_url else None


def listen() -> None:
    register(COMPONENT, GoogleGenAIIntegration)
    core.on(LlmRequestSendEvent.event_name, _on_request_send)


def unlisten() -> None:
    unregister(COMPONENT)
    core.reset_listeners(LlmRequestSendEvent.event_name, _on_request_send)
