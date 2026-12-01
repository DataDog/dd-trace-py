"""Invoke a provider call under a model A/B assignment, falling back to the original model.

A one-click override must never break the application. The commonest way it could is a variant
naming a model the account cannot reach, or one that rejects an inference parameter the call already
uses. Both surface as an error attributable to the model, so both are recovered the same way: tag
the span and re-issue the call once with the model the application originally asked for.

The retry lives here, not in ``apply``, because only the call site holds the callable to re-issue.
"""

from typing import Any
from typing import Awaitable
from typing import Callable
from typing import Optional

from ddtrace.trace import Span


def is_model_attributable_error(exc: BaseException) -> bool:
    """True when ``exc`` is plausibly caused by the model we substituted.

    Must stay narrow. Retrying a rate limit, a server error or a connection failure would re-issue a
    call the application already paid for, so those propagate untouched.
    """
    raise NotImplementedError


def call_with_assignment(
    span: Span,
    kwargs: dict[str, Any],
    base_url: Optional[str],
    invoke: Callable[[], Any],
) -> Any:
    """Apply any assignment to ``kwargs``, then ``invoke()``.

    ``invoke`` takes no arguments and must read the same ``kwargs`` dict this function mutates, so
    that the retry picks up the restored model. On a model-attributable error the original model is
    restored, the span is tagged, and ``invoke()`` runs exactly once more; any other error, and any
    error from the retry itself, propagates to the caller unchanged.
    """
    raise NotImplementedError


async def acall_with_assignment(
    span: Span,
    kwargs: dict[str, Any],
    base_url: Optional[str],
    invoke: Callable[[], Awaitable[Any]],
) -> Any:
    """Async form of :func:`call_with_assignment`.

    The assignment must be applied before ``invoke()`` is called, not merely before it is awaited:
    a coroutine built from ``kwargs`` captures the model at construction time, so mutating the dict
    afterwards changes the span's tags while leaving the request on the wire untouched.
    """
    raise NotImplementedError
