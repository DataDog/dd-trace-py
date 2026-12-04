from collections.abc import Callable
from inspect import Parameter
from inspect import signature
from typing import Any

import openai
from opentelemetry.instrumentation.genai.openai import OpenAIInstrumentor
from opentelemetry.trace import TracerProvider
from opentelemetry.util.genai import handler
from wrapt import wrap_function_wrapper

from ddtrace.contrib.internal.v2._utils import check_patch
from ddtrace.internal import core
from ddtrace.internal.utils.wrappers import unwrap


_patched = False
_targets: list[tuple[Any, str]] = []
_logger_wrapped = False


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
        response = func(*args, **kwargs)
        core.dispatch(event + ".after", (kwargs, response), allow_raise=True)
        return response

    return wrapped


def _async(event: str) -> Callable[..., Any]:
    async def wrapped(func: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        _before(event, kwargs)
        response = await func(*args, **kwargs)
        core.dispatch(event + ".after", (kwargs, response), allow_raise=True)
        return response

    return wrapped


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
        instrumentor.instrument(tracer_provider=provider)
        resources = [
            (openai.resources.chat.completions, "Completions", "AsyncCompletions", "openai.chat.completions.create")
        ]
        responses = getattr(openai.resources, "responses", None)
        if responses is not None:
            resources.append((responses, "Responses", "AsyncResponses", "openai.responses.create"))
        for module, sync_name, async_name, event in resources:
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
        if _logger_wrapped:
            unwrap(handler, "get_logger")
            _logger_wrapped = False
        _patched = False
