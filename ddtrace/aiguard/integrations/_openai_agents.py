"""AI Guard evaluation of MCP tool calls run by openai-agents MCP servers.

openai-agents converts the tools of each configured MCP server into function tools and runs the
ones the model selects through MCPUtil.invoke_mcp_tool, which knows the server, the original tool
name, the model-visible name and the model call ID. Applications can also call server.call_tool
directly. Both are evaluated before the tools/call request is sent; the contrib announces an
agent-driven call once, at the adapter, and dispatches the server.call_tool event for direct calls
only. During a run, the OpenAI listeners reference the MCP server of each call to one of the run's MCP
tools, so the evaluation of the model response that selects a call checks it, with its conversation, and
the adapter skips it. A call that no response evaluation checked is evaluated on its own.
"""

from collections.abc import Mapping
from contextvars import ContextVar
import json
from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace.aiguard._api_client import _SKIPPED_REASON
from ddtrace.aiguard._api_client import AIGuardAbortError
from ddtrace.aiguard._api_client import AIGuardClient
from ddtrace.aiguard._api_client import Evaluation
from ddtrace.aiguard._api_client import Function
from ddtrace.aiguard._api_client import Message
from ddtrace.aiguard._api_client import ToolCall
from ddtrace.aiguard._common import _get
from ddtrace.aiguard._common import evaluate_auto
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._types import MCPServer
from ddtrace.aiguard._types import MCPTransport
from ddtrace.aiguard.integrations._mcp import client_mcp_server
from ddtrace.aiguard.integrations._mcp import local_tool_call_id
from ddtrace.aiguard.integrations._mcp import mcp_reference
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.settings.aiguard import aiguard_config


logger = ddlogger.get_logger(__name__)

# Matched on the class hierarchy so subclasses of the SDK servers keep their transport.
_TRANSPORT_BY_SERVER_CLASS: dict[str, MCPTransport] = {
    "MCPServerStdio": AI_GUARD.MCP_TRANSPORT_STDIO,
    "MCPServerSse": AI_GUARD.MCP_TRANSPORT_SSE,
    "MCPServerStreamableHttp": AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP,
}
# Names the SDK generates when none is configured. They embed the stdio command or the raw URL,
# so they are never reported; the command and URL are reported through their own fields.
_GENERATED_NAME_PREFIXES = ("stdio: ", "sse: ", "streamable_http: ")


def _server_entry(server: Any) -> Optional[MCPServer]:
    """The mcp_servers entry of an SDK server, from the parameters it was configured with."""
    transport: MCPTransport = next(
        (
            _TRANSPORT_BY_SERVER_CLASS[cls.__name__]
            for cls in type(server).__mro__
            if cls.__name__ in _TRANSPORT_BY_SERVER_CLASS
        ),
        AI_GUARD.MCP_TRANSPORT_UNKNOWN,
    )
    name = getattr(server, "name", None)
    if isinstance(name, str) and name.startswith(_GENERATED_NAME_PREFIXES):
        name = None
    params = getattr(server, "params", None)
    if transport == AI_GUARD.MCP_TRANSPORT_STDIO:
        # MCPServerStdio keeps its parameters as an mcp StdioServerParameters model.
        return client_mcp_server(
            transport, name=name, command=getattr(params, "command", None), args=getattr(params, "args", None)
        )
    url = params.get("url") if transport != AI_GUARD.MCP_TRANSPORT_UNKNOWN and isinstance(params, Mapping) else None
    return client_mcp_server(transport, name=name, url=url)


def _read_server_entry(server: Any) -> Optional[MCPServer]:
    try:
        return _server_entry(server)
    except Exception:
        logger.debug("Failed to read the openai-agents MCP server", exc_info=True)
        return None


class _CheckedCall(NamedTuple):
    """A call to a run MCP tool that the evaluation of its model response checked."""

    call_id: str
    arguments: str
    server_id: int  # id() of the MCP server object, alive in the run's tools
    tool_name: str  # original name of the MCP tool


class _AgentRun:
    """One openai-agents run: its MCP tools by the name the model calls them, and the calls a response check covered."""

    __slots__ = ("tools", "evaluated")

    def __init__(self) -> None:
        # (server, original name, the parameters schema of its function tool)
        self.tools: dict[str, tuple[Any, str, dict[str, Any]]] = {}
        self.evaluated: set[_CheckedCall] = set()


# Innermost run last: an agent used as a tool runs its own run inside the run that calls it.
_agent_runs: ContextVar[tuple[_AgentRun, ...]] = ContextVar("ai_guard_openai_agents_runs", default=())


def _current_run() -> Optional[_AgentRun]:
    runs = _agent_runs.get()
    return runs[-1] if runs else None


def _openai_agents_run_before() -> None:
    """Listener for openai_agents.run.before."""
    _agent_runs.set(_agent_runs.get() + (_AgentRun(),))


def _openai_agents_run_finally() -> None:
    """Listener for openai_agents.run.finally."""
    runs = _agent_runs.get()
    if runs:
        _agent_runs.set(runs[:-1])


def _openai_agents_mcp_to_function_tool_after(server: Any, tool: Any, function_tool: Any) -> None:
    """Listener for openai_agents.mcp.to_function_tool.after: record the MCP tool under the name the model calls."""
    run = _current_run()
    name, original_name = getattr(function_tool, "name", None), getattr(tool, "name", None)
    schema = getattr(function_tool, "params_json_schema", None)
    if run is None or not (isinstance(name, str) and name and isinstance(original_name, str) and original_name):
        return
    if isinstance(schema, dict):
        run.tools[name] = (server, original_name, schema)


def _sent_mcp_tools(run: _AgentRun, tools: Any) -> dict[str, tuple[Any, str]]:
    """The run MCP tools that tools send, by name: a function tool links by name and schema, never by name alone."""
    sent: dict[str, tuple[Any, str]] = {}
    for tool in tools if isinstance(tools, (list, tuple)) else ():
        # Chat Completions tools hold their name and parameters under function, Responses tools hold them directly.
        # Recent SDKs send a copy of the schema, so it is compared by value.
        function = _get(tool, "function") or tool
        name = _get(function, "name")
        mcp_tool = run.tools.get(name) if isinstance(name, str) else None
        if mcp_tool is not None and _get(function, "parameters") == mcp_tool[2]:
            sent[name] = (mcp_tool[0], mcp_tool[1])
    return sent


def add_agent_mcp_servers(
    messages: list[Message], mcp_servers: Optional[list[MCPServer]] = None, used_ids: int = 0, tools: Any = None
) -> Optional[list[MCPServer]]:
    """Write in messages the server reference of each call to a run MCP tool that tools send, replacing earlier ones.

    Returns mcp_servers followed by the entries of those servers, numbered after the used_ids IDs already in use.
    """
    run = _current_run()
    if run is None or not run.tools or not aiguard_config._ai_guard_mcp_enabled:
        return mcp_servers
    sent = _sent_mcp_tools(run, tools)
    if not sent:
        return mcp_servers
    hosted_ids = {server["id"] for server in mcp_servers or ()}
    entries: dict[int, Optional[MCPServer]] = {}
    added: list[MCPServer] = []
    for message in messages:
        for tool_call in message.get("tool_calls") or []:
            reference = tool_call.get("mcp")
            if reference is not None and reference["server_id"] in hosted_ids:
                continue
            name = tool_call["function"]["name"]
            if not isinstance(name, str) or name not in sent:
                continue
            server, original_name = sent[name]
            if id(server) not in entries:
                entry = entries[id(server)] = _read_server_entry(server)
                if entry is not None:
                    entry["id"] = f"mcp_{used_ids + len(added) + 1}"
                    added.append(entry)
            entry = entries[id(server)]
            if entry is not None:
                tool_call["mcp"] = mcp_reference(entry, name, original_name)
    return (mcp_servers or []) + added or None


def mark_agent_mcp_calls(messages: list[Message], evaluation: Optional[Evaluation]) -> None:
    """Replace the marks of the current run with the calls to its MCP tools that evaluation checked.

    Those are the calls of its last message, the only ones tool policies apply to; a failed or skipped one checked none.
    """
    run = _current_run()
    if run is None:
        return
    marks: set[_CheckedCall] = set()
    last = messages[-1] if messages else None
    if evaluation is not None and evaluation["reason"] != _SKIPPED_REASON and last and last.get("role") == "assistant":
        for tool_call in last.get("tool_calls") or []:
            name, arguments = tool_call["function"]["name"], tool_call["function"]["arguments"] or "{}"
            # Only a call referenced to its server was checked as an MCP call.
            if "mcp" in tool_call and isinstance(name, str) and name in run.tools and isinstance(arguments, str):
                server, original_name, _ = run.tools[name]
                marks.add(_CheckedCall(tool_call["id"], arguments, id(server), original_name))
    run.evaluated = marks


def _evaluate_mcp_call(
    client: AIGuardClient, server: Any, call_id: str, name: str, arguments: str, tool_name: str
) -> None:
    """Evaluate one MCP tool call with its server entry; a server that cannot be identified leaves an ordinary call."""
    tool_call = ToolCall(id=call_id, function=Function(name=name, arguments=arguments))
    entry = _read_server_entry(server)
    if entry is not None:
        tool_call["mcp"] = mcp_reference(entry, name, tool_name)
    messages = [Message(role="assistant", tool_calls=[tool_call])]
    evaluate_auto(client, messages, AI_GUARD.INTEGRATION_OPENAI_AGENTS, [entry] if entry else None)


def _openai_agents_mcp_invoke_tool_before(
    client: AIGuardClient, server: Any, tool: Any, context: Any, input_json: Any, tool_display_name: Any
) -> None:
    """Listener for openai_agents.mcp.invoke_tool.before; fails open, only AIGuardAbortError propagates."""
    try:
        if not aiguard_config._ai_guard_mcp_enabled:
            return
        tool_name = getattr(tool, "name", None)
        if not isinstance(tool_name, str) or not tool_name:
            return
        call_id = getattr(context, "tool_call_id", None)
        call_id = call_id if isinstance(call_id, str) and call_id else None
        arguments = input_json if isinstance(input_json, str) and input_json else "{}"
        run = _current_run()
        checked = _CheckedCall(call_id, arguments, id(server), tool_name) if call_id is not None else None
        if run is not None and checked in run.evaluated:
            # Checked, on this server and tool, by the evaluation of the model response that requested it.
            run.evaluated.discard(checked)
            return
        model_name = tool_display_name or getattr(context, "tool_name", None) or tool_name
        _evaluate_mcp_call(client, server, call_id or local_tool_call_id(), str(model_name), arguments, tool_name)
    except AIGuardAbortError:
        raise
    except Exception:
        logger.debug("Failed to evaluate openai-agents MCP tool call", exc_info=True)


def _openai_agents_mcp_call_tool_before(client: AIGuardClient, server: Any, tool_name: Any, arguments: Any) -> None:
    """Listener for openai_agents.mcp.call_tool.before (direct calls); fails open, only AIGuardAbortError propagates."""
    try:
        if not aiguard_config._ai_guard_mcp_enabled:
            return
        if not isinstance(tool_name, str) or not tool_name:
            return
        # Direct call: no model asked for it, so an ID marked local.
        _evaluate_mcp_call(
            client, server, local_tool_call_id(), tool_name, json.dumps(arguments or {}, default=str), tool_name
        )
    except AIGuardAbortError:
        raise
    except Exception:
        logger.debug("Failed to evaluate openai-agents MCP tool call", exc_info=True)
