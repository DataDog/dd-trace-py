"""AI Guard evaluation of client-managed MCP tools converted by langchain-mcp-adapters."""

import contextlib
import importlib
import json
import os
import sys
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest


pytest.importorskip("langchain_mcp_adapters")

from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from langchain_core.messages import ToolMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration  # noqa: E402
from langchain_core.outputs import ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from mcp.types import CallToolResult  # noqa: E402
from mcp.types import ListToolsResult  # noqa: E402
from mcp.types import TextContent  # noqa: E402
from mcp.types import Tool as MCPTool  # noqa: E402

from ddtrace.aiguard import AIGuardAbortError  # noqa: E402
from ddtrace.aiguard.integrations._mcp import stdio_program  # noqa: E402
from tests.aiguard.langchain._agent_helpers import add  # noqa: E402
from tests.aiguard.langchain._agent_helpers import evaluate_requests  # noqa: E402
from tests.aiguard.langchain._agent_helpers import mcp_requests  # noqa: E402
from tests.aiguard.langchain._agent_helpers import rewriting_agent  # noqa: E402
from tests.aiguard.langchain._agent_helpers import scripted_agent  # noqa: E402
from tests.aiguard.langchain._agent_helpers import tool_call_reply  # noqa: E402
from tests.aiguard.utils import mock_evaluate_response  # noqa: E402
from tests.aiguard.utils import override_ai_guard_config  # noqa: E402


QUERY_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
SEARCH = MCPTool(name="search", description="Search the docs.", inputSchema=QUERY_SCHEMA)
FETCH = MCPTool(name="fetch", description="Fetch a page.", inputSchema=QUERY_SCHEMA)
REMOTE_URL = "https://url-user:url-pass@MCP.example.com:8443/mcp/path?token=qs-secret#frag-secret"
# The reported URL: WHATWG host and path, without userinfo, query or fragment.
REMOTE_SENT_URL = "https://mcp.example.com:8443/mcp/path"
# Each MCP tool call is evaluated with its own server, the only one of its request.
SERVER_ID = "mcp_1"
SECRETS = ("url-user", "url-pass", "qs-secret", "frag-secret", "hdr-secret", "env-secret", "arg-secret")
# The stdio MCP server of the Anthropic MCP tests, with an echo tool.
ECHO_SERVER = os.path.join(os.path.dirname(os.path.dirname(__file__)), "anthropic", "mcp_echo_server.py")


class FakeSession:
    """Stands in for mcp.ClientSession: lists the given tools and records each call_tool."""

    def __init__(self, tools=(SEARCH,)):
        self.tools = list(tools)
        self.calls: list = []

    async def initialize(self):
        return None

    async def list_tools(self, cursor=None):
        return ListToolsResult(tools=self.tools)

    async def call_tool(self, name, arguments=None, *args, **kwargs):
        self.calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="found")])


async def _load(session=None, **kwargs) -> Any:
    from langchain_mcp_adapters import tools as adapter_tools

    return await adapter_tools.load_mcp_tools(session, **kwargs)


def _remote_connection(transport: str = "streamable_http") -> dict[str, Any]:
    return {"transport": transport, "url": REMOTE_URL, "headers": {"Authorization": "Bearer hdr-secret"}}


@contextlib.contextmanager
def _sessions_created_on_demand(session: FakeSession):
    """Make the adapter's create_session yield the fake session instead of connecting."""

    @contextlib.asynccontextmanager
    async def create_session(connection, **kwargs):
        yield session

    with patch("langchain_mcp_adapters.tools.create_session", create_session):
        yield


def _assert_no_secrets(request: dict[str, Any]) -> None:
    payload = json.dumps(request)
    for secret in SECRETS:
        assert secret not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport, expected",
    [("streamable_http", "streamable_http"), ("http", "streamable_http"), ("sse", "sse"), ("websocket", "unknown")],
)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_direct_call_remote_server(mock_execute_request, langchain, transport, expected):
    """A call outside ToolNode is evaluated alone, with the server's URL and none of its credentials."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(transport), server_name="docs")

    assert "found" in str(await search.ainvoke({"query": "aiguard"}))

    assert session.calls == [("search", {"query": "aiguard"})]
    assert mock_execute_request.call_count == 1
    request = evaluate_requests(mock_execute_request)[0]
    assert request["mcp_servers"] == [
        {
            "id": SERVER_ID,
            "managed_by": "client",
            "transport": expected,
            "tools": {"search": "search"},
            "name": "docs",
            "url": REMOTE_SENT_URL,
        }
    ]
    (message,) = request["messages"]
    assert message["role"] == "assistant"
    (tool_call,) = message["tool_calls"]
    assert tool_call["id"].startswith("dd_mcp_")
    assert tool_call["function"] == {"name": "search", "arguments": '{"query": "aiguard"}'}
    assert tool_call["mcp"] == {"server_id": SERVER_ID}
    _assert_no_secrets(request)


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_websocket_server_has_its_name_alone(mock_execute_request, langchain):
    """The backend accepts only http and https URLs, so a ws or wss url is never sent."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    connection = {"transport": "websocket", "url": "wss://mcp.example.com/mcp"}
    (search,) = await _load(FakeSession(), connection=connection, server_name="docs")

    await search.ainvoke({"query": "aiguard"})

    assert evaluate_requests(mock_execute_request)[0]["mcp_servers"] == [
        {"id": SERVER_ID, "managed_by": "client", "transport": "unknown", "tools": {"search": "search"}, "name": "docs"}
    ]


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_direct_call_stdio_server(mock_execute_request, langchain):
    """A stdio launcher reports its command and package only; other args and env are never sent."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    connection = {
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@scope/pkg", "/home/u/arg-secret", "--token=tok-secret"],
        "env": {"TOKEN": "env-secret"},
    }
    (search,) = await _load(FakeSession(), connection=connection, server_name="local")

    await search.ainvoke({"query": "aiguard"})

    request = evaluate_requests(mock_execute_request)[0]
    assert request["mcp_servers"] == [
        {
            "id": SERVER_ID,
            "managed_by": "client",
            "transport": "stdio",
            "tools": {"search": "search"},
            "name": "local",
            "command": "npx",
            "args": ["@scope/pkg"],
        }
    ]
    _assert_no_secrets(request)
    assert "tok-secret" not in json.dumps(request)


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_npx_servers_report_the_package_they_run(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    for package in ("@modelcontextprotocol/server-filesystem", "@modelcontextprotocol/server-git"):
        connection = {"transport": "stdio", "command": "npx", "args": ["-y", package]}
        (search,) = await _load(FakeSession(), connection=connection, server_name="local")
        await search.ainvoke({"query": "a"})

    servers = [request["mcp_servers"][0] for request in evaluate_requests(mock_execute_request)]
    assert [server["args"] for server in servers] == [
        ["@modelcontextprotocol/server-filesystem"],
        ["@modelcontextprotocol/server-git"],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command,args,expected",
    [
        ("node", ["/home/u/srv/server.js", "--token=tok-secret"], ["server.js"]),
        ("docker", ["run", "-e", "TOKEN=tok-secret", "image"], None),
    ],
)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_stdio_script_reports_its_file_name_and_other_launches_no_args(
    mock_execute_request, langchain, command, args, expected
):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    connection = {"transport": "stdio", "command": command, "args": args}
    (search,) = await _load(FakeSession(), connection=connection, server_name="local")

    await search.ainvoke({"query": "a"})

    request = evaluate_requests(mock_execute_request)[0]
    (server,) = request["mcp_servers"]
    assert server["id"] == SERVER_ID
    assert server["command"] == command
    assert server.get("args") == expected
    assert "tok-secret" not in json.dumps(request)
    assert "/home/u" not in json.dumps(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_direct_call_block_prevents_the_mcp_request(mock_execute_request, langchain, decision):
    """A block raises before any MCP session is created, despite the adapter's tool error handling."""
    mock_execute_request.return_value = mock_evaluate_response(decision)
    session = FakeSession()
    with _sessions_created_on_demand(session):
        (search,) = await _load(connection=_remote_connection(), server_name="docs")
    session_created = []

    @contextlib.asynccontextmanager
    async def create_session(connection, **kwargs):
        session_created.append(connection)
        yield session

    with patch("langchain_mcp_adapters.tools.create_session", create_session):
        with pytest.raises(AIGuardAbortError):
            await search.ainvoke({"query": "drop tables"})

    assert session_created == []
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_direct_call_decision_without_blocking_executes(mock_execute_request, langchain, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision, block=False)
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")

    assert "found" in str(await search.ainvoke({"query": "aiguard"}))

    assert mock_execute_request.call_count == 1
    assert session.calls == [("search", {"query": "aiguard"})]


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_multi_server_client_keeps_servers_apart(mock_execute_request, langchain):
    """Two servers exposing the same tool keep their own entry and original name through get_tools."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    client = MultiServerMCPClient(
        {
            "alpha": {"transport": "streamable_http", "url": "https://alpha.example.com/mcp"},
            "beta": {"transport": "sse", "url": "https://beta.example.com/sse"},
        },
        tool_name_prefix=True,
    )
    with _sessions_created_on_demand(session):
        tools = {t.name: t for t in await client.get_tools()}
        await tools["alpha_search"].ainvoke({"query": "a"})
        await tools["beta_search"].ainvoke({"query": "b"})

    assert session.calls == [("search", {"query": "a"}), ("search", {"query": "b"})]
    alpha, beta = (request["mcp_servers"][0] for request in evaluate_requests(mock_execute_request))
    assert (alpha["name"], alpha["url"]) == ("alpha", "https://alpha.example.com/mcp")
    assert (beta["name"], beta["url"]) == ("beta", "https://beta.example.com/sse")
    assert alpha["tools"] == {"alpha_search": "search"}
    assert beta["tools"] == {"beta_search": "search"}
    calls = [request["messages"][-1]["tool_calls"][0] for request in evaluate_requests(mock_execute_request)]
    assert [call["mcp"]["server_id"] for call in calls] == [alpha["id"], beta["id"]]
    assert [call["function"]["name"] for call in calls] == ["alpha_search", "beta_search"]


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_session_only_server_is_identified_by_name(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    (search,) = await _load(FakeSession(), server_name="docs")

    await search.ainvoke({"query": "aiguard"})

    assert evaluate_requests(mock_execute_request)[0]["mcp_servers"] == [
        {
            "id": SERVER_ID,
            "managed_by": "client",
            "transport": "unknown",
            "tools": {"search": "search"},
            "name": "docs",
        }
    ]


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_session_without_server_metadata_is_an_ordinary_tool(mock_execute_request, langchain):
    """With nothing to identify the server, the tool is left untouched and not evaluated on its own."""
    session = FakeSession()
    (search,) = await _load(session)

    assert "found" in str(await search.ainvoke({"query": "aiguard"}))

    assert mock_execute_request.call_count == 0
    assert session.calls == [("search", {"query": "aiguard"})]


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_mcp_disabled_leaves_tools_untouched(mock_execute_request, langchain):
    session = FakeSession()
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
        assert "found" in str(await search.ainvoke({"query": "aiguard"}))

    assert mock_execute_request.call_count == 0
    assert session.calls == [("search", {"query": "aiguard"})]


@pytest.mark.parametrize(
    "mcp,anthropic,langchain_enabled,captured",
    [
        (True, True, True, True),
        (True, False, True, True),
        (True, True, False, True),
        (True, False, False, False),
        (False, True, True, False),
    ],
)
def test_listener_captures_mcp_transports_only_for_session_integrations(mcp, anthropic, langchain_enabled, captured):
    from ddtrace.aiguard import _listener

    listeners = ["_langchain_listen", "_litellm_listen", "_openai_listen", "_openai_agents_listen", "_anthropic_listen"]
    config = dict(
        _ai_guard_mcp_enabled=mcp,
        _ai_guard_anthropic_enabled=anthropic,
        _ai_guard_langchain_enabled=langchain_enabled,
    )
    with contextlib.ExitStack() as stack:
        stack.enter_context(override_ai_guard_config(config))
        stack.enter_context(patch.object(_listener, "new_ai_guard_client"))
        stack.enter_context(patch.object(_listener.core, "on"))
        for listener in listeners:
            stack.enter_context(patch.object(_listener, listener))
        capture = stack.enter_context(patch.object(_listener, "capture_mcp_transports"))
        _listener.ai_guard_listen()

    assert capture.call_count == (1 if captured else 0)


@pytest.mark.parametrize("mcp", [True, False])
def test_install_langchain_mcp_registers_the_hook_only_with_mcp(mcp):
    from ddtrace.aiguard.integrations import _langchain

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=mcp)):
        with patch.object(_langchain.ModuleWatchdog, "register_module_hook") as register:
            _langchain.install_langchain_mcp(object())

    assert register.call_count == (1 if mcp else 0)


@pytest.mark.parametrize("session_type", [MagicMock, AsyncMock])
def test_mock_session_has_no_recorded_server(session_type):
    """A mock synthesizes the stream attribute: the tool keeps the server name alone."""
    from ddtrace.aiguard._constants import AI_GUARD
    from ddtrace.aiguard.integrations._langchain import _session_server
    from ddtrace.aiguard.integrations._mcp import client_mcp_server
    from ddtrace.aiguard.integrations._mcp import client_session_server

    session = session_type()

    assert client_session_server(session) is None
    assert _session_server(session, "docs") == client_mcp_server(AI_GUARD.MCP_TRANSPORT_UNKNOWN, name="docs")


@pytest.mark.asyncio
async def test_metadata_stays_off_the_tool_fields(langchain):
    """The server rides on the coroutine only, so tool metadata and serialization are unchanged."""
    (search,) = await _load(FakeSession(), connection=_remote_connection(), server_name="docs")

    assert search.metadata is None
    assert "mcp.example.com" not in json.dumps(search.model_dump(exclude={"coroutine", "func"}), default=str)
    assert search.coroutine._dd_ai_guard_mcp[1] == "search"


requires_create_agent = pytest.mark.skipif(
    not hasattr(importlib.import_module("langchain.agents"), "create_agent"),
    reason="create_agent API introduced in langchain 1.0",
)


@requires_create_agent
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["ainvoke", "astream"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_mcp_call_gets_one_mcp_aware_check(mock_execute_request, langchain, stream):
    """ToolNode evaluates the MCP call with the conversation and its server; the tool adds no second check."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = scripted_agent([search, add], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])
    inputs = {"messages": [HumanMessage(content="look it up")]}

    if stream:
        async for _ in agent.astream(inputs):
            pass
    else:
        await agent.ainvoke(inputs)

    assert session.calls == [("search", {"query": "aiguard"})]
    # prompt, model response (no MCP metadata), ToolNode MCP check, tool result, final answer
    assert mock_execute_request.call_count == 5
    (request,) = mcp_requests(mock_execute_request)
    assert request["messages"][0] == {"role": "user", "content": "look it up"}
    tool_call = request["messages"][-1]["tool_calls"][0]
    assert tool_call["id"] == "call_1"
    assert tool_call["mcp"] == {"server_id": SERVER_ID}
    assert request["mcp_servers"][0]["tools"] == {"search": "search"}
    _assert_no_secrets(request)


@requires_create_agent
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_block_prevents_the_mcp_request(mock_execute_request, langchain, decision):
    def evaluate(*args: Any, **kwargs: Any):
        return mock_evaluate_response(decision if args[1]["data"]["attributes"].get("mcp_servers") else "ALLOW")

    mock_execute_request.side_effect = evaluate
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = scripted_agent([search], [tool_call_reply("search", {"query": "drop"}), AIMessage(content="done")])

    with pytest.raises(AIGuardAbortError):
        await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == []
    assert len(mcp_requests(mock_execute_request)) == 1


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_arguments_changed_during_the_evaluation_are_checked_again(mock_execute_request, langchain):
    reply = tool_call_reply("search", {"query": "aiguard"})
    args = reply.tool_calls[0]["args"]

    def evaluate(*call_args: Any, **call_kwargs: Any):
        if call_args[1]["data"]["attributes"].get("mcp_servers"):
            # The application changes the call's arguments while ToolNode's evaluation is in flight.
            args["query"] = "changed"
        return mock_evaluate_response("ALLOW")

    mock_execute_request.side_effect = evaluate
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = scripted_agent([search], [reply, AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == [("search", {"query": "changed"})]
    toolnode_check, tool_check = mcp_requests(mock_execute_request)
    assert toolnode_check["messages"][-1]["tool_calls"][0]["function"]["arguments"] == '{"query": "aiguard"}'
    assert tool_check["messages"][-1]["tool_calls"][0]["function"]["arguments"] == '{"query": "changed"}'


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_arguments_rewritten_by_middleware_are_checked_again(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = rewriting_agent(
        [search], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")], {"query": "rewritten"}
    )

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == [("search", {"query": "rewritten"})]
    toolnode_check, tool_check = mcp_requests(mock_execute_request)
    assert toolnode_check["messages"][-1]["tool_calls"][0]["function"]["arguments"] == '{"query": "aiguard"}'
    assert tool_check["messages"][-1]["tool_calls"][0]["function"]["arguments"] == '{"query": "rewritten"}'


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_block_of_rewritten_arguments_prevents_the_mcp_request(mock_execute_request, langchain):
    def evaluate(*args: Any, **kwargs: Any):
        return mock_evaluate_response("DENY" if "rewritten" in json.dumps(args[1]) else "ALLOW")

    mock_execute_request.side_effect = evaluate
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = rewriting_agent(
        [search], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")], {"query": "rewritten"}
    )

    with pytest.raises(AIGuardAbortError):
        await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == []


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_ordinary_tool_has_no_mcp(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = scripted_agent([search, add], [tool_call_reply("add", {"a": 1, "b": 2}), AIMessage(content="3")])

    await agent.ainvoke({"messages": [HumanMessage(content="add")]})

    assert session.calls == []
    assert mcp_requests(mock_execute_request) == []
    for request in evaluate_requests(mock_execute_request):
        for message in request["messages"]:
            assert all("mcp" not in call for call in message.get("tool_calls") or ())


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_mcp_disabled(mock_execute_request, langchain):
    """With MCP off, ToolNode keeps today's behaviour: the call evaluated with the response is not re-checked."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
        agent = scripted_agent([search], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])
        await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == [("search", {"query": "aiguard"})]
    assert mcp_requests(mock_execute_request) == []
    # prompt, response with the tool call, tool result, final answer
    assert mock_execute_request.call_count == 4


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_direct_call_of_a_renamed_tool_reports_the_new_name(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    (search,) = await _load(FakeSession(), connection=_remote_connection(), server_name="docs")
    search.name = "docs_search"

    await search.ainvoke({"query": "aiguard"})

    request = evaluate_requests(mock_execute_request)[0]
    assert request["messages"][0]["tool_calls"][0]["function"]["name"] == "docs_search"
    assert request["mcp_servers"][0]["tools"] == {"docs_search": "search"}


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_copied_mcp_tool_gets_one_mcp_aware_check(mock_execute_request, langchain):
    """A copy shares the guarded coroutine, so ToolNode's check still exempts it from the in-tool check."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    agent = scripted_agent(
        [search.model_copy()], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")]
    )

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == [("search", {"query": "aiguard"})]
    assert mock_execute_request.call_count == 5
    (request,) = mcp_requests(mock_execute_request)
    assert request["messages"][-1]["tool_calls"][0]["id"] == "call_1"


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_parallel_mcp_calls_each_get_one_check(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    reply = AIMessage(
        content="",
        tool_calls=[
            {"name": "search", "args": {"query": "a"}, "id": "call_a"},
            {"name": "search", "args": {"query": "b"}, "id": "call_b"},
        ],
    )
    agent = scripted_agent([search], [reply, AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look both up")]})

    assert sorted(session.calls, key=str) == [("search", {"query": "a"}), ("search", {"query": "b"})]
    checked = sorted(
        (call["id"], call["function"]["arguments"])
        for call in (request["messages"][-1]["tool_calls"][0] for request in mcp_requests(mock_execute_request))
    )
    assert checked == [("call_a", '{"query": "a"}'), ("call_b", '{"query": "b"}')]


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_mcp_calls_of_the_history_stay_unreferenced(mock_execute_request, langchain):
    """Only the checked call gets its server: the current tools may not be the ones that made earlier calls."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    search, fetch = await _load(FakeSession(tools=(SEARCH, FETCH)), connection=_remote_connection(), server_name="docs")
    # A resumed conversation: an earlier search call that another server answered.
    earlier = [
        HumanMessage(content="look it up"),
        tool_call_reply("search", {"query": "a"}, "call_0"),
        ToolMessage(content="from another server", tool_call_id="call_0"),
    ]
    replies = [
        tool_call_reply("add", {"a": 1, "b": 2}, "call_1"),
        tool_call_reply("fetch", {"query": "c"}, "call_2"),
        AIMessage(content="done"),
    ]

    await scripted_agent([search, fetch, add], replies).ainvoke({"messages": earlier})

    *_, request = mcp_requests(mock_execute_request)
    calls = [call for message in request["messages"] for call in message.get("tool_calls") or ()]
    assert [(call["id"], call.get("mcp")) for call in calls] == [
        ("call_0", None),
        ("call_1", None),
        ("call_2", {"server_id": "mcp_1"}),
    ]
    (docs,) = request["mcp_servers"]
    assert (docs["id"], docs["name"], docs["tools"]) == ("mcp_1", "docs", {"fetch": "fetch"})


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_provider_mcp_call_of_the_history_keeps_its_server(mock_execute_request, langchain):
    """A call that OpenAI ran keeps its own server, even when an MCP tool of the agent has the same name.

    The earlier client call stays unreferenced, and the checked one gets its server after the provider one.
    """
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    search, fetch = await _load(FakeSession(tools=(SEARCH, FETCH)), connection=_remote_connection(), server_name="docs")
    provider_search = {
        "type": "mcp_call",
        "id": "mcp_call_1",
        "server_label": "deepwiki",
        "name": "search",
        "arguments": '{"query": "a"}',
        "output": "found",
    }
    replies = [
        AIMessage(content=[provider_search], tool_calls=[{"name": "fetch", "args": {"query": "b"}, "id": "call_1"}]),
        tool_call_reply("search", {"query": "c"}, "call_2"),
        AIMessage(content="done"),
    ]

    await scripted_agent([search, fetch], replies).ainvoke({"messages": [HumanMessage(content="look it up")]})

    # The ToolNode check of call_2: in the evaluation of the reply that asked for it, call_2 has no MCP reference.
    (request,) = [
        request
        for request in mcp_requests(mock_execute_request)
        if "mcp" in ((request["messages"][-1].get("tool_calls") or [{}])[-1])
        and request["messages"][-1]["tool_calls"][-1]["id"] == "call_2"
    ]
    calls = [call for message in request["messages"] for call in message.get("tool_calls") or ()]
    assert [(call["id"], call.get("mcp")) for call in calls] == [
        ("mcp_call_1", {"server_id": "mcp_1"}),
        ("call_1", None),
        ("call_2", {"server_id": "mcp_2"}),
    ]
    deepwiki, docs = request["mcp_servers"]
    assert (deepwiki["id"], deepwiki["managed_by"], deepwiki["name"]) == ("mcp_1", "provider", "deepwiki")
    assert (docs["id"], docs["managed_by"], docs["name"]) == ("mcp_2", "client", "docs")
    assert docs["tools"] == {"search": "search"}


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_provider_mcp_call_of_the_same_reply_precedes_the_checked_call(
    mock_execute_request, langchain
):
    """The ToolNode check keeps the MCP calls that the provider ran in the reply that asked for the client call."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    (search,) = await _load(FakeSession(), connection=_remote_connection(), server_name="docs")
    provider_search = {
        "type": "mcp_call",
        "id": "mcp_call_1",
        "server_label": "deepwiki",
        "name": "search",
        "arguments": '{"query": "a"}',
        "output": "found",
    }
    replies = [
        AIMessage(content=[provider_search], tool_calls=[{"name": "search", "args": {"query": "b"}, "id": "call_1"}]),
        AIMessage(content="done"),
    ]

    await scripted_agent([search], replies).ainvoke({"messages": [HumanMessage(content="look it up")]})

    (request,) = [
        request
        for request in mcp_requests(mock_execute_request)
        if request["messages"][-1].get("tool_calls", [{}])[-1].get("id") == "call_1"
        and "mcp" in request["messages"][-1]["tool_calls"][-1]
    ]
    assert request["messages"][-2] == {"role": "tool", "tool_call_id": "mcp_call_1", "content": "found"}
    calls = [call for message in request["messages"] for call in message.get("tool_calls") or ()]
    assert [(call["id"], call.get("mcp")) for call in calls] == [
        ("mcp_call_1", {"server_id": "mcp_1"}),
        ("call_1", {"server_id": "mcp_2"}),
    ]


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_wrapper_tool_named_like_the_mcp_tool_keeps_the_inner_check(mock_execute_request, langchain):
    """ToolNode running a non-MCP tool of the same name does not exempt the MCP call it makes."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    session = FakeSession()
    (mcp_search,) = await _load(session, connection=_remote_connection(), server_name="docs")

    @tool("search")
    async def wrapper(query: str) -> str:
        """Search the docs through MCP."""
        return str(await mcp_search.ainvoke({"query": query}))

    agent = scripted_agent([wrapper], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert session.calls == [("search", {"query": "aiguard"})]
    (request,) = mcp_requests(mock_execute_request)
    (message,) = request["messages"]
    assert message["tool_calls"][0]["mcp"] == {"server_id": SERVER_ID}


@pytest.mark.asyncio
@patch("langchain_openai.chat_models.ChatOpenAI._agenerate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_agent_executor_mcp_call_gets_the_in_tool_check(
    mock_execute_request, mock_agenerate, langchain_openai, openai_url
):
    """Legacy AgentExecutor: the response check, then the in-tool MCP check with no conversation context."""
    from langchain_classic.agents import AgentExecutor
    from langchain_classic.agents import create_openai_functions_agent
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_core.prompts import MessagesPlaceholder

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    function_call = {"name": "search", "arguments": json.dumps({"query": "aiguard"})}
    mock_agenerate.side_effect = [
        ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content="", additional_kwargs={"function_call": function_call}))
            ]
        ),
        ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))]),
    ]
    session = FakeSession()
    (search,) = await _load(session, connection=_remote_connection(), server_name="docs")
    prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    executor = AgentExecutor(agent=create_openai_functions_agent(llm, [search], prompt), tools=[search])
    executor.agent.stream_runnable = False

    await executor.ainvoke({"input": "look it up"})

    assert session.calls == [("search", {"query": "aiguard"})]
    (request,) = mcp_requests(mock_execute_request)
    (message,) = request["messages"]
    assert message["tool_calls"][0]["id"] != ""
    assert message["tool_calls"][0]["mcp"] == {"server_id": SERVER_ID}


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_converter_wrapped_twice_checks_each_call_once(mock_execute_request, langchain):
    """A second AI Guard converter wrapper, as a hook run twice would add, adds no second check."""
    from langchain_mcp_adapters import tools as adapter_tools
    import wrapt

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    guarded = adapter_tools.convert_mcp_tool_to_langchain_tool
    # The same AI Guard wrapper (partial of _langchain_mcp_convert_tool) applied a second time.
    wrapt.wrap_function_wrapper(adapter_tools, "convert_mcp_tool_to_langchain_tool", guarded._self_wrapper)
    try:
        (search,) = await _load(FakeSession(), server_name="docs")
        await search.ainvoke({"query": "aiguard"})
    finally:
        adapter_tools.convert_mcp_tool_to_langchain_tool = guarded

    assert len(evaluate_requests(mock_execute_request)) == 1


def test_unpatched_converter_passes_conversions_through(langchain):
    """The converter stays wrapped from AI Guard's start; while LangChain is unpatched it tags nothing."""
    from langchain_mcp_adapters import tools as adapter_tools

    from ddtrace.contrib.internal.langchain.patch import patch as langchain_patch
    from ddtrace.contrib.internal.langchain.patch import unpatch as langchain_unpatch

    langchain_unpatch()
    try:
        converted = adapter_tools.convert_mcp_tool_to_langchain_tool(FakeSession(), SEARCH, server_name="docs")
        assert not hasattr(converted.coroutine, "_dd_ai_guard_mcp")
    finally:
        langchain_patch()
    converted = adapter_tools.convert_mcp_tool_to_langchain_tool(FakeSession(), SEARCH, server_name="docs")
    assert hasattr(converted.coroutine, "_dd_ai_guard_mcp")


def _mock_session_calls(session: Any) -> None:
    session.list_tools = AsyncMock(return_value=ListToolsResult(tools=[SEARCH]))
    session.call_tool = AsyncMock(return_value=CallToolResult(content=[TextContent(type="text", text="found")]))


@contextlib.asynccontextmanager
async def _remote_transport_session():
    """ClientSession on the streams of the real streamable HTTP transport, which never connects: calls are mocked."""
    from mcp import ClientSession
    from mcp.client import streamable_http

    transport = getattr(streamable_http, "streamable_http_client", None) or streamable_http.streamablehttp_client
    async with transport(REMOTE_URL) as streams:
        session = ClientSession(streams[0], streams[1])
        _mock_session_calls(session)
        yield session


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_session_of_a_stdio_transport_reports_its_command(mock_execute_request, langchain):
    """The adapter README quickstart: load_mcp_tools(session) on a stdio_client session, with a real server."""
    from mcp import ClientSession
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    params = StdioServerParameters(command=sys.executable, args=[ECHO_SERVER], env={"MCP_TOKEN": "env-secret"})
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            (echo,) = await _load(session)
            assert "hi" in str(await echo.ainvoke({"text": "hi"}))

    (request,) = evaluate_requests(mock_execute_request)
    # Only the program name of the interpreter path and the file name of the script are reported.
    assert request["mcp_servers"] == [
        {
            "id": SERVER_ID,
            "managed_by": "client",
            "transport": "stdio",
            "tools": {"echo": "echo"},
            "command": stdio_program(sys.executable),
            "args": ["mcp_echo_server.py"],
        }
    ]
    (tool_call,) = request["messages"][0]["tool_calls"]
    assert tool_call["mcp"] == {"server_id": SERVER_ID}
    _assert_no_secrets(request)
    assert os.path.dirname(ECHO_SERVER) not in json.dumps(request)


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_session_of_a_remote_transport_reports_its_url_and_the_server_name(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    from ddtrace.aiguard.integrations._mcp import client_session_server

    async with _remote_transport_session() as session:
        (search,) = await _load(session, server_name="docs")
        await search.ainvoke({"query": "aiguard"})
        # The name goes on a copy: the entry recorded on the stream is shared by every load of the session.
        assert "name" not in client_session_server(session)

    (request,) = evaluate_requests(mock_execute_request)
    assert request["mcp_servers"] == [
        {
            "id": SERVER_ID,
            "managed_by": "client",
            "transport": "streamable_http",
            "tools": {"search": "search"},
            "name": "docs",
            "url": REMOTE_SENT_URL,
        }
    ]
    _assert_no_secrets(request)


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_session_of_a_remote_transport_with_a_blank_server_name_has_no_name(mock_execute_request, langchain):
    """The backend trims names, so a blank server name names nothing."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    async with _remote_transport_session() as session:
        (search,) = await _load(session, server_name=" ")
        await search.ainvoke({"query": "aiguard"})

    (request,) = evaluate_requests(mock_execute_request)
    (server,) = request["mcp_servers"]
    assert server["url"] == REMOTE_SENT_URL
    assert "name" not in server


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_session_of_a_multi_server_client_is_checked_before_the_call(mock_execute_request, langchain, decision):
    """The pattern the adapter recommends, load_mcp_tools on client.session(name): its transport gives the URL."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    mock_execute_request.return_value = mock_evaluate_response(decision)
    client = MultiServerMCPClient({"docs": _remote_connection()})
    async with client.session("docs", auto_initialize=False) as session:
        _mock_session_calls(session)
        (search,) = await _load(session)
        with pytest.raises(AIGuardAbortError):
            await search.ainvoke({"query": "drop tables"})

    session.call_tool.assert_not_called()
    (request,) = evaluate_requests(mock_execute_request)
    assert request["mcp_servers"] == [
        {
            "id": SERVER_ID,
            "managed_by": "client",
            "transport": "streamable_http",
            "tools": {"search": "search"},
            "url": REMOTE_SENT_URL,
        }
    ]
    _assert_no_secrets(request)


@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(DD_AI_GUARD_ENABLED="true", DD_API_KEY="test-api-key", DD_APP_KEY="test-application-key"),
)
def test_converter_wrapped_when_its_module_is_the_first_langchain_import():
    """The adapter README order: importing langchain_mcp_adapters.tools patches LangChain while it is half-imported."""
    import sys

    assert "langchain_core" not in sys.modules

    from langchain_mcp_adapters import tools

    assert "langchain_core" in sys.modules
    assert hasattr(tools.convert_mcp_tool_to_langchain_tool, "__wrapped__")
