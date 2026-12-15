import asyncio
import contextlib
import contextvars
import copy
import functools
from functools import partial
import importlib
import inspect
import sys
from types import FunctionType
from types import ModuleType
from typing import TYPE_CHECKING
from typing import Any
from typing import AsyncGenerator
from typing import Callable
from typing import Iterable
from typing import Iterator
from typing import Optional
from typing import Sequence

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import AIGuardClient
from ddtrace.aiguard import Function
from ddtrace.aiguard import Message
from ddtrace.aiguard import ToolCall
from ddtrace.aiguard._common import evaluate_auto
from ddtrace.aiguard._common import evaluate_policies_auto
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._context import reset_aiguard_context_active
from ddtrace.aiguard._context import set_aiguard_context_active
from ddtrace.aiguard._types import MCPServer
from ddtrace.aiguard._types import MCPTransport
from ddtrace.aiguard.integrations._anthropic import _format_tool_result_block
from ddtrace.aiguard.integrations._anthropic import _reference_connector_server
from ddtrace.aiguard.integrations._anthropic import _tool_call_from_block
from ddtrace.aiguard.integrations._mcp import client_mcp_server
from ddtrace.aiguard.integrations._mcp import client_session_server
from ddtrace.aiguard.integrations._mcp import local_tool_call_id
from ddtrace.aiguard.integrations._mcp import mcp_connect_target
from ddtrace.aiguard.integrations._mcp import mcp_servers_for_tool_call
from ddtrace.aiguard.integrations._mcp import referenced_mcp_servers
from ddtrace.aiguard.integrations._openai_responses import _mcp_approval_request_message
from ddtrace.aiguard.integrations._openai_responses import _mcp_call_messages
from ddtrace.aiguard.messages import try_format_json
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.internal import wrapping
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.native import uuid4
from ddtrace.internal.settings.aiguard import aiguard_config
from ddtrace.internal.utils import get_argument_value


if TYPE_CHECKING:
    from langchain_core.messages import AIMessage
    from langchain_core.messages import BaseMessage


logger = ddlogger.get_logger(__name__)


action_agents_classes = (
    "Agent",
    "xml.base.XMLAgent",
    "agent.RunnableAgent",
    "agent.RunnableMultiActionAgent",
    "agent.LLMSingleActionAgent",
    "openai_functions_agent.base.OpenAIFunctionsAgent",
    "openai_functions_multi_agent.base.OpenAIMultiFunctionsAgent",
)

# The LangChain model calls in progress in this context, innermost last.
_SCOPES: contextvars.ContextVar[tuple["_CallScope", ...]] = contextvars.ContextVar(
    "ai_guard_langchain_scopes", default=()
)

# (coroutine, JSON arguments) of the MCP tool call ToolNode evaluated; the tool skips its own check only for
# those exact arguments, so a call rewritten by tool-call middleware is checked again.
_TOOLNODE_MCP_TOOL: contextvars.ContextVar[Optional[tuple[Callable[..., Any], str]]] = contextvars.ContextVar(
    "ai_guard_langchain_toolnode_mcp_tool", default=None
)

# Attribute of a converted MCP tool's coroutine holding its (server, original MCP tool name).
_MCP_ATTR = "_dd_ai_guard_mcp"

_MCP_ADAPTER_MODULE = "langchain_mcp_adapters.tools"
_MCP_ADAPTER_CLIENT_MODULE = "langchain_mcp_adapters.client"

# The beta langchain.mcp namespace (langchain 1.4.0 or later, on fastmcp), see install_langchain_fastmcp.
_LANGCHAIN_MCP_TOOLS_MODULE = "langchain.mcp.tools"
_LANGCHAIN_MCP_ADAPTER_MODULE = "langchain.mcp.adapter"

# langchain-mcp-adapters connection transports; others (websocket) report the unknown transport.
_MCP_TRANSPORTS: dict[str, MCPTransport] = {
    "stdio": AI_GUARD.MCP_TRANSPORT_STDIO,
    "sse": AI_GUARD.MCP_TRANSPORT_SSE,
    "streamable_http": AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP,
    "streamable-http": AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP,
    "http": AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP,
}


def _action_agent_modules() -> Iterator[ModuleType]:
    for module_name in ("langchain.agents", "langchain_classic.agents"):
        try:
            yield importlib.import_module(module_name)
        except Exception:
            logger.debug("Agent module %s is unavailable", module_name, exc_info=True)


def _langchain_patch(client: AIGuardClient) -> None:
    # Legacy agents decide tool calls through plan/aplan. LangChain v1 moved
    # these agents into langchain-classic; available classes vary by version.
    for agents_module in _action_agent_modules():
        for class_ in action_agents_classes:
            try:
                wrap(agents_module, class_ + ".plan", partial(_langchain_agent_plan, client))
                wrap(agents_module, class_ + ".aplan", partial(_langchain_agent_aplan, client))
            except Exception:
                logger.debug("Failed to instrument %s.%s", agents_module.__name__, class_, exc_info=True)

    # langchain >= 1.0: agents are built with ``create_agent`` and client-side
    # tools are executed by langgraph's ``ToolNode``. Instrument the per-call
    # execution methods so AI Guard can block a tool call before it runs,
    # mirroring the legacy ``plan`` interception. ``langgraph`` is only present
    # on langchain >= 1.0, so guard the wrap with try/except.
    try:
        wrap("langgraph.prebuilt.tool_node", "ToolNode._run_one", partial(_langchain_toolnode_run_one, client))
        wrap("langgraph.prebuilt.tool_node", "ToolNode._arun_one", partial(_langchain_toolnode_arun_one, client))
    except Exception:
        logger.debug("Failed to instrument langgraph ToolNode", exc_info=True)

    # With stream analysis on, a LangChain stream is read in full and its response evaluated before the caller
    # gets a chunk, and the run manager's callbacks are held until then, inside generate too (see _CallScope).
    chat_models = "langchain_core.language_models.chat_models"
    llms = "langchain_core.language_models.llms"
    run_managers = "langchain_core.callbacks.manager"
    for module_name, method, wrapper in (
        (chat_models, "BaseChatModel.stream", partial(_langchain_buffered_stream, client, True)),
        (chat_models, "BaseChatModel.astream", partial(_langchain_buffered_astream, client, True)),
        (llms, "BaseLLM.stream", partial(_langchain_buffered_stream, client, False)),
        (llms, "BaseLLM.astream", partial(_langchain_buffered_astream, client, False)),
        (run_managers, "CallbackManagerForLLMRun.on_llm_new_token", _langchain_run_new_token),
        (run_managers, "CallbackManagerForLLMRun.on_llm_end", _langchain_run_end),
        (run_managers, "AsyncCallbackManagerForLLMRun.on_llm_new_token", _langchain_arun_new_token),
        (run_managers, "AsyncCallbackManagerForLLMRun.on_llm_end", _langchain_arun_end),
    ):
        try:
            wrap(module_name, method, wrapper)
        except Exception:
            logger.debug("Failed to instrument %s.%s", module_name, method, exc_info=True)


def _langchain_unpatch() -> None:
    for agents_module in _action_agent_modules():
        for class_ in action_agents_classes:
            try:
                agent_class = agents_module
                for part in class_.split("."):
                    agent_class = getattr(agent_class, part)
                unwrap(agent_class, "plan")
                unwrap(agent_class, "aplan")
            except Exception:
                logger.debug("Failed to unpatch %s.%s", agents_module.__name__, class_, exc_info=True)

    try:
        from langgraph.prebuilt.tool_node import ToolNode

        unwrap(ToolNode, "_run_one")
        unwrap(ToolNode, "_arun_one")
    except Exception:
        logger.debug("Failed to unpatch langgraph ToolNode", exc_info=True)

    try:
        from langchain_core.callbacks.manager import AsyncCallbackManagerForLLMRun
        from langchain_core.callbacks.manager import CallbackManagerForLLMRun
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.language_models.llms import BaseLLM
    except ImportError:
        logger.debug("Failed to unpatch langchain_core")
        return

    for owner, method in (
        (BaseChatModel, "stream"),
        (BaseChatModel, "astream"),
        (BaseLLM, "stream"),
        (BaseLLM, "astream"),
        (CallbackManagerForLLMRun, "on_llm_new_token"),
        (CallbackManagerForLLMRun, "on_llm_end"),
        (AsyncCallbackManagerForLLMRun, "on_llm_new_token"),
        (AsyncCallbackManagerForLLMRun, "on_llm_end"),
    ):
        try:
            unwrap(owner, method)
        except Exception:
            logger.debug("Failed to unpatch %s.%s", owner.__name__, method, exc_info=True)


def _langchain_agent_plan(
    client: AIGuardClient, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    action = func(*args, **kwargs)
    return _handle_agent_action_result(client, action, args, kwargs)


async def _langchain_agent_aplan(
    client: AIGuardClient, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    action = await func(*args, **kwargs)
    return _handle_agent_action_result(client, action, args, kwargs)


def _langchain_toolnode_run_one(
    client: AIGuardClient, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    """``ToolNode._run_one`` wrapper for langchain >= 1.0 ``create_agent`` agents.

    Evaluates the tool call *before* the tool executes so a blocking decision
    raises ``AIGuardAbortError`` and prevents execution.
    """
    _evaluate_langchain_tool_call(client, instance, args, kwargs)
    return func(*args, **kwargs)


async def _langchain_toolnode_arun_one(
    client: AIGuardClient, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    """Async variant of :func:`_langchain_toolnode_run_one`."""
    mcp_coroutine = _toolnode_mcp_coroutine(instance, args, kwargs)
    evaluated = None
    if mcp_coroutine is None:
        _evaluate_langchain_tool_call(client, instance, args, kwargs)
    else:
        # Serialized once: the tool skips its check only for the exact arguments evaluated here.
        call = args[0] if args else kwargs.get("call")
        evaluated = (mcp_coroutine, try_format_json(call.get("args", {})))
        # Off the event loop: an MCP call is always evaluated here, a blocking HTTP call.
        await asyncio.to_thread(_evaluate_langchain_tool_call, client, instance, args, kwargs, evaluated[1])
    token = _TOOLNODE_MCP_TOOL.set(evaluated)
    try:
        return await func(*args, **kwargs)
    finally:
        _TOOLNODE_MCP_TOOL.reset(token)


def _toolnode_mcp_coroutine(instance: Any, args: Any, kwargs: Any) -> Optional[Callable[..., Any]]:
    """The guarded coroutine of the MCP tool this ToolNode call runs; None for other tools."""
    try:
        call = args[0] if args else kwargs.get("call")
        tool = (getattr(instance, "tools_by_name", None) or {}).get(call.get("name"))
        return getattr(tool, "coroutine", None) if _mcp_tool_metadata(tool) is not None else None
    except Exception:
        logger.debug("AI Guard langchain: failed to resolve the ToolNode tool", exc_info=True)
        return None


def _get_message_text(msg: "BaseMessage") -> str:
    if isinstance(msg.content, str):
        return msg.content

    blocks = [
        block
        for block in msg.content
        if isinstance(block, str) or (block.get("type") == "text" and isinstance(block.get("text"), str))
    ]
    return "".join(block if isinstance(block, str) else block["text"] for block in blocks)


def _convert_invalid_tool_calls(message: "AIMessage") -> list[ToolCall]:
    """Convert the tool calls langchain could not parse, keeping their raw arguments.

    They are never dispatched, but the raw text still reaches the application and
    some providers serialize it back into the next request, so it must be evaluated.
    """
    return [
        ToolCall(
            id=call.get("id") or "",
            function=Function(name=call.get("name") or "", arguments=call.get("args") or ""),
        )
        for call in getattr(message, "invalid_tool_calls", None) or ()
        if isinstance(call, dict)
    ]


def _provider_mcp_payload(messages: list[Message], mcp_servers: dict[str, MCPServer]) -> Optional[list[MCPServer]]:
    """The provider-managed servers that the tool calls of messages reference; None without any."""
    if not aiguard_config._ai_guard_mcp_enabled:
        return None
    return referenced_mcp_servers(messages, mcp_servers.values())


def _provider_mcp_messages(
    message: "AIMessage", mcp_servers: Optional[dict[str, MCPServer]], approval_requests: bool
) -> tuple[list[Message], list[ToolCall], str]:
    """The MCP calls that OpenAI or Anthropic ran for message in block order, its approval requests, and the text after.

    Text before a call goes on its assistant message, as the provider integrations convert it. With
    DD_AI_GUARD_MCP_ENABLED, calls reference their server in mcp_servers (when the caller collects them) and
    approval requests are returned when approval_requests is set.
    """
    reference_servers = aiguard_config._ai_guard_mcp_enabled and mcp_servers is not None
    servers: dict[str, MCPServer] = mcp_servers if mcp_servers is not None else {}
    # With output_version v0, langchain-openai keeps the Responses API items, which precede the answer, in
    # additional_kwargs.
    tool_outputs = message.additional_kwargs.get("tool_outputs")
    blocks = list(tool_outputs) if isinstance(tool_outputs, list) else []
    if isinstance(message.content, list):
        blocks.extend(message.content)
    calls: list[Message] = []
    approvals: list[ToolCall] = []
    text = message.content if isinstance(message.content, str) else ""
    for block in blocks:
        try:
            if isinstance(block, str):
                text += block
                continue
            block_type = block.get("type") if isinstance(block, dict) else None
            converted: list[Message] = []
            if block_type == "text" and isinstance(block.get("text"), str):
                text += block["text"]
            elif block_type == "mcp_call":
                converted = _mcp_call_messages(block, servers) if reference_servers else _mcp_call_messages(block)
            elif block_type == "mcp_tool_use":
                tool_call = _tool_call_from_block(block)
                partial_json = block.get("partial_json")
                if not block.get("input") and isinstance(partial_json, str) and partial_json:
                    # A streamed answer keeps the arguments in partial_json, where langchain-anthropic reads them too.
                    tool_call["function"]["arguments"] = partial_json
                if reference_servers:
                    _reference_connector_server(tool_call, block, servers)
                converted = [Message(role="assistant", tool_calls=[tool_call])]
            elif block_type == "mcp_tool_result":
                calls.extend(_format_tool_result_block(block))
            elif block_type == "mcp_approval_request" and approval_requests and reference_servers:
                approvals.extend(_mcp_approval_request_message(block, servers)["tool_calls"])
            if converted and text:
                converted[0]["content"] = text
                text = ""
            calls.extend(converted)
        except Exception:
            logger.debug("Failed to convert a provider MCP block", exc_info=True)
    return calls, approvals, text


def _convert_messages(
    messages: Sequence["BaseMessage"], mcp_servers: Optional[dict[str, MCPServer]] = None
) -> list[Message]:
    from langchain_core.messages import ChatMessage
    from langchain_core.messages import HumanMessage
    from langchain_core.messages import SystemMessage
    from langchain_core.messages.ai import AIMessage
    from langchain_core.messages.function import FunctionMessage
    from langchain_core.messages.tool import ToolMessage

    result: list[Message] = []
    for message in messages:
        try:
            if isinstance(message, HumanMessage):
                result.append(Message(role="user", content=_get_message_text(message)))
            elif isinstance(message, SystemMessage):
                result.append(Message(role="system", content=_get_message_text(message)))
            elif isinstance(message, ChatMessage):
                result.append(Message(role=message.role, content=_get_message_text(message)))
            elif isinstance(message, AIMessage):
                # As in the OpenAI integration, replayed approval requests are not evaluated: they are history, not
                # the evaluation target.
                mcp_calls, _, text = _provider_mcp_messages(message, mcp_servers, approval_requests=False)
                result.extend(mcp_calls)
                tool_calls = [
                    ToolCall(
                        id=call.get("id", ""),
                        function=Function(name=call.get("name", ""), arguments=try_format_json(call.get("args", {}))),
                    )
                    for call in message.tool_calls
                ]
                tool_calls.extend(_convert_invalid_tool_calls(message))
                if tool_calls:
                    result.append(Message(role="assistant", tool_calls=tool_calls))
                if "function_call" in message.additional_kwargs:
                    function_call = message.additional_kwargs["function_call"]
                    tool_call = ToolCall(
                        id="",
                        function=Function(name=function_call.get("name"), arguments=function_call.get("arguments")),
                    )
                    result.append(Message(role="assistant", tool_calls=[tool_call]))
                if text:
                    result.append(Message(role="assistant", content=text))
            elif isinstance(message, ToolMessage):
                result.append(
                    Message(role="tool", tool_call_id=message.tool_call_id, content=_get_message_text(message))
                )
            elif isinstance(message, FunctionMessage):
                result.append(Message(role="tool", tool_call_id="", content=_get_message_text(message)))
        except Exception:
            logger.debug("Failed to convert message", exc_info=True)

    return result


# Records which tool calls the response listener already evaluated, so the agent
# execution hooks below do not scan the same call again a moment later.
#
# The record is the evaluated payload, not a boolean: a graph step or a
# human-in-the-loop update can rewrite a tool's name or arguments after the
# response was evaluated, and a bare "already checked" flag would wave the
# rewritten call straight through. Only a call that still matches what was
# evaluated is skipped.
#
# It lives in the message's own response_metadata, which travels with the message
# into langgraph state and the legacy agent's message_log, survives the copies
# langchain makes, and -- unlike additional_kwargs -- is not serialized back into
# provider requests, so it cannot leak into the customer's LLM payload. A weakref
# registry keyed by object identity was the alternative, but langchain-core 0.1.x
# messages are pydantic v1 and cannot be weak-referenced, which would silently
# disable the dedup on the oldest supported version.
_EVALUATED_KEY = "_dd.ai_guard.evaluated_tool_calls"


def _canonical_arguments(value: Any) -> str:
    """Stable text for a call's arguments, given either as a mapping or a JSON string.

    The two sides of the comparison disagree on shape: a message carries legacy
    function_call arguments as a JSON string while the agent hook holds the parsed
    mapping, so both are normalised through the same sorted dump.
    """
    import json

    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return value
    else:
        parsed = value
    try:
        return str(json.dumps(parsed, sort_keys=True, default=str))
    except Exception:
        return str(parsed)


def _tool_call_fingerprint(name: Any, arguments: Any) -> str:
    """Identify a tool call by what it would actually do, not by its id.

    Ids are absent on the legacy function_call path and are preserved across an
    edit on the langgraph path, so neither side can key on them.
    """
    return "{}\x00{}".format(name or "", _canonical_arguments(arguments))


def _message_tool_call_fingerprints(message: Any) -> list[str]:
    """Fingerprint every tool call an assistant message asks for."""
    fingerprints = []
    for call in getattr(message, "tool_calls", None) or ():
        if isinstance(call, dict):
            fingerprints.append(_tool_call_fingerprint(call.get("name"), call.get("args", {})))
    function_call = (getattr(message, "additional_kwargs", None) or {}).get("function_call")
    if isinstance(function_call, dict):
        fingerprints.append(_tool_call_fingerprint(function_call.get("name"), function_call.get("arguments")))
    return fingerprints


def _mark_tool_calls_evaluated(message: Any) -> None:
    """Record the tool calls this message asked for as evaluated."""
    fingerprints = _message_tool_call_fingerprints(message)
    if not fingerprints:
        return
    metadata = getattr(message, "response_metadata", None)
    if isinstance(metadata, dict):
        metadata[_EVALUATED_KEY] = fingerprints


def _tool_call_already_evaluated(message: Any, name: Any, arguments: Any) -> bool:
    """Whether this exact call -- same tool, same arguments -- was already evaluated."""
    if message is None:
        return False
    metadata = getattr(message, "response_metadata", None)
    if not isinstance(metadata, dict):
        return False
    evaluated = metadata.get(_EVALUATED_KEY)
    if not isinstance(evaluated, list):
        return False
    return _tool_call_fingerprint(name, arguments) in evaluated


def _message_has_tool_calls(message: Any) -> bool:
    return bool(_message_tool_call_fingerprints(message))


def _convert_response_message(
    message: "BaseMessage", mcp_servers: Optional[dict[str, MCPServer]] = None
) -> list[Message]:
    """Convert a model's own reply, keeping its text and tool calls in one turn.

    AIGuardClient.evaluate reads the span's target and tool_name off the trailing
    message, so splitting a mixed reply into a tool_calls turn followed by a text
    turn would classify the tool call as a prompt and lose its name. The
    request-side converter keeps them separate for history, where the trailing
    message is not the one being classified.
    """
    from langchain_core.messages.ai import AIMessage

    if not isinstance(message, AIMessage):
        return _convert_messages([message], mcp_servers)

    mcp_calls, approvals, text = _provider_mcp_messages(message, mcp_servers, approval_requests=True)
    tool_calls: list[ToolCall] = [
        ToolCall(
            id=call.get("id", ""),
            function=Function(name=call.get("name", ""), arguments=try_format_json(call.get("args", {}))),
        )
        for call in message.tool_calls or ()
        if isinstance(call, dict)
    ]
    tool_calls.extend(_convert_invalid_tool_calls(message))
    function_call = message.additional_kwargs.get("function_call")
    if isinstance(function_call, dict):
        tool_calls.append(
            ToolCall(
                id="",
                function=Function(
                    name=function_call.get("name") or "",
                    arguments=function_call.get("arguments") or "{}",
                ),
            )
        )
    # Approval requests wait for the application, as client tool calls do: AI Guard applies tool policies to
    # the last message only.
    tool_calls.extend(approvals)

    if not text and not tool_calls:
        # A reply that ends with an MCP result keeps it last.
        return mcp_calls
    ai_msg = Message(role="assistant")
    if text:
        ai_msg["content"] = text
    if tool_calls:
        ai_msg["tool_calls"] = tool_calls
    return mcp_calls + [ai_msg]


def _convert_generations(
    generations: Sequence[Any], mcp_servers: Optional[dict[str, MCPServer]] = None
) -> list[Message]:
    """Convert one prompt's generations into AI Guard assistant messages.

    Handles both ChatGeneration (carries a message) and the plain Generation a
    non-chat LLM returns (carries only text).

    Tool calls are included. An application that calls bind_tools(...).invoke(...)
    and runs the returned calls itself has no agent hook in the path, so this is
    the only place that sees them; dropping them let a tool-call-only response
    reach user code unevaluated. Double-scanning for instrumented agents is
    avoided by _mark_tool_calls_evaluated rather than by omitting the calls.
    """
    result: list[Message] = []
    for generation in generations:
        try:
            message = getattr(generation, "message", None)
            if message is not None:
                result.extend(_convert_response_message(message, mcp_servers))
            else:
                text = getattr(generation, "text", "") or ""
                if isinstance(text, str) and text:
                    result.append(Message(role="assistant", content=text))
        except Exception:
            logger.debug("Failed to convert langchain generation", exc_info=True)
    return result


def _evaluate_langchain_response(
    client: AIGuardClient,
    request_messages: list[Message],
    response_messages: list[Message],
    mcp_servers: dict[str, MCPServer],
) -> bool:
    """Evaluate a completed model call, re-raising AIGuardAbortError on a block.

    The abort propagates out of the contrib's after dispatch and replaces the
    model's return value, so blocked output never reaches the caller.

    Returns whether the evaluation actually ran. A transport failure is swallowed
    to keep the model call working, but the caller must not then record the tool
    calls as evaluated -- that would make the agent execution hooks skip the only
    remaining check on a call nothing ever scanned.
    """
    try:
        messages = request_messages + response_messages
        evaluate_auto(client, messages, AI_GUARD.INTEGRATION_LANGCHAIN, _provider_mcp_payload(messages, mcp_servers))
        return True
    except AIGuardAbortError:
        raise
    except Exception:
        logger.debug("Failed to evaluate chat model response", exc_info=True)
        return False


def _mark_generations_evaluated(generations: Sequence[Any]) -> None:
    """Flag the tool-call-bearing messages in a just-evaluated response.

    Only called once the evaluation returned without blocking, so a blocked call
    never leaves a message marked as cleared.
    """
    for generation in generations:
        message = getattr(generation, "message", None)
        if message is not None and _message_has_tool_calls(message):
            _mark_tool_calls_evaluated(message)


def _langchain_chatmodel_generate_after(client: AIGuardClient, message_lists: Any, result: Any) -> None:
    """Listener for langchain.chatmodel.generate.after and its async twin.

    Provider integrations (OpenAI, Anthropic) skip their own response evaluation
    while the LangChain context counter is active, so without this listener the
    model response reached the caller unevaluated.

    generations[i] holds the candidates produced for message_lists[i]; zip pairs
    them and tolerates a provider returning fewer of either.
    """
    if _evaluated_at_run_end():
        return
    generations = getattr(result, "generations", None) or []
    for messages, prompt_generations in zip(message_lists, generations):
        mcp_servers: dict[str, MCPServer] = {}
        response_messages = _convert_generations(prompt_generations, mcp_servers)
        if response_messages and _evaluate_langchain_response(
            client, _convert_messages(messages, mcp_servers), response_messages, mcp_servers
        ):
            _mark_generations_evaluated(prompt_generations)


def _langchain_llm_generate_after(client: AIGuardClient, prompts: Any, result: Any) -> None:
    """Listener for langchain.llm.generate.after and its async twin -- see the chatmodel variant."""
    from langchain_core.messages import HumanMessage

    if _evaluated_at_run_end():
        return
    generations = getattr(result, "generations", None) or []
    for prompt, prompt_generations in zip(prompts, generations):
        response_messages = _convert_generations(prompt_generations)
        if response_messages:
            _evaluate_langchain_response(
                client, _convert_messages([HumanMessage(content=prompt)]), response_messages, {}
            )


def _handle_agent_action_result(client: AIGuardClient, result: Any, args: Any, kwargs: Any) -> Any:
    try:
        from langchain_core.agents import AgentAction
        from langchain_core.agents import AgentActionMessageLog
    except ImportError:
        from langchain.agents import AgentAction
        from langchain.agents import AgentActionMessageLog

    for action in result if isinstance(result, Sequence) else [result]:
        if isinstance(action, AgentAction) and action.tool:
            # An AgentActionMessageLog carries the AIMessage it was parsed from.
            # Skip only when the call about to run is still the one that was
            # evaluated: an action whose tool or input was rewritten after the
            # response was scanned has to be evaluated again.
            if any(
                _tool_call_already_evaluated(m, action.tool, action.tool_input)
                for m in getattr(action, "message_log", None) or ()
            ):
                logger.debug("AI Guard langchain: agent action already evaluated with the model response")
                continue
            try:
                chat_history = kwargs["chat_history"] if "chat_history" in kwargs else []
                messages = _convert_messages(chat_history)
                prompt = kwargs["input"] if "input" in kwargs else None
                if prompt:
                    # TODO we are assuming user prompt
                    messages.append(Message(role="user", content=prompt))
                intermediate_steps = get_argument_value(args, kwargs, 0, "intermediate_steps")
                if intermediate_steps:
                    for intermediate_step, output in intermediate_steps:
                        if isinstance(intermediate_step, AgentActionMessageLog):
                            tool_call_id = uuid4()
                            tool_call = ToolCall(
                                id=tool_call_id,
                                function=Function(
                                    name=intermediate_step.tool,
                                    arguments=try_format_json(intermediate_step.tool_input),
                                ),
                            )
                            messages.append(Message(role="assistant", tool_calls=[tool_call]))

                            tool_output = str(output) if output else ""
                            if tool_output:
                                messages.append(Message(role="tool", tool_call_id=tool_call_id, content=tool_output))
                messages.append(
                    Message(
                        role="assistant",
                        tool_calls=[
                            ToolCall(
                                id="",
                                function=Function(name=action.tool, arguments=try_format_json(action.tool_input)),
                            )
                        ],
                    )
                )
                evaluate_auto(client, messages, AI_GUARD.INTEGRATION_LANGCHAIN)
            except AIGuardAbortError:
                raise
            except Exception:
                logger.debug("Failed to evaluate tool call", exc_info=True)

    return result


def _get_tool_runtime_messages(tool_runtime: Any) -> tuple[list[Any], Optional[Any]]:
    """Split a langgraph ToolRuntime into (history, the message that issued the calls).

    The agent state's last message is the ``AIMessage`` carrying the tool
    call(s) about to execute; it is dropped from the history because the
    specific call under evaluation is re-appended by the caller as a
    single-tool-call assistant message (mirroring the legacy agent-action
    conversion). It is returned separately so the caller can tell whether the
    response listener already evaluated those calls.

    LangChain >= 1.0 only. ``ToolRuntime`` and the langgraph
    ``ToolNode`` execution path this serves do not exist on earlier
    langchain releases; the legacy (< 1.0) agent path uses
    :func:`_handle_agent_action_result` instead.
    """
    from langchain_core.messages import AIMessage

    state = getattr(tool_runtime, "state", None)
    if isinstance(state, dict):
        messages = state.get("messages") or []
    else:
        messages = getattr(state, "messages", None) or []

    if messages and isinstance(messages[-1], AIMessage) and getattr(messages[-1], "tool_calls", None):
        return list(messages[:-1]), messages[-1]
    return list(messages), None


def _evaluate_langchain_tool_call(
    client: AIGuardClient, instance: Any, args: Any, kwargs: Any, arguments: Optional[str] = None
) -> None:
    """Evaluate a single tool call decided by a langchain >= 1.0 agent.

    ``langgraph``'s ``ToolNode._run_one`` / ``_arun_one`` execute one tool call
    each (``call`` is the first positional argument, ``tool_runtime`` the
    third). Re-raises ``AIGuardAbortError`` on a block so the contrib's
    ``allow_raise`` dispatch propagates the abort out of the agent invocation.
    arguments, when given, is the call's arguments already serialized by the caller.
    """
    try:
        call = get_argument_value(args, kwargs, 0, "call")
        if not isinstance(call, dict):
            return
        tool_name = call.get("name")
        if not tool_name:
            return
        tool_runtime = get_argument_value(args, kwargs, 2, "tool_runtime")
        history, source_message = _get_tool_runtime_messages(tool_runtime)
        mcp = _mcp_tool_metadata((getattr(instance, "tools_by_name", None) or {}).get(tool_name))
        # The response evaluation cannot tell MCP tools apart, so an MCP call is evaluated here with its server.
        if mcp is None and _tool_call_already_evaluated(source_message, tool_name, call.get("args", {})):
            # Same tool, same arguments as the response listener already scanned.
            # An edited call does not match and is evaluated here as usual.
            logger.debug("AI Guard langchain: tool call already evaluated with the model response")
            return
        provider_servers: dict[str, MCPServer] = {}
        messages = _convert_messages(history, provider_servers)
        if source_message is not None:
            # The MCP calls that the provider ran in the reply that issued this call come before it.
            messages.extend(_provider_mcp_messages(source_message, provider_servers, approval_requests=False)[0])
        tool_call = ToolCall(
            id=call.get("id", ""),
            function=Function(
                name=tool_name, arguments=arguments if arguments is not None else try_format_json(call.get("args", {}))
            ),
        )
        messages.append(Message(role="assistant", tool_calls=[tool_call]))
        # Earlier client calls stay unreferenced: the current tools may not be the ones that made them.
        # Calls the provider ran keep their own server, listed first.
        mcp_servers = list(provider_servers.values())
        if mcp is not None:
            server, original_name = mcp
            if mcp_servers:
                server = server.copy()
                server["id"] = f"mcp_{len(mcp_servers) + 1}"
            mcp_servers += mcp_servers_for_tool_call(tool_call, server, original_name)
        evaluate_auto(client, messages, AI_GUARD.INTEGRATION_LANGCHAIN, mcp_servers or None)
    except AIGuardAbortError:
        raise
    except Exception:
        logger.debug("Failed to evaluate tool call", exc_info=True)


def _mcp_client_server(connection: Any, server_name: Any, session: Any) -> Optional[MCPServer]:
    """The mcp_servers entry of a langchain-mcp-adapters connection, or of the transport of a session without one.

    Never headers, auth, env or unsafe args.
    """
    if not isinstance(connection, dict):
        return _session_server(session, server_name)
    transport = _MCP_TRANSPORTS.get(str(connection.get("transport")), AI_GUARD.MCP_TRANSPORT_UNKNOWN)
    return client_mcp_server(
        transport,
        name=server_name,
        url=connection.get("url"),
        command=connection.get("command"),
        args=connection.get("args"),
    )


def _session_server(session: Any, server_name: Any) -> Optional[MCPServer]:
    """The entry of the MCP SDK transport that opened session, named server_name; by that name alone if unknown."""
    server = client_session_server(session)
    if server is None:
        return client_mcp_server(AI_GUARD.MCP_TRANSPORT_UNKNOWN, name=server_name)
    # Every session of the transport shares the recorded entry, so the name goes on a copy.
    server = server.copy()
    if isinstance(server_name, str) and server_name:
        server["name"] = server_name
    return server


def install_langchain_mcp(client: AIGuardClient) -> None:
    """Wrap the langchain-mcp-adapters converter once its module is imported; runs at AI Guard start.

    Also its connection points. Registered before the app imports anything, so each
    module is complete when its hook runs, even when the app imports langchain_mcp_adapters.tools before LangChain.
    """
    if not aiguard_config._ai_guard_mcp_enabled:
        return
    ModuleWatchdog.register_module_hook(_MCP_ADAPTER_MODULE, partial(_wrap_mcp_adapter, client))
    # One wrapper object each, so is_wrapped_with finds it if a hook runs again.
    load_tools = partial(_langchain_mcp_load_tools, client)
    session = partial(_langchain_mcp_session, client)
    server_info = partial(_langchain_mcp_get_server_info, client)
    ModuleWatchdog.register_module_hook(_MCP_ADAPTER_MODULE, partial(_wrap_mcp_adapter_tools, load_tools))
    ModuleWatchdog.register_module_hook(
        _MCP_ADAPTER_CLIENT_MODULE, partial(_wrap_mcp_adapter_client, session, server_info)
    )


def _wrap_mcp_adapter(client: AIGuardClient, module: ModuleType) -> None:
    try:
        wrap(module, "convert_mcp_tool_to_langchain_tool", partial(_langchain_mcp_convert_tool, client))
    except Exception:
        logger.debug("Failed to instrument langchain-mcp-adapters", exc_info=True)


def _wrap_mcp_adapter_tools(load_tools: Callable[..., Any], module: ModuleType) -> None:
    # In place: the adapter client imports load_mcp_tools by name.
    _wrap_in_place(module, "load_mcp_tools", load_tools)


def _wrap_mcp_adapter_client(session: Callable[..., Any], server_info: Callable[..., Any], module: ModuleType) -> None:
    client_class = getattr(module, "MultiServerMCPClient", None)
    _wrap_in_place(client_class, "session", session)
    # get_server_info exists from langchain-mcp-adapters 0.3.1.
    _wrap_in_place(client_class, "get_server_info", server_info)


def _wrap_in_place(owner: Any, name: str, wrapper: Callable[..., Any]) -> None:
    """Wrap the function owner.name in place, which also covers the references imported before the wrap."""
    try:
        function = getattr(owner, name, None)
        if isinstance(function, FunctionType) and not wrapping.is_wrapped_with(function, wrapper):
            wrapping.wrap(function, wrapper)
    except Exception:
        logger.debug("AI Guard langchain: failed to wrap %s", name, exc_info=True)


def _connection_checks_enabled() -> bool:
    # The wrappers stay after a LangChain unpatch and then let connections through.
    patched = getattr(sys.modules.get("langchain_core"), "_datadog_patch", False)
    return bool(patched and aiguard_config._ai_guard_mcp_enabled)


async def _check_mcp_connections(client: AIGuardClient, servers: Callable[[], Iterable[Optional[MCPServer]]]) -> None:
    """Evaluate each MCP server about to be connected against the AI Guard policies; AIGuardAbortError on a block.

    Fails open: a server with nothing to identify it, or a failed evaluation, lets its connection start.
    """
    try:
        if not _connection_checks_enabled():
            return
        targets = [mcp_connect_target(server) for server in servers() if server is not None]
    except Exception:
        logger.debug("AI Guard langchain: failed to read the MCP servers to connect", exc_info=True)
        return
    for target in targets:
        try:
            # Off the event loop: the evaluation is a blocking HTTP call.
            await asyncio.to_thread(evaluate_policies_auto, client, target, AI_GUARD.INTEGRATION_LANGCHAIN)
        except AIGuardAbortError:
            raise
        except Exception:
            logger.debug("AI Guard langchain: failed to check an MCP connection", exc_info=True)


def _connection_server(connection: Any, server_name: Any) -> Optional[MCPServer]:
    """The server a langchain-mcp-adapters connection reaches, named server_name; None without a connection."""
    if not isinstance(connection, dict):
        return None
    try:
        return _mcp_client_server(connection, server_name, None)
    except Exception:
        # Each server on its own: one that cannot be read leaves the others of the call checked.
        logger.debug("AI Guard langchain: failed to read an MCP connection", exc_info=True)
        return None


def _connection_servers(args: Any, kwargs: Any) -> list[Optional[MCPServer]]:
    """The server that load_mcp_tools or a converted tool connects to when it has no session."""
    if get_argument_value(args, kwargs, 0, "session", optional=True) is not None:
        return []
    return [_connection_server(kwargs.get("connection"), kwargs.get("server_name"))]


async def _langchain_mcp_load_tools(
    client: AIGuardClient, f: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """load_mcp_tools wrapper: without a session, it connects to list the tools once the server is checked."""
    await _check_mcp_connections(client, partial(_connection_servers, args, kwargs))
    return await f(*args, **kwargs)


def _langchain_mcp_session(
    client: AIGuardClient, f: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """MultiServerMCPClient.session wrapper: the session connects once its server is checked."""
    context_manager = f(*args, **kwargs)
    if not _connection_checks_enabled():
        return context_manager
    return _checked_connection(client, partial(_session_servers, args, kwargs), context_manager)


def _session_servers(args: Any, kwargs: Any) -> list[Optional[MCPServer]]:
    """The server that MultiServerMCPClient.session connects to, named by its configuration key."""
    server_name = get_argument_value(args, kwargs, 1, "server_name")
    return [_connection_server(args[0].connections.get(server_name), server_name)]


@contextlib.asynccontextmanager
async def _checked_connection(
    client: AIGuardClient, servers: Callable[[], Iterable[Optional[MCPServer]]], context_manager: Any
) -> AsyncGenerator[Any, None]:
    await _check_mcp_connections(client, servers)
    async with context_manager as session:
        yield session


async def _langchain_mcp_get_server_info(
    client: AIGuardClient, f: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """MultiServerMCPClient.get_server_info wrapper: each server it queries is checked before any connects.

    Not checked per server: get_server_info turns the error of a server, a block included, into a RuntimeError.
    """
    await _check_mcp_connections(client, partial(_queried_servers, args, kwargs))
    return await f(*args, **kwargs)


def _queried_servers(args: Any, kwargs: Any) -> list[Optional[MCPServer]]:
    connections = args[0].connections
    server_name = kwargs.get("server_name")
    names = list(connections) if server_name is None else [server_name]
    return [_connection_server(connections.get(name), name) for name in names]


def _mcp_tool_metadata(tool: Any) -> Optional[tuple[MCPServer, str]]:
    """The (server, original MCP tool name) of a converted MCP tool; None for other tools or with MCP disabled."""
    if not aiguard_config._ai_guard_mcp_enabled:
        return None
    return getattr(getattr(tool, "coroutine", None), _MCP_ATTR, None)


def _langchain_mcp_convert_tool(
    client: AIGuardClient, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    """convert_mcp_tool_to_langchain_tool wrapper: tag the converted tool with its MCP server.

    The server rides on the tool's own coroutine, which also checks calls made outside ToolNode.
    """
    tool = func(*args, **kwargs)
    try:
        # The wrapper stays after a LangChain unpatch and then passes conversions through.
        patched = getattr(sys.modules.get("langchain_core"), "_datadog_patch", False)
        if patched and aiguard_config._ai_guard_mcp_enabled:
            mcp_tool = get_argument_value(args, kwargs, 1, "tool")
            session = get_argument_value(args, kwargs, 0, "session")
            server = _mcp_client_server(kwargs.get("connection"), kwargs.get("server_name"), session)
            connections = None
            if session is None:
                # Without a session, each call of the tool opens a new connection.
                connections = partial(_connection_servers, args, kwargs)
            # The keywords hold the langgraph runtime that ToolNode injects, so they are not copied.
            _guard_mcp_tool(
                client,
                tool,
                server,
                getattr(mcp_tool, "name", None),
                "runtime",
                copy_arguments=False,
                connections=connections,
            )
    except Exception:
        logger.debug("AI Guard langchain: failed to read the MCP tool metadata", exc_info=True)
    return tool


def _guard_mcp_tool(
    client: AIGuardClient,
    tool: Any,
    server: Optional[MCPServer],
    original_name: Any,
    runtime_arg: Optional[str],
    copy_arguments: bool,
    connections: Optional[Callable[[], Iterable[Optional[MCPServer]]]] = None,
) -> None:
    """Check each call of a converted MCP tool before it runs; runtime_arg names the injected langgraph runtime.

    With copy_arguments, the tool runs with a copy of the evaluated arguments, which the caller cannot change.
    connections gives the servers that a call connects to, checked after the call itself.
    """
    name = getattr(tool, "name", None)
    coroutine = getattr(tool, "coroutine", None)
    if not (
        server is not None
        and isinstance(original_name, str)
        and original_name
        and isinstance(name, str)
        and name
        and coroutine
    ):
        return
    if getattr(coroutine, _MCP_ATTR, None) is not None:
        return
    mcp = (server, original_name)
    model_name: str = name
    wrapped: Callable[..., Any] = coroutine

    # wraps keeps the signature, so langchain and ToolNode still inject runtime as before.
    @functools.wraps(wrapped)
    async def guarded_call_tool(*call_args: Any, **call_kwargs: Any) -> Any:
        if copy_arguments:
            # Every transport serializes the MCP request when it sends it, after the evaluation.
            try:
                call_kwargs = copy.deepcopy(call_kwargs)
            except Exception:
                logger.debug("AI Guard langchain: failed to copy the MCP tool arguments", exc_info=True)
        arguments = try_format_json({key: value for key, value in call_kwargs.items() if key != runtime_arg})
        if _TOOLNODE_MCP_TOOL.get() != (guarded_call_tool, arguments):
            current_name = getattr(tool, "name", None)
            name = current_name if isinstance(current_name, str) and current_name else model_name
            runtime = call_kwargs.get(runtime_arg) if runtime_arg else None
            await _evaluate_direct_mcp_call(client, name, mcp, runtime, arguments)
        if connections is not None:
            await _check_mcp_connections(client, connections)
        return await wrapped(*call_args, **call_kwargs)

    setattr(guarded_call_tool, _MCP_ATTR, mcp)
    tool.coroutine = guarded_call_tool


async def _evaluate_direct_mcp_call(
    client: AIGuardClient, name: str, mcp: tuple[MCPServer, str], runtime: Any, arguments: str
) -> None:
    """Evaluate an MCP tool call made outside ToolNode before the MCP request; AIGuardAbortError on a block."""
    try:
        if not aiguard_config._ai_guard_mcp_enabled:
            return
        call_id = getattr(runtime, "tool_call_id", None) or local_tool_call_id()
        tool_call = ToolCall(id=str(call_id), function=Function(name=name, arguments=arguments))
        mcp_servers = mcp_servers_for_tool_call(tool_call, *mcp)
        messages = [Message(role="assistant", tool_calls=[tool_call])]
        # Off the event loop: the evaluation is a blocking HTTP call.
        await asyncio.to_thread(evaluate_auto, client, messages, AI_GUARD.INTEGRATION_LANGCHAIN, mcp_servers)
    except AIGuardAbortError:
        raise
    except Exception:
        logger.debug("AI Guard langchain: failed to evaluate the MCP tool call", exc_info=True)


def install_langchain_fastmcp(client: AIGuardClient) -> None:
    """Wrap the langchain.mcp converter when langchain.mcp.tools is imported, or now if it already is.

    With the connection checks on, MCPAdapter.__aenter__ too. Nothing is imported here: importing langchain.mcp
    loads fastmcp and prints a beta warning.
    """
    if not aiguard_config._ai_guard_mcp_enabled:
        return
    # One wrapper object each, so is_wrapped_with finds it if a hook runs again.
    wrapper = partial(_langchain_fastmcp_convert_tool, client)
    ModuleWatchdog.register_module_hook(_LANGCHAIN_MCP_TOOLS_MODULE, partial(_wrap_fastmcp_converter, wrapper))
    if not aiguard_config._ai_guard_mcp_connections_enabled:
        return
    enter = partial(_langchain_mcp_adapter_enter, client)
    ModuleWatchdog.register_module_hook(_LANGCHAIN_MCP_ADAPTER_MODULE, partial(_wrap_mcp_adapter_enter, enter))


def _wrap_mcp_adapter_enter(enter: Callable[..., Any], module: ModuleType) -> None:
    _wrap_in_place(getattr(module, "MCPAdapter", None), "__aenter__", enter)


async def _langchain_mcp_adapter_enter(
    client: AIGuardClient, f: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """MCPAdapter.__aenter__ wrapper: it connects its client, or every group member, once each server is checked."""
    await _check_mcp_connections(client, partial(_fastmcp_connection_servers, getattr(args[0], "client", None)))
    return await f(*args, **kwargs)


def _wrap_fastmcp_converter(wrapper: Callable[..., Any], module: ModuleType) -> None:
    """Wrap as_langchain_tool in place, which also covers the names langchain.mcp and its adapter import."""
    try:
        function = getattr(module, "as_langchain_tool", None)
        # wrapping.wrap replaces the code of the function object, so it needs a plain coroutine function.
        if not (inspect.iscoroutinefunction(function) and isinstance(function, FunctionType)):
            logger.debug("AI Guard langchain: no coroutine function %s.as_langchain_tool", _LANGCHAIN_MCP_TOOLS_MODULE)
            return
        if not wrapping.is_wrapped_with(function, wrapper):
            wrapping.wrap(function, wrapper)
    except Exception:
        logger.debug(
            "AI Guard langchain: failed to wrap %s.as_langchain_tool", _LANGCHAIN_MCP_TOOLS_MODULE, exc_info=True
        )


async def _langchain_fastmcp_convert_tool(
    client: AIGuardClient, f: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """as_langchain_tool wrapper: guard the converted tool with the MCP server of its fastmcp client."""
    tool = await f(*args, **kwargs)
    # The wrapper stays after a LangChain unpatch and then passes conversions through.
    patched = getattr(sys.modules.get("langchain_core"), "_datadog_patch", False)
    if not (patched and aiguard_config._ai_guard_mcp_enabled):
        return tool
    try:
        fastmcp_client = get_argument_value(args, kwargs, 1, "client")
        mcp = await _fastmcp_tool_mcp(fastmcp_client, get_argument_value(args, kwargs, 0, "tool"))
        connections = None
        if aiguard_config._ai_guard_mcp_connections_enabled:
            # Each call enters the client, which connects it unless it is connected already.
            connections = partial(_fastmcp_connection_servers, fastmcp_client)
        if mcp is not None:
            # langchain.mcp tools take only the tool arguments (no langgraph runtime), so all their keywords are copied.
            _guard_mcp_tool(client, tool, mcp[0], mcp[1], None, copy_arguments=True, connections=connections)
        elif connections is not None:
            _check_tool_connections(client, tool, connections)
    except Exception:
        logger.debug("AI Guard langchain: failed to read the server of a langchain.mcp tool", exc_info=True)
    return tool


async def _fastmcp_tool_mcp(fastmcp_client: Any, mcp_tool: Any) -> Optional[tuple[MCPServer, str]]:
    """The (server, original MCP tool name) of a langchain.mcp tool, from its client or ClientGroup member.

    Never the fastmcp Client name (a client label) or the handshake serverInfo (chosen by the server).
    """
    # fastmcp is optional: imported here, not at AI Guard startup; langchain.mcp has already loaded it.
    from fastmcp.client.group import ClientGroup

    tool_name = getattr(mcp_tool, "name", None)
    if not isinstance(tool_name, str):
        return None
    if isinstance(fastmcp_client, ClientGroup):
        # as_langchain_tool has just resolved this route, so the group returns it from its cache.
        route = await fastmcp_client.resolve_tool(tool_name)
        server = _fastmcp_transport_server(getattr(route.client, "transport", None), route.server_name)
        return (server, route.upstream_name) if server is not None else None
    server = _fastmcp_transport_server(getattr(fastmcp_client, "transport", None), None)
    return (server, tool_name) if server is not None else None


def _check_tool_connections(
    client: AIGuardClient, tool: Any, connections: Callable[[], Iterable[Optional[MCPServer]]]
) -> None:
    """Check the connections of each call of a tool without MCP metadata, such as one of a multi-server config."""
    wrapped = getattr(tool, "coroutine", None)
    if wrapped is None:
        return

    @functools.wraps(wrapped)
    async def connection_checked_call(*call_args: Any, **call_kwargs: Any) -> Any:
        await _check_mcp_connections(client, connections)
        return await wrapped(*call_args, **call_kwargs)

    tool.coroutine = connection_checked_call


def _fastmcp_connection_servers(fastmcp_client: Any) -> list[Optional[MCPServer]]:
    """The servers that entering a fastmcp client or ClientGroup connects to: the members not connected yet."""
    # fastmcp is optional: imported here, not at AI Guard startup; langchain.mcp has already loaded it.
    from fastmcp.client.group import ClientGroup

    if isinstance(fastmcp_client, ClientGroup):
        # A group connects every member on its first entry, each under its alias.
        members = list(fastmcp_client.clients.items())
    else:
        members = [(None, fastmcp_client)]
    servers: list[Optional[MCPServer]] = []
    for name, member in members:
        if not member.is_connected():
            servers.extend(_fastmcp_client_servers(getattr(member, "transport", None), name))
    return servers


def _fastmcp_client_servers(transport: Any, name: Optional[str]) -> list[Optional[MCPServer]]:
    """The servers that a fastmcp transport connects to: each server of a configuration, by its key."""
    from fastmcp.client.transports import MCPConfigTransport

    if isinstance(transport, MCPConfigTransport) and len(transport.config.mcpServers) > 1:
        return [_fastmcp_config_server(config, key) for key, config in transport.config.mcpServers.items()]
    return [_fastmcp_transport_server(transport, name)]


def _fastmcp_config_server(config: Any, key: str) -> Optional[MCPServer]:
    """The server of a fastmcp configuration entry, under key; never its headers, auth or env."""
    from fastmcp.mcp_config import RemoteMCPServer
    from fastmcp.mcp_config import StdioMCPServer
    from fastmcp.mcp_config import infer_transport_type_from_url

    if isinstance(config, StdioMCPServer):
        return client_mcp_server(AI_GUARD.MCP_TRANSPORT_STDIO, name=key, command=config.command, args=config.args)
    if isinstance(config, RemoteMCPServer):
        sse = (config.transport or infer_transport_type_from_url(config.url)) == "sse"
        transport = AI_GUARD.MCP_TRANSPORT_SSE if sse else AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP
        return client_mcp_server(transport, name=key, url=config.url)
    return client_mcp_server(AI_GUARD.MCP_TRANSPORT_UNKNOWN, name=key)


def _fastmcp_transport_server(transport: Any, name: Optional[str]) -> Optional[MCPServer]:
    """The mcp_servers entry of a fastmcp client transport: its URL, or its command and safe args.

    Never headers, auth, env or cwd. Only a group member or configuration key tells in-process and other servers apart.
    """
    # fastmcp is optional: imported here, not at AI Guard startup; langchain.mcp has already loaded it.
    from fastmcp.client.transports import FastMCPTransport
    from fastmcp.client.transports import MCPConfigTransport
    from fastmcp.client.transports import SSETransport
    from fastmcp.client.transports import StdioTransport
    from fastmcp.client.transports import StreamableHttpTransport

    if isinstance(transport, MCPConfigTransport) and len(transport.config.mcpServers) == 1:
        # Read from the entry: fastmcp connects a filtered one through an in-process proxy.
        ((key, config),) = transport.config.mcpServers.items()
        return _fastmcp_config_server(config, name or key)
    if isinstance(transport, StreamableHttpTransport):
        return client_mcp_server(AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP, name=name, url=transport.url)
    if isinstance(transport, SSETransport):
        return client_mcp_server(AI_GUARD.MCP_TRANSPORT_SSE, name=name, url=transport.url)
    if isinstance(transport, StdioTransport):
        return client_mcp_server(
            AI_GUARD.MCP_TRANSPORT_STDIO, name=name, command=transport.command, args=transport.args
        )
    if isinstance(transport, FastMCPTransport):
        return client_mcp_server(AI_GUARD.MCP_TRANSPORT_IN_PROCESS, name=name)
    return client_mcp_server(AI_GUARD.MCP_TRANSPORT_UNKNOWN, name=name)


def _langchain_chatmodel_generate_before(client: AIGuardClient, message_lists: Any) -> Optional[Any]:
    # Pushed first: if reading the prompts fails, .finally still pops this call's scope, not its caller's.
    scope = _push_generate_scope(client)
    scope.requests = message_lists = list(message_lists)
    for messages in message_lists:
        result = _evaluate_langchain_messages(client, messages)
        if result is not None:
            return result
    return None


def _langchain_llm_generate_before(client: AIGuardClient, prompts: Any) -> Optional[Any]:
    """``langchain.llm.[a]generate.before`` listener — see chatmodel variant."""
    from langchain_core.messages import HumanMessage

    scope = _push_generate_scope(client)
    scope.requests = requests = [[HumanMessage(content=prompt)] for prompt in prompts]
    for messages in requests:
        result = _evaluate_langchain_messages(client, messages)
        if result is not None:
            return result
    return None


def _langchain_generate_finally(*args: Any, **kwargs: Any) -> None:
    """Release the claim of the matching .before and drop the callbacks it still holds.

    Dispatched from the contrib's finally block, so it runs on success, on a block and on an error. Only a
    generate scope (the one that holds a claim) is popped, so an unpaired call releases nothing else.
    """
    scopes = _SCOPES.get()
    if scopes and scopes[-1].claim is not None:
        _SCOPES.set(scopes[:-1])
        reset_aiguard_context_active(scopes[-1].claim)


def _langchain_chatmodel_stream_before(client: AIGuardClient, instance: Any, args: Any, kwargs: Any) -> Optional[Any]:
    input_arg = get_argument_value(args, kwargs, 0, "input")
    messages = instance._convert_input(input_arg).to_messages()
    return _evaluate_langchain_messages(client, messages)


def _langchain_llm_stream_before(client: AIGuardClient, instance: Any, args: Any, kwargs: Any) -> Optional[Any]:
    from langchain_core.messages import HumanMessage

    input_arg = get_argument_value(args, kwargs, 0, "input")
    prompt = instance._convert_input(input_arg).to_string()
    return _evaluate_langchain_messages(client, [HumanMessage(content=prompt)])


def _langchain_stream_started(state: dict[str, Any], *args: Any, **kwargs: Any) -> None:
    """Claim the AI Guard context when iteration of a LangChain stream starts; .stream.finally releases it.

    The handle is kept on the stream's own state, so a stream closed from another asyncio task releases it.
    """
    state["aiguard_claim"] = set_aiguard_context_active()


def _langchain_stream_finally(state: dict[str, Any], *args: Any, **kwargs: Any) -> None:
    reset_aiguard_context_active(state.pop("aiguard_claim", None))


def _evaluate_langchain_messages(client: AIGuardClient, messages: list[Any]) -> Optional[Any]:
    """Evaluate a model call and re-raise ``AIGuardAbortError`` on a block.

    Re-raises so the contrib's ``core.dispatch(..., allow_raise=True)``
    propagates the abort. The ``AIGuardClient`` already gates on
    ``ai_guard_config._ai_guard_block``, so a raised error always represents
    a blocking decision. Allow / skip paths return ``None``.

    A model call is evaluated only when its trailing message represents a new
    logical event worth gating at the "before model" step:

    * ``HumanMessage`` — a new user prompt.
    * ``ToolMessage`` — a tool result fed back to the model during an agent
      loop (e.g. ``create_agent`` turns after a tool runs). AI Guard evaluates
      tool results at the "next before model"; without this an agent's tool
      outputs would never reach AI Guard. ``AIGuardClient`` tags the resulting
      span ``target=tool`` by resolving the tool name from the matching tool
      call.

    Other trailing messages (e.g. the model's own prior assistant output) are
    not new events and are skipped to avoid duplicate evaluations. The legacy
    (langchain < 1.0) agent path uses ``FunctionMessage`` for tool results and
    evaluates tool calls via ``Agent.plan``, so it is intentionally unaffected.
    """
    from langchain_core.messages import HumanMessage
    from langchain_core.messages import ToolMessage

    if len(messages) > 0 and isinstance(messages[-1], (HumanMessage, ToolMessage)):
        try:
            mcp_servers: dict[str, MCPServer] = {}
            request = _convert_messages(messages, mcp_servers)
            evaluate_auto(client, request, AI_GUARD.INTEGRATION_LANGCHAIN, _provider_mcp_payload(request, mcp_servers))
        except AIGuardAbortError:
            raise
        except Exception:
            logger.debug("Failed to evaluate chat model prompt", exc_info=True)
    return None


class _CallScope:
    """One LangChain model call: the run-manager callbacks it holds until its response is evaluated.

    With stream analysis on, a model that streams reports each token to the run manager before the response
    is evaluated, which would reach callbacks (astream_events, LangGraph's messages mode) too early. The
    response of a single-prompt call is evaluated in on_llm_end, and the held callbacks are sent only after.
    A generate scope also holds the call's claim.
    """

    __slots__ = ("client", "requests", "claim", "holds", "held", "evaluated", "ends", "fingerprints")

    def __init__(self, client: AIGuardClient, requests: list[list[Any]], claim: Any = None) -> None:
        self.client = client
        self.requests = requests
        self.claim = claim
        self.holds = aiguard_config._ai_guard_analyze_stream_responses_enabled
        # Held callbacks per run, by run_id: the sync manager LangChain derives with get_sync() shares it.
        self.held: dict[Any, list[Callable[[], Any]]] = {}
        self.evaluated = False
        # A buffered stream keeps the run's on_llm_end until its chunks are returned: astream_events() drops
        # the stream events of a run that already ended. None for a generate call, which ends at once.
        self.ends: Optional[list[Callable[[], Any]]] = None
        # Tool calls evaluated at on_llm_end; a buffered stream records them on the chunks it returns.
        self.fingerprints: list[str] = []

    def evaluate_run_end(self, response: Any) -> None:
        """Evaluate a single-prompt call's response; AIGuardAbortError on a block.

        With several prompts runs cannot be paired with prompts here (cached prompts get no run), so
        .generate.after evaluates them.
        """
        if self.evaluated or len(self.requests) != 1:
            return
        self.evaluated = True
        generations = (getattr(response, "generations", None) or [[]])[0]
        mcp_servers: dict[str, MCPServer] = {}
        response_messages = _convert_generations(generations, mcp_servers)
        if response_messages and _evaluate_langchain_response(
            self.client, _convert_messages(self.requests[0], mcp_servers), response_messages, mcp_servers
        ):
            _mark_generations_evaluated(generations)
            for generation in generations:
                message = getattr(generation, "message", None)
                if message is not None:
                    self.fingerprints.extend(_message_tool_call_fingerprints(message))


def _push_generate_scope(client: AIGuardClient) -> _CallScope:
    scope = _CallScope(client, [], set_aiguard_context_active())
    _SCOPES.set(_SCOPES.get() + (scope,))
    return scope


def _holding_scope() -> Optional[_CallScope]:
    scopes = _SCOPES.get()
    return scopes[-1] if scopes and scopes[-1].holds else None


def _evaluated_at_run_end() -> bool:
    scopes = _SCOPES.get()
    return bool(scopes) and scopes[-1].evaluated


def _stream_request(is_chat: bool, instance: Any, args: Any, kwargs: Any) -> list[list[Any]]:
    """The request of a stream() call, as .stream.before reads it; empty when it cannot be read."""
    from langchain_core.messages import HumanMessage

    try:
        prompt_value = instance._convert_input(get_argument_value(args, kwargs, 0, "input"))
        return [prompt_value.to_messages() if is_chat else [HumanMessage(content=prompt_value.to_string())]]
    except Exception:
        logger.debug("AI Guard langchain: failed to read the streamed request", exc_info=True)
        return []


def _langchain_buffered_stream(
    client: AIGuardClient, is_chat: bool, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    """stream() wrapper: with stream analysis on, read every chunk and evaluate the response before any is returned."""
    stream = func(*args, **kwargs)
    if not aiguard_config._ai_guard_analyze_stream_responses_enabled:
        return stream
    return _read_then_replay(_stream_scope(client, is_chat, instance, args, kwargs), stream)


def _stream_scope(client: AIGuardClient, is_chat: bool, instance: Any, args: Any, kwargs: Any) -> _CallScope:
    scope = _CallScope(client, _stream_request(is_chat, instance, args, kwargs))
    scope.ends = []
    return scope


def _read_then_replay(scope: _CallScope, stream: Any) -> Any:
    # The response is evaluated at the run's on_llm_end, which LangChain calls while the stream is read.
    _SCOPES.set(_SCOPES.get() + (scope,))
    try:
        chunks = list(stream)
    finally:
        _pop_scope(scope)
        # A read that raised must still release the provider stream; a failing close must not replace it.
        try:
            close = getattr(stream, "close", None)
            if close is not None:
                close()
        except Exception:
            logger.debug("AI Guard langchain: failed to close the stream", exc_info=True)
    _record_fingerprints(scope, chunks)
    try:
        yield from chunks
    finally:
        for end in scope.ends or ():
            end()


def _langchain_buffered_astream(
    client: AIGuardClient, is_chat: bool, func: Callable[..., Any], instance: Any, args: Any, kwargs: Any
) -> Any:
    """astream() wrapper: async twin of _langchain_buffered_stream."""
    stream = func(*args, **kwargs)
    if not aiguard_config._ai_guard_analyze_stream_responses_enabled:
        return stream
    return _aread_then_replay(_stream_scope(client, is_chat, instance, args, kwargs), stream)


async def _aread_then_replay(scope: _CallScope, stream: Any) -> Any:
    _SCOPES.set(_SCOPES.get() + (scope,))
    try:
        chunks = [chunk async for chunk in stream]
    finally:
        _pop_scope(scope)
        # A cancelled or failed read must still release the provider stream; a failing close must not replace it.
        try:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()
        except Exception:
            logger.debug("AI Guard langchain: failed to close the stream", exc_info=True)
    _record_fingerprints(scope, chunks)
    try:
        for chunk in chunks:
            yield chunk
    finally:
        for end in scope.ends or ():
            result = end()
            if result is not None:
                await result


def _record_fingerprints(scope: _CallScope, chunks: list[Any]) -> None:
    # Chunk addition carries response_metadata into the message the caller (or an agent) assembles.
    metadata = getattr(chunks[-1], "response_metadata", None) if chunks else None
    if scope.fingerprints and isinstance(metadata, dict):
        metadata[_EVALUATED_KEY] = scope.fingerprints


def _pop_scope(scope: _CallScope) -> None:
    scopes = _SCOPES.get()
    if scopes and scopes[-1] is scope:
        _SCOPES.set(scopes[:-1])


def _run_key(run_manager: Any) -> Any:
    return getattr(run_manager, "run_id", None) or id(run_manager)


def _langchain_run_new_token(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    scope = _holding_scope()
    if scope is None:
        return func(*args, **kwargs)
    scope.held.setdefault(_run_key(instance), []).append(partial(func, *args, **kwargs))
    return None


async def _langchain_arun_new_token(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    scope = _holding_scope()
    if scope is None:
        return await func(*args, **kwargs)
    scope.held.setdefault(_run_key(instance), []).append(partial(func, *args, **kwargs))
    return None


def _langchain_run_end(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    """Evaluate the response first; the held tokens and the end reach callbacks only if it is allowed."""
    scope = _holding_scope()
    if scope is not None:
        held = scope.held.pop(_run_key(instance), ())
        try:
            scope.evaluate_run_end(get_argument_value(args, kwargs, 0, "response"))
        except AIGuardAbortError as error:
            # LangChain does not report an error raised here; close the run so callbacks see it end,
            # without letting a failing callback replace the block.
            try:
                instance.on_llm_error(error)
            except Exception:
                logger.debug("AI Guard langchain: on_llm_error callback failed", exc_info=True)
            raise
        for call in held:
            call()
        if scope.ends is not None:
            scope.ends.append(partial(func, *args, **kwargs))
            return None
    return func(*args, **kwargs)


async def _langchain_arun_end(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    scope = _holding_scope()
    if scope is not None:
        held = scope.held.pop(_run_key(instance), ())
        try:
            # Off the event loop: the evaluation is a blocking HTTP call.
            await asyncio.to_thread(scope.evaluate_run_end, get_argument_value(args, kwargs, 0, "response"))
        except AIGuardAbortError as error:
            try:
                await instance.on_llm_error(error)
            except Exception:
                logger.debug("AI Guard langchain: on_llm_error callback failed", exc_info=True)
            raise
        # Callbacks held from the sync manager that get_sync() derives return None instead of a coroutine.
        for call in held:
            result = call()
            if result is not None:
                await result
        if scope.ends is not None:
            scope.ends.append(partial(func, *args, **kwargs))
            return None
    return await func(*args, **kwargs)
