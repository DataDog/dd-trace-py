"""Invoke a provider call under a model A/B assignment, falling back to the original model.

A model A/B override must never break the application. The most common way it could is a variant
naming a model the account cannot reach, or one that rejects an inference parameter the call already
uses. So when the assigned model's call fails, the span is tagged and the call is re-issued once with
the model the application originally asked for, unless the error clearly has nothing to do with the
model. Each provider's rules (``providers``) say which errors those are; a new or unknown one falls back.

The retry lives here, not in ``apply``, because only the call site holds the callable to re-issue.
"""

from collections.abc import Iterator
from typing import Any
from typing import Awaitable
from typing import Callable

from ddtrace.llmobs._model_ab.apply import apply_assignment
from ddtrace.llmobs._model_ab.apply import record_assignment_error
from ddtrace.llmobs._model_ab.providers import get_provider
from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.llmobs._span import _LLMObsSpan


def is_model_attributable_error(exc: BaseException, provider: str) -> bool:
    """False only when ``exc`` is clearly not caused by the model we substituted; True otherwise."""
    rules = get_provider(provider)
    return rules is not None and rules.is_model_attributable_error(exc)


def call_with_assignment(
    span: _LLMObsSpan,
    kwargs: dict[str, Any],
    invoke: Callable[[], Any],
    *,
    provider: str,
) -> Any:
    """Apply any assignment to ``kwargs``, then ``invoke()``.

    ``invoke`` takes no arguments and must read the same ``kwargs`` dict this function mutates, so
    that the retry picks up the restored model. On an error that may come from the assigned model the
    original model is restored, the span is tagged, and ``invoke()`` runs exactly once more; any other
    error, and any error from the retry itself, propagates to the caller unchanged.
    """
    assignment = apply_assignment(span, kwargs, provider)
    if assignment is None or assignment.is_control:
        return invoke()
    _make_replayable(kwargs)
    try:
        return invoke()
    except Exception as exc:
        if not is_model_attributable_error(exc, provider):
            raise
        _fall_back(span, kwargs, assignment, exc, provider)
    return invoke()


async def acall_with_assignment(
    span: _LLMObsSpan,
    kwargs: dict[str, Any],
    invoke: Callable[[], Awaitable[Any]],
    *,
    provider: str,
) -> Any:
    """Async form of :func:`call_with_assignment`.

    The assignment must be applied before ``invoke()`` is called, not merely before it is awaited:
    a coroutine built from ``kwargs`` captures the model at construction time, so mutating the dict
    afterwards changes the span's tags while leaving the request on the wire untouched.
    """
    assignment = apply_assignment(span, kwargs, provider)
    if assignment is None or assignment.is_control:
        return await invoke()
    _make_replayable(kwargs)
    try:
        return await invoke()
    except Exception as exc:
        if not is_model_attributable_error(exc, provider):
            raise
        _fall_back(span, kwargs, assignment, exc, provider)
    return await invoke()


def _make_replayable(kwargs: dict[str, Any]) -> None:
    """Turn one-shot iterators into lists, so a fallback resends them.

    Covers top-level arguments (e.g. a generator of tools) and the fields of messages or input items
    (e.g. an assistant message's ``tool_calls``), which the SDK consumes while building the request.
    """
    for key, value in kwargs.items():
        if isinstance(value, Iterator):
            kwargs[key] = value = list(value)
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, dict):
                    for field, field_value in item.items():
                        if isinstance(field_value, Iterator):
                            item[field] = list(field_value)


def _fall_back(
    span: _LLMObsSpan, kwargs: dict[str, Any], assignment: Assignment, exc: Exception, provider: str
) -> None:
    kwargs["model"] = assignment.original_model
    rules = get_provider(provider)
    record_assignment_error(span, rules.error_reason(exc) if rules is not None else type(exc).__name__)
