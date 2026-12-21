"""AI Guard integration for the OpenAI Responses API.

Provides listener functions for ``openai.responses.create.before`` and
``openai.responses.create.after`` events dispatched from the OpenAI contrib
patching layer.

The Responses API uses a different request/response shape than Chat
Completions:

- Request: ``instructions`` (str, system-prompt-like) and ``input`` (str |
  list of typed items) replace the ``messages=[...]`` list. A reusable
  ``prompt={"id": ..., "version": ..., "variables": {...}}`` kwarg is also
  supported — the server resolves the template into messages, so the
  ``variables`` values are user-controlled input that must reach AI Guard.
- Response: ``resp.output`` is a list of items (``message``, ``function_call``,
  ``mcp_call``, ``reasoning``, ``mcp_list_tools``, …) instead of
  ``resp.choices[].message``.

The converters target the same AI Guard ``Message`` schema used for Chat
Completions, so a tenant's AI Guard rules apply uniformly across both APIs.
"""

from collections.abc import Mapping
from typing import Any
from typing import Optional
from typing import cast

from ddtrace.aiguard._api_client import AIGuardAbortError
from ddtrace.aiguard._api_client import AIGuardClient
from ddtrace.aiguard._api_client import Function
from ddtrace.aiguard._api_client import MCPServer
from ddtrace.aiguard._api_client import Message
from ddtrace.aiguard._api_client import ToolCall
from ddtrace.aiguard._common import _get
from ddtrace.aiguard._common import evaluate_auto
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._context import current_claim
from ddtrace.aiguard._types import Action
from ddtrace.aiguard._types import Evaluation
from ddtrace.aiguard.integrations._mcp import ApprovalDecision
from ddtrace.aiguard.integrations._mcp import approval_decisions
from ddtrace.aiguard.integrations._mcp import mcp_reference
from ddtrace.aiguard.integrations._mcp import mcp_server
from ddtrace.aiguard.integrations._mcp import referenced_mcp_servers
from ddtrace.aiguard.integrations._openai import _wrap_abort_error
from ddtrace.aiguard.integrations._openai_agents import add_agent_mcp_servers
from ddtrace.aiguard.integrations._openai_agents import mark_agent_mcp_calls
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.settings.aiguard import aiguard_config


logger = ddlogger.get_logger(__name__)


# Responses-API content blocks that carry user-visible text. Restricting to
# this allowlist avoids picking up stray ``text`` fields on unrelated block
# shapes (e.g. an annotation block with a "text" attribute that isn't user
# content). The bare ``"text"`` alias is intentionally excluded — the
# Responses API uses ``input_text`` (request) / ``output_text`` (response)
# exclusively, so accepting bare ``"text"`` would broaden the surface
# without matching any documented producer.
_RESPONSE_TEXT_BLOCK_TYPES = ("input_text", "output_text")
# Refusal-style blocks carry their content under a ``refusal`` key.
_RESPONSE_REFUSAL_BLOCK_TYPES = ("refusal", "output_refusal")
# Item types that must never reach the AI Guard evaluator.
# - ``reasoning``: internal chain-of-thought emitted by reasoning-capable
#   models; evaluating it would gate on the model's private deliberation
#   rather than the user-visible conversation, and could leak CoT into AI
#   Guard logs / cassettes.
# - ``mcp_list_tools``: metadata describing the MCP server's tool inventory
#   advertised back to the client at the start of a session — not a turn.
# Forward-incompatible types we don't recognise are skipped implicitly by the
# explicit if/elif in the converters; this constant covers the cases where
# we know the type but choose to drop it.
_RESPONSE_SKIPPED_ITEM_TYPES = ("reasoning", "mcp_list_tools")

_IMAGE_MARKER = "[image]"
_FILE_MARKER = "[file]"
_PROMPT_VARIABLE_REDACTION = "[redacted]"
_PROMPT_VARIABLE_REDACTED_FIELDS = frozenset(("file_data", "file_id", "file_url", "image_url"))


def _extract_text_content(content: Any) -> Optional[str]:
    """Flatten a Responses API ``content`` value (str or list of parts) to text.

    The Responses API wraps content in typed parts (``input_text``,
    ``output_text``, ``refusal``, ``input_image``, ``input_file``). AI Guard
    only models text; image/file parts surface as the literal markers
    ``[image]`` / ``[file]`` so a user message containing only an attachment
    still produces non-empty content — without a marker, an image-only user
    message would be discarded by the last-role gate in the before-hook.

    Image/file URLs and ``file_id`` values are intentionally NOT echoed into
    the AI Guard payload: they can be long, may contain signed-URL secrets,
    and add no evaluable signal.
    """
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if not isinstance(content, (list, tuple)):
        return None
    parts = []
    for part in content:
        if part is None:
            continue
        if isinstance(part, str):
            parts.append(part)
            continue
        part_type = _get(part, "type")
        if part_type in _RESPONSE_TEXT_BLOCK_TYPES:
            text = _get(part, "text")
            if text:
                parts.append(str(text))
        elif part_type in _RESPONSE_REFUSAL_BLOCK_TYPES:
            refusal = _get(part, "refusal")
            if refusal:
                parts.append(str(refusal))
        elif part_type == "input_image":
            parts.append(_IMAGE_MARKER)
        elif part_type == "input_file":
            parts.append(_FILE_MARKER)
    return "".join(parts) if parts else None


def _flatten_tool_output(output: Any) -> Optional[str]:
    """Flatten a tool / MCP ``output`` value to a single string for AI Guard.

    OpenAI surfaces tool outputs as ``str``, a list of typed text blocks, or
    (less commonly) an arbitrary JSON object. Strings and typed lists are
    handled by ``_extract_text_content``; non-list non-string values fall
    back to ``str()`` so dict/numeric results still reach the evaluator
    instead of being silently dropped. Returns ``None`` when ``output`` is
    ``None`` or a list/tuple that flattened to nothing.
    """
    if output is None:
        return None
    text = _extract_text_content(output)
    if text is not None:
        return text
    if isinstance(output, (list, tuple)):
        return None
    return str(output)


def _is_prompt_variable_redacted_field(key: Any) -> bool:
    return str(key).lower() in _PROMPT_VARIABLE_REDACTED_FIELDS


def _render_prompt_variable_value(value: Any) -> Optional[str]:
    """Render a prompt-template variable value without leaking file/image locators."""
    if value is None:
        return None

    if isinstance(value, str):
        return value

    if isinstance(value, (list, tuple)):
        text = _extract_text_content(value)
        if text is not None:
            return text
        parts = []
        for item in value:
            text = _render_prompt_variable_value(item)
            if text:
                parts.append(text)
        return "\n".join(parts) if parts else None

    if isinstance(value, Mapping):
        text = _extract_text_content([value])
        if text is not None:
            return text

        # Prompt-template variables are user-controlled input.
        # Render unknown mappings recursively so object-valued text cannot
        # bypass AI Guard, but redact OpenAI file/image locator fields instead
        # of raw ``str(mapping)`` to avoid leaking signed URLs or opaque ids.
        parts = []
        for key, nested_value in value.items():
            if nested_value is None:
                continue
            key_text = str(key)
            if _is_prompt_variable_redacted_field(key_text):
                parts.append(f"{key_text}: {_PROMPT_VARIABLE_REDACTION}")
                continue
            text = _render_prompt_variable_value(nested_value)
            if text:
                parts.append(f"{key_text}: {text}")
        return "\n".join(parts) if parts else None

    return str(value)


def _function_tool_call_from_item(item: Any) -> ToolCall:
    """Build a ToolCall from a Responses-API ``function_call`` /
    ``custom_tool_call`` item (input or output).

    ``custom_tool_call`` carries its arguments under ``input`` (free-form
    string) instead of the JSON ``arguments`` field; we fall through both
    keys, with a final ``"{}"`` default for tools that elide arguments
    entirely. Truthiness (not ``is not None``) is intentional — an explicit
    empty string is not valid JSON for the evaluator and is safer treated as
    "no arguments".
    """
    call_id = _get(item, "call_id") or _get(item, "id", "")
    return ToolCall(
        id=str(call_id),
        function=Function(
            name=_get(item, "name", "") or "",
            arguments=_get(item, "arguments") or _get(item, "input") or "{}",
        ),
    )


def _hosted_mcp_servers(tools: Any) -> Optional[dict[str, MCPServer]]:
    """Map each hosted MCP server_label to its mcp_servers entry, numbered in order; None when the flag is off.

    Only the label and the URL are read.
    """
    if not aiguard_config._ai_guard_mcp_enabled:
        return None
    servers: dict[str, MCPServer] = {}
    if not isinstance(tools, (list, tuple)):
        return servers
    for tool in tools:
        label = _get(tool, "server_label")
        if _get(tool, "type") != "mcp" or not isinstance(label, str) or not label or label in servers:
            continue
        url = _get(tool, "server_url")
        server = mcp_server(
            AI_GUARD.MCP_MANAGED_BY_PROVIDER,
            AI_GUARD.MCP_TRANSPORT_UNKNOWN,
            name=label,
            url=url if isinstance(url, str) else None,
            server_id=f"mcp_{len(servers) + 1}",
        )
        if server is not None:
            servers[label] = server
    return servers


def _mcp_servers_payload(
    messages: list[Message], servers: Optional[dict[str, MCPServer]], tools: Any = None
) -> Optional[list[MCPServer]]:
    """The hosted servers the messages reference, then the servers of the openai-agents MCP tools in tools they call.

    The references to the openai-agents servers are written in the messages.
    """
    hosted = referenced_mcp_servers(messages, list(servers.values())) if servers else None
    return add_agent_mcp_servers(messages, hosted, len(servers or ()), tools)


def may_request_mcp_approval(tools: Any) -> bool:
    """Whether a request has a hosted MCP tool that can ask for approval (require_approval not never)."""
    if not aiguard_config._ai_guard_mcp_enabled or not isinstance(tools, (list, tuple)):
        return False
    return any(_get(tool, "type") == "mcp" and _get(tool, "require_approval") != "never" for tool in tools)


def _mcp_tool_call(item: Any, call_id: str, mcp_servers: Optional[dict[str, MCPServer]]) -> ToolCall:
    """Build the ToolCall of an MCP item, referencing its server when MCP metadata is enabled."""
    name = _get(item, "name", "") or ""
    tool_call = ToolCall(id=call_id, function=Function(name=name, arguments=_get(item, "arguments") or "{}"))
    label = _get(item, "server_label")
    if mcp_servers is None or not name or not isinstance(label, str) or not label:
        return tool_call
    server = mcp_servers.get(label)
    if server is None:
        # A continuation that does not resend tools identifies the server by its label alone.
        server = mcp_server(
            AI_GUARD.MCP_MANAGED_BY_PROVIDER,
            AI_GUARD.MCP_TRANSPORT_UNKNOWN,
            name=label,
            server_id=f"mcp_{len(mcp_servers) + 1}",
        )
        if server is None:
            return tool_call
        mcp_servers[label] = server
    # OpenAI exposes hosted MCP tools to the model under their original name.
    tool_call["mcp"] = mcp_reference(server, name, name)
    return tool_call


def _mcp_approval_request_message(item: Any, mcp_servers: dict[str, MCPServer]) -> Message:
    """Build the assistant turn of an mcp_approval_request: a tool call OpenAI has not run yet."""
    message = Message(role="assistant")
    message["tool_calls"] = [_mcp_tool_call(item, str(_get(item, "id") or ""), mcp_servers)]
    return message


def _mcp_call_messages(item: Any, mcp_servers: Optional[dict[str, MCPServer]] = None) -> list[Message]:
    """Build the AI Guard message pair for an ``mcp_call`` item.

    MCP calls are server-mediated tool invocations whose call + result land in
    the same response item. AI Guard models conversations as discrete turns,
    so we split each ``mcp_call`` into two messages: an assistant turn issuing
    the call, then a ``role="tool"`` turn carrying the server's output. The
    result message is only emitted when the MCP server actually returned a
    body — an in-flight or failed call (no ``output``) surfaces as just the
    assistant tool_call.
    """
    call_id = str(_get(item, "id") or _get(item, "call_id", "") or "")
    assistant = Message(role="assistant")
    assistant["tool_calls"] = [_mcp_tool_call(item, call_id, mcp_servers)]
    messages = [assistant]
    output_text = _flatten_tool_output(_get(item, "output"))
    if output_text:
        result = Message(role="tool")
        result["tool_call_id"] = call_id
        result["content"] = output_text
        messages.append(result)
    return messages


def _flatten_prompt_variables(prompt: Any) -> Optional[str]:
    """Render ``prompt.variables`` values as evaluable text for AI Guard.

    The Responses API ``prompt={"id": ..., "variables": {...}}`` kwarg lets
    the server resolve a stored template against caller-supplied variables.
    We don't see the resolved template, but the variable values are
    user-controlled (e.g. ``{"question": "..."}``) and must reach AI Guard
    before the model. Each variable is rendered as ``key: value`` lines so a
    policy rule can match on the variable name and on the payload.

    Value handling:
      - ``str`` → as-is.
      - ``list`` / ``tuple`` → flattened as typed content parts when possible,
        otherwise recursively rendered.
      - ``Mapping`` (including ``dict``) → flattened as a typed content part
        when recognised (``{"type": "input_text", ...}``), otherwise
        recursively rendered. Known OpenAI file/image locator fields
        (``image_url``, ``file_url``, ``file_id``, ``file_data``) are redacted
        instead of raw-stringified so signed URLs / opaque ids do not leak
        into the AI Guard evaluation request.
      - Other scalars (``int``, ``float``, ``bool``) → stringified; these
        are user input with no secret-leak surface and would otherwise
        silently bypass the evaluator.

    The outer ``variables`` container is accepted as any ``Mapping``, not
    just ``dict``, so Mapping-shaped SDK wrappers don't silently bypass AI
    Guard for prompt-template calls.
    """
    if prompt is None:
        return None
    variables = _get(prompt, "variables")
    if not variables or not isinstance(variables, Mapping):
        return None
    parts = []
    for key, value in variables.items():
        if value is None:
            continue
        key_text = str(key)
        text: Optional[str]
        if _is_prompt_variable_redacted_field(key_text):
            text = _PROMPT_VARIABLE_REDACTION
        else:
            text = _render_prompt_variable_value(value)
        if text:
            parts.append(f"{key_text}: {text}")
    return "\n".join(parts) if parts else None


def _convert_openai_response_input(
    instructions: Any,
    input_: Any,
    prompt: Any = None,
    mcp_servers: Optional[dict[str, MCPServer]] = None,
    approval_requests: bool = True,
) -> list[Message]:
    """Convert ``instructions`` + ``input`` (+ optional ``prompt``) to AI Guard ``Message`` list.

    ``instructions`` becomes a leading system message when set.
    ``prompt.variables`` (if any) become a leading user message so reusable
    prompt-template calls — where ``input`` may be ``None`` — are still gated
    by the before-hook. ``input`` may be ``None``, a plain string (single user
    message), or a list of items:
      - role messages → straight-through with text content flattened
        (typed parts ``input_text`` / ``output_text`` / ``refusal`` / ``input_image`` / ``input_file``).
      - function_call items → an assistant message with tool_calls; consecutive ones (parallel
        calls) share it.
      - ``custom_tool_call`` items → same shape as ``function_call`` but with
        arguments under ``input=`` instead of ``arguments=``.
      - ``function_call_output`` items → ``role="tool"`` with ``tool_call_id`` and content.
      - custom_tool_call_output items → same shape as function_call_output.
      - ``mcp_call`` items → assistant ``tool_calls`` turn AND a ``role="tool"`` follow-up
        carrying the server's output (see ``_mcp_call_messages``).
      - mcp_approval_request items → assistant tool_calls turn, only when mcp_servers is set
        (DD_AI_GUARD_MCP_ENABLED) and approval_requests is true. mcp_approval_response items carry
        no content.
      - Items in ``_RESPONSE_SKIPPED_ITEM_TYPES`` are dropped.
      - Unknown / forward-incompatible types are silently dropped (the
        converter fails open so SDK calls don't break on new payload shapes).

    Fail-open security tradeoff. Per-item exceptions are
    swallowed (``logger.debug`` only) and items with unrecognised shape are
    dropped. If the entire ``input`` list is unconvertible — or yields only
    a ``system`` message from ``instructions`` — the before-hook returns
    without calling :meth:`AIGuardClient.evaluate`, so a sufficiently novel
    or malformed payload can bypass AI Guard rather than block on the
    converter error. This matches Chat's pre-existing behaviour and the AI
    Guard contract that backend transport failures must not break SDK
    calls; the tradeoff is intentional but worth pinning when reasoning
    about coverage.
    """
    result: list[Message] = []

    if instructions:
        result.append(Message(role="system", content=str(instructions)))

    prompt_text = _flatten_prompt_variables(prompt)
    if prompt_text:
        result.append(Message(role="user", content=prompt_text))

    if input_ is None:
        return result

    if isinstance(input_, str):
        # Empty string is treated as no input: evaluating an empty user message
        # surfaces no actionable signal to AI Guard and would bill an extra
        # evaluation per no-op call.
        if input_:
            result.append(Message(role="user", content=input_))
        return result

    if not isinstance(input_, (list, tuple)):
        return result

    calls_message: Optional[Message] = None
    for item in input_:
        try:
            if item is None:
                continue
            item_type = _get(item, "type")
            if item_type in _RESPONSE_SKIPPED_ITEM_TYPES:
                continue
            role = _get(item, "role")

            if item_type in ("function_call", "custom_tool_call"):
                # Consecutive calls are the parallel calls of one turn: they share an assistant message.
                tool_call = _function_tool_call_from_item(item)
                if calls_message is None:
                    calls_message = Message(role="assistant", tool_calls=[tool_call])
                    result.append(calls_message)
                else:
                    calls_message["tool_calls"].append(tool_call)
                continue
            calls_message = None

            if item_type in ("function_call_output", "custom_tool_call_output"):
                call_id = _get(item, "call_id") or _get(item, "id", "")
                ai_msg = Message(role="tool")
                ai_msg["tool_call_id"] = str(call_id)
                content = _flatten_tool_output(_get(item, "output"))
                if content:
                    ai_msg["content"] = content
                result.append(ai_msg)
                continue

            if item_type == "mcp_call":
                result.extend(_mcp_call_messages(item, mcp_servers))
                continue

            if item_type == "mcp_approval_request":
                if mcp_servers is not None and approval_requests:
                    result.append(_mcp_approval_request_message(item, mcp_servers))
                continue

            if not role:
                continue

            ai_msg = Message(role=role)
            content = _extract_text_content(_get(item, "content"))
            if content is not None:
                ai_msg["content"] = content
            result.append(ai_msg)
        except Exception:
            logger.debug("Failed to convert OpenAI response input item", exc_info=True)
    return result


def _convert_openai_response_output(resp: Any, mcp_servers: Optional[dict[str, MCPServer]] = None) -> list[Message]:
    """Convert an OpenAI Response object's ``output`` list to AI Guard messages.

    Item types handled:
      - ``message`` → role+content
      - function_call / custom_tool_call → assistant tool_calls
      - ``mcp_call`` → assistant ``tool_calls`` + ``role="tool"`` follow-up
        (see ``_mcp_call_messages``)
    Items in ``_RESPONSE_SKIPPED_ITEM_TYPES`` (``reasoning``, ``mcp_list_tools``)
    are dropped — they are not part of the user-visible conversation.

    Function calls, and mcp_approval_request items with mcp_servers set, join the last assistant turn, as Anthropic
    client calls do: AI Guard applies tool policies to the last message only. They form a new turn after a tool result.
    """
    result: list[Message] = []
    # Tool calls the answer leaves pending, in order: function calls, and approval requests when mcp_servers is set.
    pending_tool_calls: list[ToolCall] = []
    output = _get(resp, "output") or []
    for item in output:
        try:
            item_type = _get(item, "type", "")
            if item_type in _RESPONSE_SKIPPED_ITEM_TYPES:
                continue
            if item_type == "message":
                role = _get(item, "role", "assistant")
                ai_msg = Message(role=role)
                content = _extract_text_content(_get(item, "content"))
                if content is not None:
                    ai_msg["content"] = content
                result.append(ai_msg)
            elif item_type in ("function_call", "custom_tool_call"):
                pending_tool_calls.append(_function_tool_call_from_item(item))
            elif item_type == "mcp_call":
                result.extend(_mcp_call_messages(item, mcp_servers))
            elif item_type == "mcp_approval_request" and mcp_servers is not None:
                pending_tool_calls.extend(_mcp_approval_request_message(item, mcp_servers)["tool_calls"])
        except Exception:
            logger.debug("Failed to convert OpenAI response output item", exc_info=True)
    if pending_tool_calls:
        last = result[-1] if result else None
        if last is not None and last.get("role") == "assistant":
            last["tool_calls"] = list(last.get("tool_calls") or []) + pending_tool_calls
        else:
            result.append(Message(role="assistant", tool_calls=pending_tool_calls))
    return result


def _approval_request_ids(output: Any) -> list[str]:
    """IDs of the mcp_approval_request items of a response output."""
    if not isinstance(output, (list, tuple)):
        return []
    ids = (_get(item, "id") for item in output if _get(item, "type") == "mcp_approval_request")
    return [approval_id for approval_id in ids if isinstance(approval_id, str) and approval_id]


def _approved_request_ids(input_: Any) -> list[str]:
    """Approval request IDs that an input approves (mcp_approval_response with approve: true)."""
    if not isinstance(input_, (list, tuple)):
        return []
    ids = (
        _get(item, "approval_request_id")
        for item in input_
        if _get(item, "type") == "mcp_approval_response" and _get(item, "approve") is True
    )
    return [approval_id for approval_id in ids if isinstance(approval_id, str) and approval_id]


def _evaluate_mcp_approvals(
    client: AIGuardClient,
    messages: list[Message],
    approval_ids: list[str],
    mcp_servers: Optional[dict[str, MCPServer]],
    tools: Any = None,
    integration: str = AI_GUARD.INTEGRATION_OPENAI,
) -> Evaluation:
    """Evaluate the conversation ending in pending approval requests and record the decision per ID.

    A block is recorded before it propagates, so the approval sent back is not evaluated again.
    """
    try:
        evaluation = evaluate_auto(client, messages, integration, _mcp_servers_payload(messages, mcp_servers, tools))
    except AIGuardAbortError as e:
        # The client raises only for a validated non-ALLOW action; the error itself types it as str.
        action = cast(Action, e.action)
        approval_decisions.record(approval_ids, ApprovalDecision(True, action, e.reason, e.tags))
        raise
    decision = ApprovalDecision(False, evaluation["action"], evaluation["reason"], evaluation["tags"])
    approval_decisions.record(approval_ids, decision)
    return evaluation


def _abort_error(error: AIGuardAbortError, integration: str) -> AIGuardAbortError:
    # Under a framework claim the bare error, a BaseException, so with_retry() or with_fallbacks() cannot catch it.
    return _wrap_abort_error(error) if integration == AI_GUARD.INTEGRATION_OPENAI else error


def _authorize_mcp_approvals(
    client: AIGuardClient,
    input_: Any,
    messages: list[Message],
    mcp_servers: dict[str, MCPServer],
    tools: Any = None,
    integration: str = AI_GUARD.INTEGRATION_OPENAI,
) -> None:
    """Check approve: true responses: reuse a recorded decision, else evaluate the replayed request.

    An approval with no recorded decision and no replayed request is let through fail-open.
    """
    for approval_id in _approved_request_ids(input_):
        decision = approval_decisions.get(approval_id)
        if decision is not None:
            if decision.blocked:
                raise _abort_error(AIGuardAbortError(decision.action, decision.reason, decision.tags), integration)
            continue
        index = next(
            (
                i
                for i, message in enumerate(messages)
                if any(tool_call["id"] == approval_id for tool_call in message.get("tool_calls") or [])
            ),
            None,
        )
        if index is None:
            logger.debug("AI Guard openai responses: MCP approval with no recorded decision let through")
            continue
        try:
            _evaluate_mcp_approvals(client, messages[: index + 1], [approval_id], mcp_servers, tools, integration)
        except AIGuardAbortError as e:
            raise _abort_error(e, integration)
        except Exception:
            logger.debug("Failed to evaluate OpenAI MCP approval", exc_info=True)


def _openai_response_create_before(client: AIGuardClient, kwargs: dict[str, Any]) -> None:
    """Listener for openai.responses.create.before; evaluates request inputs, streaming included.

    Streamed response evaluation is gated separately by _openai_stream_created.
    MCP approvals are checked whenever DD_AI_GUARD_MCP_ENABLED is on, because they authorize a tool call.
    Under a framework claim with an integration, only the approvals of provider-managed MCP servers are checked.
    """
    claim = current_claim()
    if claim is not None and claim.integration is None:
        logger.debug("AI Guard openai responses before-hook skipped: framework context active")
        return None

    try:
        mcp_servers = _hosted_mcp_servers(kwargs.get("tools"))
    except Exception:
        logger.debug("Failed to read OpenAI hosted MCP servers", exc_info=True)
        mcp_servers = None
    if claim is not None and not mcp_servers:
        logger.debug("AI Guard openai responses before-hook skipped: framework context active, no hosted MCP servers")
        return None
    integration = (claim.integration if claim is not None else None) or AI_GUARD.INTEGRATION_OPENAI
    if mcp_servers is not None:
        try:
            history = _convert_openai_response_input(
                kwargs.get("instructions"), kwargs.get("input"), prompt=kwargs.get("prompt"), mcp_servers=mcp_servers
            )
            _authorize_mcp_approvals(
                client, kwargs.get("input"), history, mcp_servers, kwargs.get("tools"), integration
            )
        except AIGuardAbortError:
            raise
        except Exception:
            logger.debug("Failed to authorize OpenAI MCP approvals", exc_info=True)
    if claim is not None:
        # The framework evaluates the prompt; only the approvals it cannot see are checked here.
        return None

    # Replayed approval requests are history for the approvals above, never the prompt's evaluation
    # target, so fresh prompt variables or user input stay last and are evaluated whatever the approval.
    messages = _convert_openai_response_input(
        kwargs.get("instructions"),
        kwargs.get("input"),
        prompt=kwargs.get("prompt"),
        mcp_servers=mcp_servers,
        approval_requests=False,
    )

    if not messages:
        logger.debug("AI Guard openai responses before-hook skipped: no convertible input messages")
        return None

    if messages[-1].get("role") not in ("user", "tool"):
        logger.debug(
            "AI Guard openai responses before-hook skipped: last message role is %r, expected 'user' or 'tool'",
            messages[-1].get("role"),
        )
        return None

    logger.debug("AI Guard openai responses before-hook evaluating %d message(s)", len(messages))
    try:
        evaluate_auto(
            client,
            messages,
            AI_GUARD.INTEGRATION_OPENAI,
            _mcp_servers_payload(messages, mcp_servers, kwargs.get("tools")),
        )
    except AIGuardAbortError as e:
        raise _wrap_abort_error(e)
    except Exception:
        logger.debug("Failed to evaluate OpenAI responses request", exc_info=True)
    return None


def _openai_response_create_after(
    client: AIGuardClient,
    kwargs: dict[str, Any],
    resp: Any,
    approvals_only: bool = False,
    *,
    buffered: bool = False,
) -> None:
    """Listener for openai.responses.create.after; evaluates input + output, skipped under a framework context.

    Fires for non-streaming responses, and at stream end when stream response evaluation is enabled.
    approvals_only (MCP-only buffered streams) evaluates only responses holding MCP approval requests.
    buffered: a stream whose buffer decided on its first read that no framework owns the call.
    Under a framework claim with an integration, a reply of provider-managed MCP servers is evaluated in its name.
    """
    claim = None if buffered else current_claim()
    if claim is not None and claim.integration is None:
        logger.debug("AI Guard openai responses after-hook skipped: framework context active")
        return None

    tools = kwargs.get("tools")
    try:
        if not isinstance(tools, (list, tuple)):
            # A saved prompt resolves its tools server-side; the response echoes them.
            tools = _get(resp, "tools")
        mcp_servers = _hosted_mcp_servers(tools)
        approval_ids = _approval_request_ids(_get(resp, "output")) if mcp_servers is not None else []
    except Exception:
        logger.debug("Failed to read OpenAI hosted MCP servers or approval requests", exc_info=True)
        mcp_servers, approval_ids = None, []
    if claim is not None and not mcp_servers:
        logger.debug("AI Guard openai responses after-hook skipped: framework context active, no hosted MCP servers")
        return None
    if approvals_only and not approval_ids:
        return None
    integration = (claim.integration if claim is not None else None) or AI_GUARD.INTEGRATION_OPENAI

    request_messages = _convert_openai_response_input(
        kwargs.get("instructions"),
        kwargs.get("input"),
        prompt=kwargs.get("prompt"),
        mcp_servers=mcp_servers,
    )
    response_messages = _convert_openai_response_output(resp, mcp_servers)

    if not response_messages:
        logger.debug("AI Guard openai responses after-hook skipped: no convertible response messages")
        return None

    all_messages = request_messages + response_messages

    evaluation: Optional[Evaluation] = None
    try:
        if approval_ids:
            evaluation = _evaluate_mcp_approvals(client, all_messages, approval_ids, mcp_servers, tools, integration)
        else:
            evaluation = evaluate_auto(
                client,
                all_messages,
                integration,
                _mcp_servers_payload(all_messages, mcp_servers, tools),
            )
    except AIGuardAbortError as e:
        raise _abort_error(e, integration)
    except Exception:
        logger.debug("Failed to evaluate OpenAI responses response", exc_info=True)
    # With server-side state the input holds only the newest turns, so the framework evaluates the full history.
    server_state = kwargs.get("previous_response_id") or kwargs.get("conversation")
    if claim is not None and evaluation is not None and not server_state:
        claim.evaluated_reply = response_messages
    mark_agent_mcp_calls(all_messages, evaluation)
    return None
