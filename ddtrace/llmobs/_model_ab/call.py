"""Invoke a provider call under a model A/B assignment, falling back to the original model.

A model A/B override must never break the application. The commonest way it could is a variant
naming a model the account cannot reach, or one that rejects an inference parameter the call already
uses. Both surface as an error attributable to the model, so both are recovered the same way: tag
the span and re-issue the call once with the model the application originally asked for.

The retry lives here, not in ``apply``, because only the call site holds the callable to re-issue.
"""

from typing import Any
from typing import Awaitable
from typing import Callable

from ddtrace.llmobs._model_ab.apply import apply_assignment
from ddtrace.llmobs._model_ab.apply import tag_assignment_error
from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.llmobs._span import _LLMObsSpan


# 400s that name the model or a parameter the model rejects. Any other 400 is the request's own fault.
_MODEL_REJECTION_CODES = frozenset({"model_not_found", "unsupported_parameter", "unsupported_value"})


def is_model_attributable_error(exc: BaseException) -> bool:
    """True when ``exc`` is plausibly caused by the model we substituted.

    Must stay narrow. Retrying a rate limit, a server error or a connection failure would re-issue a
    call the application already paid for, so those propagate untouched.
    """
    status = getattr(exc, "status_code", None)
    if status in (403, 404):  # no access to the model, or it does not exist
        return True
    return status == 400 and getattr(exc, "code", None) in _MODEL_REJECTION_CODES


def call_with_assignment(
    span: _LLMObsSpan,
    kwargs: dict[str, Any],
    invoke: Callable[[], Any],
) -> Any:
    """Apply any assignment to ``kwargs``, then ``invoke()``.

    ``invoke`` takes no arguments and must read the same ``kwargs`` dict this function mutates, so
    that the retry picks up the restored model. On a model-attributable error the original model is
    restored, the span is tagged, and ``invoke()`` runs exactly once more; any other error, and any
    error from the retry itself, propagates to the caller unchanged.
    """
    assignment = apply_assignment(span, kwargs)
    if assignment is None or assignment.is_control:
        return invoke()
    try:
        return invoke()
    except Exception as exc:
        if not is_model_attributable_error(exc):
            raise
        _fall_back(span, kwargs, assignment, exc)
    return invoke()


async def acall_with_assignment(
    span: _LLMObsSpan,
    kwargs: dict[str, Any],
    invoke: Callable[[], Awaitable[Any]],
) -> Any:
    """Async form of :func:`call_with_assignment`.

    The assignment must be applied before ``invoke()`` is called, not merely before it is awaited:
    a coroutine built from ``kwargs`` captures the model at construction time, so mutating the dict
    afterwards changes the span's tags while leaving the request on the wire untouched.
    """
    assignment = apply_assignment(span, kwargs)
    if assignment is None or assignment.is_control:
        return await invoke()
    try:
        return await invoke()
    except Exception as exc:
        if not is_model_attributable_error(exc):
            raise
        _fall_back(span, kwargs, assignment, exc)
    return await invoke()


def _fall_back(span: _LLMObsSpan, kwargs: dict[str, Any], assignment: Assignment, exc: Exception) -> None:
    kwargs["model"] = assignment.original_model
    tag_assignment_error(span, getattr(exc, "code", None) or type(exc).__name__, assignment.original_model)
