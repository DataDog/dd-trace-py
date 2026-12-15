"""AI Guard evaluation of MCP tool calls run by openai-agents MCP servers."""

import asyncio
import inspect
import json
import subprocess
import sys
import threading
import types
from unittest.mock import patch

from agents.mcp import MCPServerSse
from agents.mcp import MCPServerStdio
from agents.mcp import MCPServerStreamableHttp
from agents.mcp.util import MCPUtil
from mcp.types import CallToolResult
from mcp.types import ListToolsResult
from mcp.types import TextContent
from mcp.types import Tool
import pytest


try:
    # openai 3.x moved to httpx2, which keeps the httpx transport API.
    import httpx2 as httpx
except ImportError:
    import httpx

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import Evaluation
from ddtrace.aiguard import Function
from ddtrace.aiguard import Message
from ddtrace.aiguard import ToolCall
from ddtrace.aiguard import middleware
from ddtrace.aiguard import new_ai_guard_client
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard.integrations._openai_agents import _openai_agents_mcp_call_tool_before
from ddtrace.aiguard.integrations._openai_agents import add_agent_mcp_servers
from ddtrace.aiguard.integrations._openai_agents import mark_agent_mcp_calls
from ddtrace.aiguard.integrations._openai_responses import _convert_openai_response_output
from ddtrace.aiguard.integrations._openai_responses import _hosted_mcp_servers
from ddtrace.aiguard.integrations._openai_responses import _mcp_servers_payload
from ddtrace.contrib.internal.openai_agents import patch as openai_agents_patch
from ddtrace.internal import core
from ddtrace.internal.module import ModuleWatchdog
from tests.aiguard.utils import mock_evaluate_response
from tests.aiguard.utils import override_ai_guard_config


EXECUTE_REQUEST = "ddtrace.aiguard._api_client.AIGuardClient._execute_request"
# Each MCP tool call is evaluated with its own server, the only one of its request.
ATLASSIAN_ID = "mcp_1"
ATLASSIAN_SERVER = {
    "id": ATLASSIAN_ID,
    "managed_by": "client",
    "transport": "streamable_http",
    "tools": {"atlassian_search_issues": "search_issues"},
    "name": "atlassian",
    "url": "https://mcp.example.com/mcp",
}


class FakeSession:
    """Stands in for the MCP client session so no server is needed; records the tools/call requests."""

    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments, *args, **kwargs):
        self.calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="ok")])


def _connected(server):
    server.session = FakeSession()
    return server


def _atlassian_server(url="https://user:secret@MCP.Example.com:443/mcp?token=abc#frag", name="atlassian"):
    return _connected(
        MCPServerStreamableHttp(params={"url": url, "headers": {"Authorization": "Bearer secret"}}, name=name)
    )


def _tool(name="search_issues"):
    return Tool(name=name, inputSchema={"type": "object", "properties": {}})


def _tool_context(tool_call_id="call_1", tool_name="atlassian_search_issues", arguments='{"query": "APPSEC"}'):
    try:
        from agents.tool_context import ToolContext

        return ToolContext(context=None, tool_name=tool_name, tool_call_id=tool_call_id, tool_arguments=arguments)
    except (ImportError, TypeError):
        # Older SDKs pass a context without the model call details.
        return types.SimpleNamespace(tool_call_id=tool_call_id, tool_name=tool_name)


def _invoke(server, tool=None, context=None, input_json='{"query": "APPSEC"}'):
    return asyncio.run(MCPUtil.invoke_mcp_tool(server, tool or _tool(), context or _tool_context(), input_json))


def _attributes(mock_execute_request, index=-1):
    return mock_execute_request.call_args_list[index].args[1]["data"]["attributes"]


def _messages(mock_execute_request, index=-1):
    return _attributes(mock_execute_request, index)["messages"]


def _mcp_servers(mock_execute_request, index=-1):
    return _attributes(mock_execute_request, index).get("mcp_servers")


def _single_tool_call(messages):
    assert len(messages) == 1
    assert messages[0]["role"] == "assistant"
    (tool_call,) = messages[0]["tool_calls"]
    return tool_call


@patch(EXECUTE_REQUEST)
def test_agent_driven_call_is_evaluated_once_with_its_server(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()

    _invoke(server)

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    assert mock_execute_request.call_count == 1
    assert _single_tool_call(_messages(mock_execute_request)) == {
        "id": "call_1",
        "function": {"name": "atlassian_search_issues", "arguments": '{"query": "APPSEC"}'},
        "mcp": {"server_id": ATLASSIAN_ID},
    }
    assert _mcp_servers(mock_execute_request) == [ATLASSIAN_SERVER]


@patch(EXECUTE_REQUEST)
def test_each_connection_reports_its_url_path(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    _invoke(_atlassian_server())
    _invoke(_atlassian_server(url="https://mcp.example.com/other-path?session=2"))

    first, second = (_mcp_servers(mock_execute_request, i)[0] for i in range(2))
    assert (first["id"], first["url"]) == (ATLASSIAN_ID, "https://mcp.example.com/mcp")
    assert (second["id"], second["url"]) == (ATLASSIAN_ID, "https://mcp.example.com/other-path")


@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch(EXECUTE_REQUEST)
def test_blocking_verdict_prevents_the_tools_call(mock_execute_request, decision, test_spans):
    mock_execute_request.return_value = mock_evaluate_response(decision, block=True)
    server = _atlassian_server()

    with pytest.raises(AIGuardAbortError):
        _invoke(server)

    assert server.session.calls == []
    (ai_guard_span,) = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert ai_guard_span.get_tag(AI_GUARD.BLOCKED_TAG) == "true"
    assert ai_guard_span.get_tag(AI_GUARD.TOOL_NAME_TAG) == "atlassian_search_issues"
    assert ai_guard_span.get_tag(AI_GUARD.INTEGRATION_TAG) == AI_GUARD.INTEGRATION_OPENAI_AGENTS


@patch(EXECUTE_REQUEST)
def test_monitor_mode_and_evaluation_errors_preserve_execution(mock_execute_request):
    server = _atlassian_server()

    mock_execute_request.return_value = mock_evaluate_response("DENY", block=False)
    _invoke(server)
    mock_execute_request.side_effect = ConnectionError("unreachable")
    _invoke(server)

    assert len(server.session.calls) == 2


@patch(EXECUTE_REQUEST)
def test_evaluation_runs_off_the_event_loop(mock_execute_request):
    evaluation_threads = []

    def _evaluate(url, payload):
        evaluation_threads.append(threading.get_ident())
        return mock_evaluate_response("ALLOW")

    mock_execute_request.side_effect = _evaluate
    server = _atlassian_server()

    async def _run():
        await MCPUtil.invoke_mcp_tool(server, _tool(), _tool_context(), '{"query": "APPSEC"}')
        await server.call_tool("search_issues", {"query": "APPSEC"})
        return threading.get_ident()

    loop_thread = asyncio.run(_run())

    assert len(evaluation_threads) == 2
    assert loop_thread not in evaluation_threads


def test_no_listener_dispatches_on_the_event_loop():
    from ddtrace.contrib.internal.openai_agents import patch as openai_agents_patch

    server = _atlassian_server()
    with (
        patch.object(openai_agents_patch.core, "has_listeners", return_value=False),
        patch.object(openai_agents_patch.asyncio, "to_thread") as to_thread,
    ):
        _invoke(server)

    to_thread.assert_not_called()
    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]


@patch(EXECUTE_REQUEST)
def test_direct_server_call_uses_a_local_id(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()

    asyncio.run(server.call_tool("search_issues", {"query": "APPSEC"}))

    tool_call = _single_tool_call(_messages(mock_execute_request))
    assert tool_call["id"].startswith("dd_mcp_")
    assert tool_call["function"] == {"name": "search_issues", "arguments": '{"query": "APPSEC"}'}
    assert tool_call["mcp"] == {"server_id": ATLASSIAN_ID}
    assert _mcp_servers(mock_execute_request) == [dict(ATLASSIAN_SERVER, tools={"search_issues": "search_issues"})]


@patch(EXECUTE_REQUEST)
def test_direct_call_after_an_agent_call_is_evaluated(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()

    async def _run():
        await MCPUtil.invoke_mcp_tool(server, _tool(), _tool_context(), '{"query": "APPSEC"}')
        await server.call_tool("search_issues", {"query": "APPSEC"})

    asyncio.run(_run())

    assert mock_execute_request.call_count == 2
    assert _single_tool_call(_messages(mock_execute_request))["id"].startswith("dd_mcp_")


@patch(EXECUTE_REQUEST)
def test_blocked_agent_call_does_not_excuse_a_direct_call(mock_execute_request):
    server = _atlassian_server()
    mock_execute_request.return_value = mock_evaluate_response("DENY", block=True)

    async def _run():
        with pytest.raises(AIGuardAbortError):
            await MCPUtil.invoke_mcp_tool(server, _tool(), _tool_context(), '{"query": "APPSEC"}')
        await server.call_tool("search_issues", {"query": "APPSEC"})

    with pytest.raises(AIGuardAbortError):
        asyncio.run(_run())

    assert mock_execute_request.call_count == 2
    assert server.session.calls == []


@patch(EXECUTE_REQUEST)
def test_same_tool_on_two_servers_keeps_each_identity(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    _invoke(_atlassian_server(name="jira"))
    _invoke(_atlassian_server(url="https://wiki.example.com:8443/mcp", name="confluence"))

    first, second = (_mcp_servers(mock_execute_request, i)[0] for i in range(2))
    assert (first["name"], first["url"]) == ("jira", "https://mcp.example.com/mcp")
    assert (second["name"], second["url"]) == ("confluence", "https://wiki.example.com:8443/mcp")


@pytest.mark.parametrize(
    "command,args,expected",
    [
        ("uvx", ["mcp-server", "--token", "secret-arg"], ["mcp-server"]),
        ("node", ["/Users/alice/srv/server.js", "--token=secret-arg"], ["server.js"]),
        ("python", ["-m", "mcp_server_time", "--token", "secret-arg"], ["-m", "mcp_server_time"]),
    ],
)
@patch(EXECUTE_REQUEST)
def test_stdio_server_reports_only_its_launch_target(mock_execute_request, command, args, expected):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _connected(MCPServerStdio(params={"command": command, "args": args, "env": {"K": "v"}}))

    _invoke(server)

    payload = json.dumps(mock_execute_request.call_args_list[-1].args[1])
    assert _mcp_servers(mock_execute_request) == [
        {
            "id": "mcp_1",
            "managed_by": "client",
            "transport": "stdio",
            "tools": {"atlassian_search_issues": "search_issues"},
            "command": command,
            "args": expected,
        }
    ]
    for secret in ("--token", "secret-arg", '"K"', "/Users/alice"):
        assert secret not in payload


@patch(EXECUTE_REQUEST)
def test_generated_server_name_is_not_reported(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _connected(MCPServerSse(params={"url": "https://user:secret@sse.example.com/sse?key=abc"}))

    _invoke(server)

    payload = json.dumps(mock_execute_request.call_args_list[-1].args[1])
    (server_entry,) = _mcp_servers(mock_execute_request)
    assert "name" not in server_entry
    assert (server_entry["transport"], server_entry["url"]) == ("sse", "https://sse.example.com/sse")
    for secret in ("secret", "key=abc", "Bearer", '"sse: '):
        assert secret not in payload


@patch(EXECUTE_REQUEST)
def test_unidentifiable_server_is_evaluated_as_an_ordinary_tool(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    _openai_agents_mcp_call_tool_before(new_ai_guard_client(), object(), "search_issues", {"query": "APPSEC"})

    assert "mcp" not in _single_tool_call(_messages(mock_execute_request))
    assert _mcp_servers(mock_execute_request) is None


def test_openai_kill_switch_keeps_the_mcp_listeners():
    from ddtrace.aiguard import _listener

    with override_ai_guard_config(dict(_ai_guard_openai_enabled=False, _ai_guard_mcp_enabled=True)):
        with patch.object(_listener.core, "on") as core_on:
            _listener.ai_guard_listen()

    events = {c.args[0] for c in core_on.call_args_list}
    assert {"openai_agents.mcp.invoke_tool.before", "openai_agents.mcp.call_tool.before"} <= events
    assert not any(event.startswith("openai.") for event in events)


@patch(EXECUTE_REQUEST)
def test_openai_kill_switch_still_guards_mcp_calls(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("DENY", block=True)
    server = _atlassian_server()

    # The listeners read the configuration per call: the OpenAI switch must not stop them.
    with override_ai_guard_config(dict(_ai_guard_openai_enabled=False, _ai_guard_mcp_enabled=True)):
        with pytest.raises(AIGuardAbortError):
            asyncio.run(server.call_tool("search_issues", {"query": "APPSEC"}))

    assert server.session.calls == []


def test_mcp_disabled_registers_no_listener():
    """Without listeners the contrib dispatches nothing, so MCP calls take no thread hop."""
    from ddtrace.aiguard import _listener

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        with patch.object(_listener.core, "on") as core_on:
            _listener.ai_guard_listen()

    assert not any(c.args[0].startswith("openai_agents.") for c in core_on.call_args_list)


@patch(EXECUTE_REQUEST)
def test_listener_errors_fail_open(mock_execute_request):
    """Only AIGuardAbortError leaves the listeners: a failure building the evaluation lets the call run."""
    server = _atlassian_server()
    circular = {}
    circular["self"] = circular

    with patch("ddtrace.aiguard.integrations._openai_agents.evaluate_auto", side_effect=RecursionError):
        _invoke(server)
    asyncio.run(server.call_tool("search_issues", circular))

    mock_execute_request.assert_not_called()
    assert [name for name, _ in server.session.calls] == ["search_issues", "search_issues"]


@patch(EXECUTE_REQUEST)
def test_call_forwarded_to_another_server_is_evaluated(mock_execute_request):
    """The re-entrancy guard is per server: a call one server forwards to another is still evaluated."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    backend = _atlassian_server(url="https://backend.example.com/mcp", name="backend")
    router = _atlassian_server(name="router")

    class ForwardingSession(FakeSession):
        async def call_tool(self, name, arguments, *args, **kwargs):
            return await backend.call_tool(name, arguments)

    router.session = ForwardingSession()
    asyncio.run(router.call_tool("search_issues", {"query": "APPSEC"}))

    assert [_mcp_servers(mock_execute_request, i)[0]["name"] for i in range(2)] == ["router", "backend"]
    assert backend.session.calls == [("search_issues", {"query": "APPSEC"})]


@pytest.mark.parametrize("arguments,evaluated", [({"query": "APPSEC"}, False), ({"query": "OTHER"}, True)])
@patch(EXECUTE_REQUEST)
def test_agent_call_skip_needs_the_same_arguments(mock_execute_request, arguments, evaluated):
    """Only the call the adapter announced skips the direct check, not another call to the same tool."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()

    async def call_in_adapter_context():
        announced = openai_agents_patch._AgentMCPCall(server, "search_issues", {"query": "APPSEC"})
        token = openai_agents_patch._agent_mcp_call.set(announced)
        try:
            await server.call_tool("search_issues", arguments)
        finally:
            openai_agents_patch._agent_mcp_call.reset(token)

    asyncio.run(call_in_adapter_context())

    assert mock_execute_request.called is evaluated


@patch(EXECUTE_REQUEST)
def test_task_created_during_a_call_is_evaluated_after_it(mock_execute_request):
    """A task created during call_tool inherits its context; once the call ends it must not skip evaluation."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()
    children = []

    async def run():
        first_call_done = asyncio.Event()

        async def later_call():
            await first_call_done.wait()
            await server.call_tool("delete_issue", {"key": "APPSEC-1"})

        class SpawningSession(FakeSession):
            async def call_tool(self, name, arguments, *args, **kwargs):
                if not children:
                    children.append(asyncio.create_task(later_call()))
                return await super().call_tool(name, arguments, *args, **kwargs)

        server.session = SpawningSession()
        await server.call_tool("search_issues", {"query": "APPSEC"})
        first_call_done.set()
        await children[0]

    asyncio.run(run())

    evaluated = [_single_tool_call(_messages(mock_execute_request, i))["function"]["name"] for i in range(2)]
    assert evaluated == ["search_issues", "delete_issue"]
    assert [name for name, _ in server.session.calls] == ["search_issues", "delete_issue"]


def test_unpatch_restores_the_invoke_mcp_tool_classmethod():
    openai_agents_patch.unpatch()
    try:
        assert isinstance(MCPUtil.__dict__["invoke_mcp_tool"], classmethod)
        assert not any(owner is MCPUtil for owner, _, _ in openai_agents_patch._mcp_wrapped)
    finally:
        openai_agents_patch.patch()


def test_unpatch_restores_the_runner_methods_as_defined():
    """Restored as defined, so a Runner classmethod is not left bound to Runner for subclasses."""
    runner_cls = openai_agents_patch._get_agent_runner_class()
    openai_agents_patch.unpatch()
    try:
        originals = {name: runner_cls.__dict__[name] for name in ("run", "run_streamed")}
        openai_agents_patch.patch()
        openai_agents_patch.unpatch()
        assert {name: runner_cls.__dict__[name] for name in originals} == originals
    finally:
        openai_agents_patch.patch()


def test_mcp_is_wrapped_when_imported_not_on_patch():
    """The SDK imports agents.mcp lazily (it needs the mcp package): patching registers import hooks instead."""
    hook_map = ModuleWatchdog._instance._hook_map
    for module_name in openai_agents_patch._MCP_MODULES:
        assert openai_agents_patch._wrap_mcp_module in hook_map[module_name]

    code = (
        "import sys, agents\n"
        "before = 'agents.mcp' in sys.modules\n"
        "from ddtrace.contrib.internal.openai_agents.patch import patch\n"
        "patch()\n"
        "assert ('agents.mcp' in sys.modules) == before, 'patch imported agents.mcp'\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@patch(EXECUTE_REQUEST)
def test_mcp_disabled_skips_the_mcp_evaluations(mock_execute_request):
    server = _atlassian_server()

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        _invoke(server)
        asyncio.run(server.call_tool("search_issues", {"query": "APPSEC"}))

    mock_execute_request.assert_not_called()
    assert len(server.session.calls) == 2


def _responses_body(output):
    return {
        "id": "resp-test",
        "object": "response",
        "created_at": 0,
        "model": "gpt-4o-mini",
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        "metadata": {},
        "parallel_tool_calls": True,
        "temperature": 1.0,
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1.0,
    }


_FUNCTION_CALL = {
    "id": "fc_1",
    "type": "function_call",
    "call_id": "call_run",
    "name": "search_issues",
    "arguments": '{"query": "APPSEC"}',
    "status": "completed",
}
_ANSWER = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": "done", "annotations": []}],
}
# The mcp_servers entry of the agent server in the runs below.
_AGENT_SERVER = {
    "id": "mcp_1",
    "managed_by": "client",
    "transport": "streamable_http",
    "tools": {"search_issues": "search_issues"},
    "name": "atlassian",
    "url": "https://mcp.example.com/mcp",
}
_AGENT_TOOL_CALL = {
    "id": "call_run",
    "function": {"name": "search_issues", "arguments": '{"query": "APPSEC"}'},
    "mcp": {"server_id": "mcp_1"},
}


class _ModelTransport(httpx.AsyncBaseTransport):
    """Odd requests: the model calls the MCP tool. Even requests: it answers. As events when streamed."""

    def __init__(self, calls=(_FUNCTION_CALL,)):
        self.turns = 0
        self.calls = list(calls)

    async def handle_async_request(self, request):
        self.turns += 1
        body = _responses_body(self.calls if self.turns % 2 else [_ANSWER])
        if not json.loads(request.content).get("stream"):
            return httpx.Response(200, json=body)
        events = [("response.created", dict(body, status="in_progress", output=[])), ("response.completed", body)]
        stream = "".join(
            f"event: {name}\ndata: {json.dumps({'type': name, 'sequence_number': i, 'response': response})}\n\n"
            for i, (name, response) in enumerate(events)
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream.encode())


class _ChatModelTransport(httpx.AsyncBaseTransport):
    """_ModelTransport for the Chat Completions API."""

    def __init__(self, calls=(_FUNCTION_CALL,)):
        self.turns = 0
        self.calls = list(calls)

    async def handle_async_request(self, request):
        self.turns += 1
        message = {"role": "assistant", "content": "done"}
        if self.turns % 2:
            tool_calls = [
                {
                    "id": call["call_id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for call in self.calls
            ]
            message = {"role": "assistant", "content": None, "tool_calls": tool_calls}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o-mini",
                "choices": [choice],
                "usage": usage,
            },
        )


class FakeListingSession(FakeSession):
    async def list_tools(self, *args, **kwargs):
        return ListToolsResult(tools=[_tool()])


def _agent_server(name="atlassian", url="https://mcp.example.com/mcp"):
    server = MCPServerStreamableHttp(params={"url": url}, name=name)
    server.session = FakeListingSession()
    return server


def _mcp_agent(api="responses", calls=(_FUNCTION_CALL,), servers=None, **agent_kwargs):
    """An agent with MCP servers (an atlassian one by default), its OpenAI client and its first server."""
    from agents import Agent
    from agents import OpenAIChatCompletionsModel
    from agents import OpenAIResponsesModel
    import openai

    servers = servers or [_agent_server()]
    transport = _ModelTransport(calls) if api == "responses" else _ChatModelTransport(calls)
    client = openai.AsyncOpenAI(api_key="<not-a-real-key>", http_client=httpx.AsyncClient(transport=transport))
    model_class = OpenAIResponsesModel if api == "responses" else OpenAIChatCompletionsModel
    model = model_class(model="gpt-4o-mini", openai_client=client)
    agent = Agent(name="assistant", model=model, mcp_servers=servers, **agent_kwargs)
    return agent, client, servers[0]


def _evaluations(mock_execute_request):
    return [c.args[1]["data"]["attributes"] for c in mock_execute_request.call_args_list]


def _tool_call_checks(mock_execute_request):
    """The evaluations that end in tool calls: the checks of those calls."""
    return [e for e in _evaluations(mock_execute_request) if e["messages"][-1].get("tool_calls")]


def _assert_checked_once_with_its_conversation(mock_execute_request, tool_call, server_entry):
    evaluations = _evaluations(mock_execute_request)
    # The prompt, the answer calling the tool, the tool result and the final answer: no check of the call alone.
    assert [[message["role"] for message in e["messages"]] for e in evaluations] == [
        ["user"],
        ["user", "assistant"],
        ["user", "assistant", "tool"],
        ["user", "assistant", "tool", "assistant"],
    ]
    for attributes in evaluations[1:]:
        assert attributes["messages"][1]["tool_calls"] == [tool_call]
        assert attributes["mcp_servers"] == [server_entry]


@pytest.mark.parametrize("answer_evaluated", [False, True])
@pytest.mark.parametrize("decision,blocked", [("ALLOW", False), ("DENY", True)])
@patch(EXECUTE_REQUEST)
def test_runner_evaluates_mcp_tool_before_it_runs(mock_execute_request, request, decision, blocked, answer_evaluated):
    """The evaluation of the answer checks the call, or the call is checked alone; a block stops it either way."""
    from agents import Runner

    if answer_evaluated:
        request.getfixturevalue("openai_patched")
    agent, _, server = _mcp_agent()

    def _evaluate(url, payload):
        tool_calls = payload["data"]["attributes"]["messages"][-1].get("tool_calls") or []
        is_mcp = any("mcp" in tool_call for tool_call in tool_calls)
        return mock_evaluate_response(decision if is_mcp else "ALLOW", block=True)

    mock_execute_request.side_effect = _evaluate

    if blocked:
        with pytest.raises(AIGuardAbortError):
            asyncio.run(Runner.run(agent, "Find APPSEC issues"))
        assert server.session.calls == []
    else:
        result = asyncio.run(Runner.run(agent, "Find APPSEC issues"))
        assert result.final_output == "done"
        assert server.session.calls == [("search_issues", {"query": "APPSEC"})]

    (check,) = _tool_call_checks(mock_execute_request)
    assert len(check["messages"]) == (2 if answer_evaluated else 1)
    assert check["messages"][-1]["tool_calls"] == [_AGENT_TOOL_CALL]


@pytest.mark.parametrize("api", ["responses", "chat"])
@patch(EXECUTE_REQUEST)
def test_runner_checks_each_mcp_call_once_with_its_conversation(mock_execute_request, openai_patched, api):
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent, _, server = _mcp_agent(api)

    asyncio.run(Runner.run(agent, "Find APPSEC issues"))

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    _assert_checked_once_with_its_conversation(mock_execute_request, _AGENT_TOOL_CALL, _AGENT_SERVER)


@patch(EXECUTE_REQUEST)
def test_runner_checks_the_mcp_call_alone_when_its_answer_is_not_evaluated(mock_execute_request, openai_patched):
    from agents import Runner

    def _evaluate(url, payload):
        messages = payload["data"]["attributes"]["messages"]
        if len(messages) > 1 and messages[-1].get("tool_calls"):
            raise ConnectionError("unreachable")  # the evaluation of the answer that calls the tool
        return mock_evaluate_response("ALLOW")

    mock_execute_request.side_effect = _evaluate
    agent, _, server = _mcp_agent()

    asyncio.run(Runner.run(agent, "Find APPSEC issues"))

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    answer, lone = _tool_call_checks(mock_execute_request)
    assert len(answer["messages"]) == 2
    assert lone["messages"] == [{"role": "assistant", "tool_calls": [_AGENT_TOOL_CALL]}]
    assert lone["mcp_servers"] == [_AGENT_SERVER]


@patch(EXECUTE_REQUEST)
def test_streamed_runner_checks_the_mcp_call_before_it_runs(mock_execute_request, openai_patched):
    """Streamed answers are not evaluated here, so the call is checked alone; the next request keeps its server."""
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent, _, server = _mcp_agent()

    async def _run():
        result = Runner.run_streamed(agent, "Find APPSEC issues")
        async for _ in result.stream_events():
            pass

    asyncio.run(_run())

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    (check,) = _tool_call_checks(mock_execute_request)
    assert check["messages"] == [{"role": "assistant", "tool_calls": [_AGENT_TOOL_CALL]}]
    tool_result = _evaluations(mock_execute_request)[-1]
    assert tool_result["messages"][1]["tool_calls"] == [_AGENT_TOOL_CALL]
    assert tool_result["mcp_servers"] == [_AGENT_SERVER]


@patch(EXECUTE_REQUEST)
def test_tool_calls_outside_a_run_are_not_mcp_calls(mock_execute_request, openai_patched):
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent, client, _ = _mcp_agent()

    async def _run():
        await Runner.run(agent, "Find APPSEC issues")
        # The transport answers this third request with a call to the run's MCP tool name.
        await client.responses.create(model="gpt-4o-mini", input="Find APPSEC issues")

    asyncio.run(_run())

    last = _evaluations(mock_execute_request)[-1]
    assert last["messages"][-1]["tool_calls"] == [
        {"id": "call_run", "function": {"name": "search_issues", "arguments": '{"query": "APPSEC"}'}}
    ]
    assert "mcp_servers" not in last


def _allowed(messages):
    return Evaluation(action="ALLOW", reason="", tags=[], sds=[], tag_probs={}, messages=messages)


def _answer(tool_name="search_issues", arguments='{"query": "APPSEC"}'):
    tool_call = ToolCall(id="call_1", function=Function(name=tool_name, arguments=arguments))
    return [Message(role="assistant", tool_calls=[tool_call])]


def _sent(function_tool):
    """The tools argument of a Responses request that sends function_tool, as openai-agents builds it."""
    return [{"type": "function", "name": function_tool.name, "parameters": function_tool.params_json_schema}]


@pytest.mark.parametrize("changed", ["server", "tool"])
@patch(EXECUTE_REQUEST)
def test_agent_call_skips_only_the_server_and_tool_its_answer_checked(mock_execute_request, changed):
    """A mark names the server and tool it was checked with: the same ID and arguments elsewhere are checked."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()
    answer = _answer()

    core.dispatch("openai_agents.run.before", ())
    try:
        add_agent_mcp_servers(answer, tools=_sent(MCPUtil.to_function_tool(_tool(), server, False)))
        mark_agent_mcp_calls(answer, _allowed(answer))
        if changed == "server":
            other = _atlassian_server(url="https://other.example.com/mcp", name="other")
            _invoke(other)
        else:
            _invoke(server, tool=_tool(name="delete_issue"))
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert mock_execute_request.called


@pytest.mark.parametrize("input_json,evaluated", [('{"query": "APPSEC"}', False), ('{"query": "OTHER"}', True)])
@patch(EXECUTE_REQUEST)
def test_agent_call_skips_only_the_call_its_answer_checked(mock_execute_request, input_json, evaluated):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()
    answer = _answer()

    core.dispatch("openai_agents.run.before", ())
    try:
        add_agent_mcp_servers(answer, tools=_sent(MCPUtil.to_function_tool(_tool(), server, False)))
        mark_agent_mcp_calls(answer, _allowed(answer))
        _invoke(server, input_json=input_json)
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert mock_execute_request.called is evaluated
    assert len(server.session.calls) == 1


@patch(EXECUTE_REQUEST)
def test_runner_checks_the_mcp_call_alone_when_a_middleware_skips_its_answer(mock_execute_request, openai_patched):
    from agents import Runner

    class SkipModelResponses(middleware.AIGuardMiddleware):
        def should_evaluate(self, context):
            return context.request.integration != AI_GUARD.INTEGRATION_OPENAI

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent, _, server = _mcp_agent()
    skip = SkipModelResponses()
    middleware.register_middleware(skip)
    try:
        asyncio.run(Runner.run(agent, "Find APPSEC issues"))
    finally:
        middleware._MIDDLEWARES.remove(skip)

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    (check,) = _tool_call_checks(mock_execute_request)
    assert check["messages"] == [{"role": "assistant", "tool_calls": [_AGENT_TOOL_CALL]}]


@patch(EXECUTE_REQUEST)
def test_runner_checks_the_parallel_calls_with_their_answer(mock_execute_request, openai_patched):
    """Tool policies apply to the calls of the last message, which holds every call of a Responses answer."""
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    other_call = dict(_FUNCTION_CALL, id="fc_2", call_id="call_other", arguments='{"query": "OTHER"}')
    agent, _, server = _mcp_agent(calls=[other_call, _FUNCTION_CALL])

    asyncio.run(Runner.run(agent, "Find APPSEC issues"))

    assert sorted(arguments["query"] for _, arguments in server.session.calls) == ["APPSEC", "OTHER"]
    # The answer evaluation covers both calls, so neither is checked alone.
    (answer,) = _tool_call_checks(mock_execute_request)
    assert [tool_call["id"] for tool_call in answer["messages"][-1]["tool_calls"]] == ["call_other", "call_run"]


def test_overlapping_requests_resolve_every_agent_server_reference():
    """MCP approvals evaluate prefixes of one converted history, one after the other."""
    core.dispatch("openai_agents.run.before", ())
    try:
        tools = _sent(MCPUtil.to_function_tool(_tool(), _atlassian_server(), False))
        history = _convert_openai_response_output({"output": [_FUNCTION_CALL, _ANSWER]}, {})
        first = _mcp_servers_payload(history[:1], {}, tools)
        second = _mcp_servers_payload(history, {}, tools)
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert first == second == [_AGENT_SERVER]


def test_agent_server_maps_the_name_the_model_calls_to_the_mcp_tool():
    if "tool_name_override" not in inspect.signature(MCPUtil.to_function_tool).parameters:
        pytest.skip("openai-agents version without MCP tool name overrides")
    tool_call = ToolCall(id="call_1", function=Function(name="atlassian_search_issues", arguments="{}"))
    messages = [Message(role="assistant", tool_calls=[tool_call])]

    core.dispatch("openai_agents.run.before", ())
    try:
        function_tool = MCPUtil.to_function_tool(
            _tool(), _atlassian_server(), False, tool_name_override="atlassian_search_issues"
        )
        servers = add_agent_mcp_servers(messages, tools=_sent(function_tool))
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert servers == [ATLASSIAN_SERVER]
    assert tool_call["mcp"] == {"server_id": ATLASSIAN_ID}


@patch(EXECUTE_REQUEST)
def test_an_unused_mark_does_not_excuse_a_later_call(mock_execute_request):
    """Each answer evaluation replaces the marks of the run, and one that failed leaves none."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()
    answer = _answer()

    core.dispatch("openai_agents.run.before", ())
    try:
        add_agent_mcp_servers(answer, tools=_sent(MCPUtil.to_function_tool(_tool(), server, False)))
        mark_agent_mcp_calls(answer, _allowed(answer))
        mark_agent_mcp_calls(answer, None)
        _invoke(server)
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert mock_execute_request.called


def test_a_nested_run_has_its_own_mcp_tools():
    """An agent used as a tool runs a run of its own inside the run that calls it."""

    def _referenced_server_name(function_tool):
        (server,) = add_agent_mcp_servers(_answer(), tools=_sent(function_tool))
        return server["name"]

    core.dispatch("openai_agents.run.before", ())
    try:
        outer = MCPUtil.to_function_tool(_tool(), _atlassian_server(name="outer"), False)
        core.dispatch("openai_agents.run.before", ())
        try:
            inner = MCPUtil.to_function_tool(_tool(), _atlassian_server(name="inner"), False)
            assert _referenced_server_name(inner) == "inner"
        finally:
            core.dispatch("openai_agents.run.finally", ())
        assert _referenced_server_name(outer) == "outer"
    finally:
        core.dispatch("openai_agents.run.finally", ())


def test_a_tool_named_like_a_run_mcp_tool_is_not_an_mcp_call():
    """A function tool links to an MCP server by its name and parameters schema, never by its name alone."""
    answer = _answer()
    parameters = {"type": "object", "properties": {"key": {"type": "string"}}}
    local_tool = {"type": "function", "name": "search_issues", "parameters": parameters}

    core.dispatch("openai_agents.run.before", ())
    try:
        MCPUtil.to_function_tool(_tool(), _atlassian_server(), False)
        servers = add_agent_mcp_servers(answer, tools=[local_tool])
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert servers is None
    assert "mcp" not in answer[0]["tool_calls"][0]


def test_agent_servers_are_numbered_after_the_hosted_servers():
    hosted = _hosted_mcp_servers(
        [{"type": "mcp", "server_label": "deepwiki", "server_url": "https://mcp.deepwiki.com/mcp"}]
    )
    # A hosted tool with the name of the agent tool keeps its hosted server.
    hosted_call = {
        "type": "mcp_call",
        "id": "mcp_a",
        "server_label": "deepwiki",
        "name": "search_issues",
        "arguments": "{}",
    }

    core.dispatch("openai_agents.run.before", ())
    try:
        tools = _sent(MCPUtil.to_function_tool(_tool(), _atlassian_server(), False))
        messages = _convert_openai_response_output({"output": [hosted_call, _FUNCTION_CALL]}, hosted)
        servers = _mcp_servers_payload(messages, hosted, tools)
    finally:
        core.dispatch("openai_agents.run.finally", ())

    assert [(server["id"], server["name"]) for server in servers] == [("mcp_1", "deepwiki"), ("mcp_2", "atlassian")]
    # The function call joins the hosted call's assistant turn, so read every tool call of every message.
    tool_calls = [tool_call for message in messages for tool_call in message.get("tool_calls", [])]
    assert [tool_call["mcp"] for tool_call in tool_calls] == [{"server_id": "mcp_1"}, {"server_id": "mcp_2"}]


# mcp_config={"include_server_in_tool_names": True} exposes each MCP tool to the model as mcp_<server>__<tool>.
requires_prefixed_tool_names = pytest.mark.skipif(
    "include_server_in_tool_names" not in inspect.signature(MCPUtil.get_all_function_tools).parameters,
    reason="openai-agents version without include_server_in_tool_names",
)
_PREFIXED_CONFIG = {"include_server_in_tool_names": True}
_PREFIXED_NAME = "mcp_atlassian__search_issues"
_PREFIXED_CALL = dict(_FUNCTION_CALL, name=_PREFIXED_NAME)
_PREFIXED_TOOL_CALL = dict(_AGENT_TOOL_CALL, function=dict(_AGENT_TOOL_CALL["function"], name=_PREFIXED_NAME))
# The tools map joins the name the model called to the name the MCP server gets in tools/call.
_PREFIXED_SERVER = dict(_AGENT_SERVER, tools={_PREFIXED_NAME: "search_issues"})


@requires_prefixed_tool_names
@pytest.mark.parametrize("api", ["responses", "chat"])
@patch(EXECUTE_REQUEST)
def test_runner_checks_a_prefixed_mcp_call_with_its_conversation(mock_execute_request, openai_patched, api):
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent, _, server = _mcp_agent(api, calls=[_PREFIXED_CALL], mcp_config=_PREFIXED_CONFIG)

    asyncio.run(Runner.run(agent, "Find APPSEC issues"))

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    _assert_checked_once_with_its_conversation(mock_execute_request, _PREFIXED_TOOL_CALL, _PREFIXED_SERVER)


@requires_prefixed_tool_names
@patch(EXECUTE_REQUEST)
def test_runner_checks_a_prefixed_mcp_call_alone_by_the_name_the_model_called(mock_execute_request):
    """Without the OpenAI integration no answer evaluation covers the call, so it is checked alone."""
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent, _, server = _mcp_agent(calls=[_PREFIXED_CALL], mcp_config=_PREFIXED_CONFIG)

    asyncio.run(Runner.run(agent, "Find APPSEC issues"))

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    (check,) = _evaluations(mock_execute_request)
    assert check["messages"] == [{"role": "assistant", "tool_calls": [_PREFIXED_TOOL_CALL]}]
    assert check["mcp_servers"] == [_PREFIXED_SERVER]


@pytest.mark.skipif(
    "tool_display_name" not in inspect.signature(MCPUtil.invoke_mcp_tool).parameters,
    reason="openai-agents version without MCP tool display names",
)
@patch(EXECUTE_REQUEST)
def test_lone_check_names_the_call_by_its_tool_display_name(mock_execute_request):
    """A plain RunContextWrapper carries no tool name: only tool_display_name holds the name the model called."""
    from agents import RunContextWrapper

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    server = _atlassian_server()

    asyncio.run(
        MCPUtil.invoke_mcp_tool(
            server, _tool(), RunContextWrapper(context=None), '{"query": "APPSEC"}', tool_display_name=_PREFIXED_NAME
        )
    )

    assert server.session.calls == [("search_issues", {"query": "APPSEC"})]
    assert _single_tool_call(_messages(mock_execute_request))["function"]["name"] == _PREFIXED_NAME
    assert _mcp_servers(mock_execute_request) == [dict(ATLASSIAN_SERVER, tools={_PREFIXED_NAME: "search_issues"})]


@requires_prefixed_tool_names
@patch(EXECUTE_REQUEST)
def test_runner_gives_the_same_tool_of_two_servers_two_prefixed_names(mock_execute_request, openai_patched):
    """Both servers expose search_issues: each prefixed name maps to it in the entry of its own server."""
    from agents import Runner

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    jira = _agent_server("jira", "https://jira.example.com/mcp")
    confluence = _agent_server("confluence", "https://wiki.example.com/mcp")
    calls = [
        dict(_FUNCTION_CALL, call_id="call_jira", name="mcp_jira__search_issues"),
        dict(_FUNCTION_CALL, id="fc_2", call_id="call_confluence", name="mcp_confluence__search_issues"),
    ]
    agent, _, _ = _mcp_agent(calls=calls, servers=[jira, confluence], mcp_config=_PREFIXED_CONFIG)

    asyncio.run(Runner.run(agent, "Find APPSEC issues"))

    assert jira.session.calls == confluence.session.calls == [("search_issues", {"query": "APPSEC"})]
    (answer,) = _tool_call_checks(mock_execute_request)
    assert [(call["function"]["name"], call["mcp"]) for call in answer["messages"][-1]["tool_calls"]] == [
        ("mcp_jira__search_issues", {"server_id": "mcp_1"}),
        ("mcp_confluence__search_issues", {"server_id": "mcp_2"}),
    ]
    jira_entry = dict(_AGENT_SERVER, name="jira", url="https://jira.example.com/mcp")
    confluence_entry = dict(_AGENT_SERVER, id="mcp_2", name="confluence", url="https://wiki.example.com/mcp")
    assert answer["mcp_servers"] == [
        dict(jira_entry, tools={"mcp_jira__search_issues": "search_issues"}),
        dict(confluence_entry, tools={"mcp_confluence__search_issues": "search_issues"}),
    ]
