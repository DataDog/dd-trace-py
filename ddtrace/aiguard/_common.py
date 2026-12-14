"""Shared helpers for AI Guard provider listeners.

Kept deliberately small: only utilities used by more than one provider
module belong here. Provider-specific schema handling stays in the
respective ``_openai`` / ``_anthropic`` modules.
"""

from collections.abc import Mapping
from typing import Any
from typing import Optional

from ddtrace.aiguard._api_client import AIGuardAbortError
from ddtrace.aiguard._api_client import AIGuardClient
from ddtrace.aiguard._api_client import Evaluation
from ddtrace.aiguard._api_client import MCPServer
from ddtrace.aiguard._api_client import Message
from ddtrace.aiguard._api_client import Options
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._types import PolicyEvaluation
from ddtrace.aiguard._types import ResourceTarget
from ddtrace.internal.settings.aiguard import aiguard_config


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Read *key* from *obj* whether it's a mapping or an object.

    Uses ``Mapping`` (not just ``dict``) so typed content parts wrapped in
    ``MappingProxyType`` / ``UserDict`` / Pydantic mapping protocol resolve
    correctly -- a strict ``dict`` check would silently drop them.
    """
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _init_sdk_abort_error(
    error: Any,
    action: str,
    reason: str,
    tags: Any,
    sds: Any,
    tag_probs: Any,
) -> None:
    error.action = action
    error.reason = reason
    error.tags = tags
    error.sds = sds or []
    error.tag_probs = tag_probs

    message = f"AIGuardAbortError(action='{action}', reason='{reason}', tags='{tags}')"
    # The SDK initializer's super() chain would reach AIGuardAbortError without
    # a reason. Set the SDK fields directly. AI Guard blocked the request, so
    # there are no SDK request, response, or request ID values.
    error.message = message
    error.request = None
    error.body = {"action": action, "reason": reason, "source": "datadog_ai_guard"}
    error.code = "ai_guard_block"
    error.param = None
    error.type = "ai_guard_abort"
    error.response = None
    error.status_code = 422
    error.request_id = None
    Exception.__init__(error, message)


def wrap_abort_error(cause: AIGuardAbortError, compound_cls: type[AIGuardAbortError]) -> AIGuardAbortError:
    """Wrap *cause* into the provider-specific compound abort error class.

    Returns *cause* unchanged when *compound_cls* is bare ``AIGuardAbortError``
    (provider SDK not importable): wrapping a class into itself would only
    produce a redundant clone whose ``__cause__`` is the original.
    """
    if compound_cls is AIGuardAbortError:
        return cause
    wrapped = compound_cls(
        action=cause.action,
        reason=cause.reason,
        tags=cause.tags,
        sds=cause.sds,
        tag_probs=cause.tag_probs,
    )
    wrapped.__cause__ = cause
    return wrapped


def evaluate_auto(
    client: AIGuardClient,
    messages: list[Message],
    integration: str,
    mcp_servers: Optional[list[MCPServer]] = None,
    block: Optional[bool] = None,
) -> Evaluation:
    """Evaluate messages on behalf of an auto-instrumented AI package.

    Every provider listener shares one policy -- block per DD_AI_GUARD_BLOCK, report the call
    path as auto -- so binding it here keeps a listener from forgetting or mismatching a tag.
    A block value that is not None replaces DD_AI_GUARD_BLOCK for this evaluation.
    """
    return client.evaluate(
        messages,
        Options(block=aiguard_config._ai_guard_block if block is None else block),
        source=AI_GUARD.SOURCE_AUTO,
        integration=integration,
        mcp_servers=mcp_servers,
    )


def evaluate_policies_auto(client: AIGuardClient, target: ResourceTarget, integration: str) -> PolicyEvaluation:
    """Evaluate target against the AI Guard policies on behalf of an auto-instrumented AI package.

    As in evaluate_auto: blocks per DD_AI_GUARD_BLOCK and reports the call path as auto.
    """
    return client._evaluate_policies(
        target, Options(block=aiguard_config._ai_guard_block), source=AI_GUARD.SOURCE_AUTO, integration=integration
    )
