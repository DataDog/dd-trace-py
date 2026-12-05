from collections.abc import Callable
from contextvars import ContextVar
from importlib import import_module
from importlib.util import find_spec
from inspect import Parameter
from inspect import signature
from typing import Any

import openai
from opentelemetry.instrumentation.genai.openai import OpenAIInstrumentor
from opentelemetry.trace import TracerProvider
from opentelemetry.trace import get_current_span
from opentelemetry.util.genai import handler
from wrapt import wrap_function_wrapper

from ddtrace.contrib.internal.v2._utils import check_patch
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.utils.wrappers import unwrap


_patched = False
_targets: list[tuple[Any, str]] = []
_inner_targets: list[tuple[Any, str]] = []
_logger_wrapped = False
_parent_span_id: ContextVar[int] = ContextVar("v2.openai.parent_span_id", default=0)


def get_version() -> str:
    return str(openai.__version__)


def _supported_versions() -> dict[str, str]:
    return {"openai": ">=1.26"}


def _before(event: str, kwargs: dict[str, Any]) -> None:
    if kwargs.get("stream"):
        raise NotImplementedError("The experimental v2 OpenAI integration supports nonstreaming calls only")
    core.dispatch(event + ".before", (kwargs,), allow_raise=True)


def _logger(wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    name, *legacy = args
    for key, value in zip(("version", "logger_provider"), legacy):
        kwargs[key] = value
    return wrapped(name, **kwargs)


def _sync(event: str) -> Callable[..., Any]:
    def wrapped(func: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        _before(event, kwargs)
        token = _parent_span_id.set(get_current_span().get_span_context().span_id)
        try:
            return func(*args, **kwargs)
        finally:
            _parent_span_id.reset(token)

    return wrapped


def _async(event: str) -> Callable[..., Any]:
    async def wrapped(func: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        _before(event, kwargs)
        token = _parent_span_id.set(get_current_span().get_span_context().span_id)
        try:
            return await func(*args, **kwargs)
        finally:
            _parent_span_id.reset(token)

    return wrapped


def _request_started(instance: Any, kwargs: dict[str, Any], operation: str) -> Any:
    current = get_current_span()
    # Suppressed upstream invocations must not turn their parent into an LLM span.
    if current.get_span_context().span_id == _parent_span_id.get():
        return None
    span = getattr(current, "_ddspan", None)
    if span is not None:
        core.dispatch("v2.openai.request.started", (span, instance, kwargs, operation))
    return span


def _request(event: str, operation: str, asynchronous: bool) -> Callable[..., Any]:
    def sync(func: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        span = _request_started(instance, kwargs, operation)
        response = None
        try:
            response = func(*args, **kwargs)
            core.dispatch(event + ".after", (kwargs, response), allow_raise=True)
            return response
        finally:
            if span is not None:
                core.dispatch("v2.openai.request.finished", (span, args, kwargs, response, operation))

    async def async_(func: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        span = _request_started(instance, kwargs, operation)
        response = None
        try:
            response = await func(*args, **kwargs)
            core.dispatch(event + ".after", (kwargs, response), allow_raise=True)
            return response
        finally:
            if span is not None:
                core.dispatch("v2.openai.request.finished", (span, args, kwargs, response, operation))

    return async_ if asynchronous else sync


def patch(provider: TracerProvider) -> None:
    global _patched, _logger_wrapped
    if _patched:
        return
    instrumentor = OpenAIInstrumentor()
    check_patch(openai, instrumentor)
    _patched = True
    try:
        # GenAI util 1.3 still passes positional logger arguments removed by API 1.46.
        parameter = signature(handler.get_logger).parameters.get("version")
        if parameter is not None and parameter.kind == Parameter.KEYWORD_ONLY:
            wrap_function_wrapper(handler, "get_logger", _logger)
            _logger_wrapped = True
        integration_hooks.on_patch("openai")
        resources = [
            (
                openai.resources.chat.completions,
                "Completions",
                "AsyncCompletions",
                "openai.chat.completions.create",
                "chat",
            )
        ]
        if find_spec("openai.resources.responses") is not None:
            responses = import_module("openai.resources.responses.responses")
            resources.append((responses, "Responses", "AsyncResponses", "openai.responses.create", "response"))
        # Extraction and output enforcement run inside the upstream span's lifetime.
        for module, sync_name, async_name, event, operation in resources:
            for name, asynchronous in ((sync_name, False), (async_name, True)):
                owner = getattr(module, name)
                wrap_function_wrapper(owner, "create", _request(event, operation, asynchronous))
                _inner_targets.append((owner, "create"))
        instrumentor.instrument(tracer_provider=provider)
        for module, sync_name, async_name, event, operation in resources:
            for name, wrapper in ((sync_name, _sync(event)), (async_name, _async(event))):
                owner = getattr(module, name)
                wrap_function_wrapper(owner, "create", wrapper)
                _targets.append((owner, "create"))
    except BaseException:
        unpatch()
        raise


def unpatch() -> None:
    global _patched, _logger_wrapped
    if _patched:
        for owner, name in reversed(_targets):
            unwrap(owner, name)
        _targets.clear()
        instrumentor = OpenAIInstrumentor()
        if instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.uninstrument()
        for owner, name in reversed(_inner_targets):
            unwrap(owner, name)
        _inner_targets.clear()
        integration_hooks.on_unpatch("openai")
        if _logger_wrapped:
            unwrap(handler, "get_logger")
            _logger_wrapped = False
        _patched = False
