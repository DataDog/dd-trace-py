"""AI Guard evaluation of the MCP tools that the beta langchain.mcp namespace converts from fastmcp clients."""

import contextlib
import json
import sys
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest


pytest.importorskip("fastmcp")
pytest.importorskip("langchain.mcp")

from fastmcp import Client  # noqa: E402
from fastmcp import FastMCP  # noqa: E402
from fastmcp.client.group import ClientGroup  # noqa: E402
from fastmcp.client.transports import ClientTransport  # noqa: E402
from fastmcp.client.transports import FastMCPTransport  # noqa: E402
from fastmcp.client.transports import MCPConfigTransport  # noqa: E402
from fastmcp.client.transports import NpxStdioTransport  # noqa: E402
from fastmcp.client.transports import SSETransport  # noqa: E402
from fastmcp.client.transports import StdioTransport  # noqa: E402
from fastmcp.client.transports import StreamableHttpTransport  # noqa: E402
from fastmcp.client.transports import UvxStdioTransport  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402
from langchain.mcp import MCPAdapter  # noqa: E402
from langchain.mcp import as_langchain_tool  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration  # noqa: E402
from langchain_core.outputs import ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from mcp.types import Tool as MCPTool  # noqa: E402

from ddtrace.aiguard import AIGuardAbortError  # noqa: E402
from ddtrace.aiguard._constants import AI_GUARD  # noqa: E402
from ddtrace.aiguard.integrations._mcp import stdio_program  # noqa: E402
from tests.aiguard.langchain._agent_helpers import add  # noqa: E402
from tests.aiguard.langchain._agent_helpers import evaluate_requests  # noqa: E402
from tests.aiguard.langchain._agent_helpers import mcp_requests  # noqa: E402
from tests.aiguard.langchain._agent_helpers import rewriting_agent  # noqa: E402
from tests.aiguard.langchain._agent_helpers import scripted_agent  # noqa: E402
from tests.aiguard.langchain._agent_helpers import tool_call_reply  # noqa: E402
from tests.aiguard.langchain._fastmcp_subprocess import ENTRY_POINTS  # noqa: E402
from tests.aiguard.langchain._fastmcp_subprocess import EXECUTE_REQUEST  # noqa: E402
from tests.aiguard.langchain._fastmcp_subprocess import convert_tools  # noqa: E402
from tests.aiguard.langchain._fastmcp_subprocess import search_server  # noqa: E402
from tests.aiguard.utils import mock_evaluate_response  # noqa: E402
from tests.aiguard.utils import override_ai_guard_config  # noqa: E402


# The endpoint that tests/aiguard/langchain/conftest.py configures.
EVALUATE_URL = "https://api.example.com/ai-guard/evaluate"
REMOTE_URL = "https://url-user:url-pass@MCP.example.com:8443/mcp/path?token=qs-secret#frag-secret"
SSE_URL = "https://url-user:url-pass@MCP.example.com:8443/sse?token=qs-secret#frag-secret"
# The reported URLs: WHATWG host and path, without userinfo, query or fragment.
REMOTE_SENT_URL = "https://mcp.example.com:8443/mcp/path"
SSE_SENT_URL = "https://mcp.example.com:8443/sse"
# Each MCP tool call is evaluated with its own server, the only one of its request.
SERVER_ID = "mcp_1"
SECRETS = (
    "url-user",
    "url-pass",
    "qs-secret",
    "frag-secret",
    "hdr-secret",
    "auth-secret",
    "env-secret",
    "cwd-secret",
    "arg-secret",
    "client-name-secret",
    # The handshake serverInfo: name and version of the server, which the application does not configure.
    "handshake-",
    "version-secret",
)
SEARCH = MCPTool(
    name="search",
    description="Search the docs.",
    input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
)
SUBPROCESS_ENV = {
    "DD_AI_GUARD_ENABLED": "true",
    "DD_API_KEY": "0" * 32,
    "DD_APP_KEY": "0" * 40,
    "DD_TRACE_AGENT_URL": "http://127.0.0.1:9",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
    "DD_REMOTE_CONFIGURATION_ENABLED": "false",
}


@pytest.fixture(autouse=True)
def no_connection_checks():
    """These tests cover the tool-call checks; test_langchain_fastmcp_connections.py covers the connection checks."""
    with patch("ddtrace.aiguard.integrations._langchain._check_mcp_connections", new=AsyncMock()):
        yield


def _entry(transport: str, tools: dict[str, str], **fields: Any) -> dict[str, Any]:
    return {"id": SERVER_ID, "managed_by": "client", "transport": transport, "tools": tools, **fields}


SERVERS = {
    "streamable_http": _entry("streamable_http", {"search": "search"}, url=REMOTE_SENT_URL),
    "sse": _entry("sse", {"search": "search"}, url=SSE_SENT_URL),
    "stdio": _entry("stdio", {"search": "search"}, command="npx", args=["@scope/pkg"]),
}
# The members of _group: alpha runs in process, beta is reached over streamable HTTP.
ALPHA_SERVER = _entry("in_process", {"alpha_search": "search"}, name="alpha")
BETA_SERVER = _entry("streamable_http", {"beta_search": "search"}, name="beta", url=REMOTE_SENT_URL)


def _routed(transport: Any, server: FastMCP) -> Any:
    """Connect a remote or stdio transport to an in-process server: no network or subprocess, same transport type."""
    transport.connect_session = FastMCPTransport(server).connect_session
    return transport


def _transport(kind: str, server: FastMCP) -> Any:
    if kind == "streamable_http":
        return _routed(StreamableHttpTransport(REMOTE_URL, headers={"Authorization": "Bearer hdr-secret"}), server)
    if kind == "sse":
        return _routed(SSETransport(SSE_URL, headers={"Authorization": "Bearer hdr-secret"}), server)
    stdio = StdioTransport(
        command="/opt/node/bin/npx",
        args=["-y", "@scope/pkg", "/home/u/arg-secret", "--token=arg-secret"],
        env={"TOKEN": "env-secret"},
        cwd="/home/u/cwd-secret",
    )
    return _routed(stdio, server)


def _http_client(name: str, runs: list[Any]) -> Client:
    return Client(_transport("streamable_http", search_server(name, runs)))


def _group(runs: list[Any]) -> ClientGroup:
    return ClientGroup({"alpha": Client(search_server("alpha", runs)), "beta": _http_client("beta", runs)})


def _text(content: Any) -> str:
    return "".join(block["text"] for block in content if block.get("type") == "text")


def _without_ids(content: Any) -> Any:
    """The content blocks of a tool result without the random IDs that langchain gives them."""
    return [{key: value for key, value in block.items() if key != "id"} for block in content]


def _ai_guard_spans(test_spans) -> list[Any]:
    return [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]


def _assert_no_secrets(payload: Any) -> None:
    text = json.dumps(payload, default=str)
    for secret in SECRETS:
        assert secret not in text, secret


@contextlib.contextmanager
def _mcp_calls_recorded(calls: list[str]):
    """Record the MCP requests of both call paths of a langchain.mcp tool: call_tool and the elicitation loop."""
    from mcp.client.session import ClientSession

    tools_module = sys.modules["langchain.mcp.tools"]

    def recorder(label: str, original: Any) -> Any:
        async def recorded(*args: Any, **kwargs: Any) -> Any:
            calls.append(label)
            return await original(*args, **kwargs)

        return recorded

    with contextlib.ExitStack() as stack:
        for owner, attribute in (
            (ClientGroup, "call_tool"),
            (Client, "call_tool"),
            (ClientSession, "call_tool"),
            (tools_module, "_call_tool_with_interrupts"),
        ):
            label = f"{getattr(owner, '__name__', '')}.{attribute}"
            stack.enter_context(patch.object(owner, attribute, recorder(label, getattr(owner, attribute))))
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["streamable_http", "sse", "stdio"])
@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
@patch(EXECUTE_REQUEST)
async def test_direct_call_reports_the_server(mock_execute_request, langchain, entry_point, kind):
    """A call outside ToolNode is evaluated alone, with the server of its transport and none of its credentials."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools(entry_point, Client(_transport(kind, search_server("alpha", runs))))

    assert _text(await search.ainvoke({"query": "aiguard"})) == "alpha:aiguard"

    assert runs == [("alpha", "aiguard")]
    assert mock_execute_request.call_count == 1
    request = evaluate_requests(mock_execute_request)[0]
    assert request["mcp_servers"] == [SERVERS[kind]]
    (message,) = request["messages"]
    assert message["role"] == "assistant"
    (tool_call,) = message["tool_calls"]
    assert tool_call["id"].startswith("dd_mcp_")
    assert tool_call["function"] == {"name": "search", "arguments": '{"query": "aiguard"}'}
    assert tool_call["mcp"] == {"server_id": SERVER_ID}
    _assert_no_secrets(request)


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_ordinary_tool_has_no_mcp(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    agent = scripted_agent([search, add], [tool_call_reply("add", {"a": 1, "b": 2}), AIMessage(content="3")])

    await agent.ainvoke({"messages": [HumanMessage(content="add")]})

    assert runs == []
    assert mock_execute_request.call_count > 0
    assert mcp_requests(mock_execute_request) == []
    for request in evaluate_requests(mock_execute_request):
        for message in request["messages"]:
            assert all("mcp" not in call for call in message.get("tool_calls") or ())


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["plain", "elicitation"])
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch(EXECUTE_REQUEST)
async def test_direct_call_block_prevents_the_mcp_request(mock_execute_request, langchain, decision, path):
    """A block raises before the MCP request on both call paths, despite the tool's error handling."""
    mock_execute_request.return_value = mock_evaluate_response(decision)
    runs: list[Any] = []
    # MCPAdapter arms its clients for elicitation; a tool converted by as_langchain_tool alone calls call_tool.
    tools = await convert_tools("adapter" if path == "elicitation" else "langchain.mcp", _group(runs))
    calls: list[str] = []

    with _mcp_calls_recorded(calls):
        for mcp_tool in tools:
            with pytest.raises(AIGuardAbortError):
                await mcp_tool.ainvoke({"query": "drop tables"})

    assert runs == []
    assert calls == []
    assert mock_execute_request.call_count == len(tools) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["plain", "elicitation"])
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch(EXECUTE_REQUEST)
async def test_direct_call_decision_without_blocking_executes(mock_execute_request, langchain, decision, path):
    mock_execute_request.return_value = mock_evaluate_response(decision, block=False)
    runs: list[Any] = []
    tools = await convert_tools("adapter" if path == "elicitation" else "langchain.mcp", _group(runs))
    calls: list[str] = []

    with _mcp_calls_recorded(calls):
        results = [_text(await mcp_tool.ainvoke({"query": "aiguard"})) for mcp_tool in tools]

    assert results == ["alpha:aiguard", "beta:aiguard"]
    assert runs == [("alpha", "aiguard"), ("beta", "aiguard")]
    assert mock_execute_request.call_count == 2
    # Each call took the path of its parameter.
    expected = "langchain.mcp.tools._call_tool_with_interrupts" if path == "elicitation" else "ClientGroup.call_tool"
    assert calls.count(expected) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch(EXECUTE_REQUEST)
async def test_create_agent_block_prevents_the_mcp_request(mock_execute_request, langchain, decision):
    def evaluate(*args: Any, **kwargs: Any):
        return mock_evaluate_response(decision if args[1]["data"]["attributes"].get("mcp_servers") else "ALLOW")

    mock_execute_request.side_effect = evaluate
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    agent = scripted_agent([search], [tool_call_reply("search", {"query": "drop"}), AIMessage(content="done")])
    calls: list[str] = []

    with _mcp_calls_recorded(calls):
        with pytest.raises(AIGuardAbortError):
            await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == []
    assert calls == []
    assert len(mcp_requests(mock_execute_request)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["ainvoke", "astream"])
@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
@patch(EXECUTE_REQUEST)
async def test_create_agent_mcp_call_gets_one_mcp_aware_check(mock_execute_request, langchain, entry_point, stream):
    """ToolNode evaluates the MCP call with the conversation and its server; the tool adds no second check."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools(entry_point, _http_client("alpha", runs))
    agent = scripted_agent([search, add], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])
    inputs = {"messages": [HumanMessage(content="look it up")]}

    if stream:
        async for _ in agent.astream(inputs):
            pass
    else:
        await agent.ainvoke(inputs)

    assert runs == [("alpha", "aiguard")]
    # prompt, model response (no MCP metadata), ToolNode MCP check, tool result, final answer
    assert mock_execute_request.call_count == 5
    (request,) = mcp_requests(mock_execute_request)
    assert request["messages"][0] == {"role": "user", "content": "look it up"}
    tool_call = request["messages"][-1]["tool_calls"][0]
    assert tool_call["id"] == "call_1"
    assert tool_call["mcp"] == {"server_id": SERVER_ID}
    assert request["mcp_servers"] == [SERVERS["streamable_http"]]
    _assert_no_secrets(request)


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_create_agent_in_process_member_gets_one_mcp_aware_check(mock_execute_request, langchain):
    """The copy of the arguments for an in-process server still matches ToolNode's check, so none is added."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    tools = {mcp_tool.name: mcp_tool for mcp_tool in await convert_tools("adapter", _group(runs))}
    reply = tool_call_reply("alpha_search", {"query": "aiguard"})
    agent = scripted_agent([tools["alpha_search"]], [reply, AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == [("alpha", "aiguard")]
    assert mock_execute_request.call_count == 5
    (request,) = mcp_requests(mock_execute_request)
    assert request["messages"][-1]["tool_calls"][0]["id"] == "call_1"
    assert request["mcp_servers"] == [ALPHA_SERVER]


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_create_agent_arguments_rewritten_by_middleware_are_checked_again(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    agent = rewriting_agent(
        [search], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")], {"query": "rewritten"}
    )

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == [("alpha", "rewritten")]
    toolnode_check, tool_check = mcp_requests(mock_execute_request)
    assert toolnode_check["messages"][-1]["tool_calls"][0]["function"]["arguments"] == '{"query": "aiguard"}'
    assert tool_check["messages"][-1]["tool_calls"][0]["function"]["arguments"] == '{"query": "rewritten"}'


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_create_agent_block_of_rewritten_arguments_prevents_the_mcp_request(mock_execute_request, langchain):
    def evaluate(*args: Any, **kwargs: Any):
        return mock_evaluate_response("DENY" if "rewritten" in json.dumps(args[1]) else "ALLOW")

    mock_execute_request.side_effect = evaluate
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    agent = rewriting_agent(
        [search], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")], {"query": "rewritten"}
    )
    calls: list[str] = []

    with _mcp_calls_recorded(calls):
        with pytest.raises(AIGuardAbortError):
            await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == []
    assert calls == []


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_create_agent_copied_mcp_tool_gets_one_mcp_aware_check(mock_execute_request, langchain):
    """A copy shares the guarded coroutine, so ToolNode's check still exempts it from the in-tool check."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    agent = scripted_agent(
        [search.model_copy()], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")]
    )

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == [("alpha", "aiguard")]
    assert mock_execute_request.call_count == 5
    (request,) = mcp_requests(mock_execute_request)
    assert request["messages"][-1]["tool_calls"][0]["id"] == "call_1"


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_create_agent_parallel_mcp_calls_each_get_one_check(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    reply = AIMessage(
        content="",
        tool_calls=[
            {"name": "search", "args": {"query": "a"}, "id": "call_a"},
            {"name": "search", "args": {"query": "b"}, "id": "call_b"},
        ],
    )
    agent = scripted_agent([search], [reply, AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look both up")]})

    assert sorted(runs) == [("alpha", "a"), ("alpha", "b")]
    checked = sorted(
        (call["id"], call["function"]["arguments"])
        for call in (request["messages"][-1]["tool_calls"][0] for request in mcp_requests(mock_execute_request))
    )
    assert checked == [("call_a", '{"query": "a"}'), ("call_b", '{"query": "b"}')]


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_wrapper_tool_named_like_the_mcp_tool_keeps_the_inner_check(mock_execute_request, langchain):
    """ToolNode running a non-MCP tool of the same name does not exempt the MCP call it makes."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (mcp_search,) = await convert_tools("adapter", _http_client("alpha", runs))

    @tool("search")
    async def wrapper(query: str) -> str:
        """Search the docs through MCP."""
        return str(await mcp_search.ainvoke({"query": query}))

    agent = scripted_agent([wrapper], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == [("alpha", "aiguard")]
    (request,) = mcp_requests(mock_execute_request)
    (message,) = request["messages"]
    assert message["tool_calls"][0]["mcp"] == {"server_id": SERVER_ID}


@pytest.mark.asyncio
@patch("langchain_openai.chat_models.ChatOpenAI._agenerate", autospec=True)
@patch(EXECUTE_REQUEST)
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
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    executor = AgentExecutor(agent=create_openai_functions_agent(llm, [search], prompt), tools=[search])
    executor.agent.stream_runnable = False

    await executor.ainvoke({"input": "look it up"})

    assert runs == [("alpha", "aiguard")]
    (request,) = mcp_requests(mock_execute_request)
    (message,) = request["messages"]
    assert message["tool_calls"][0]["id"] != ""
    assert message["tool_calls"][0]["mcp"] == {"server_id": SERVER_ID}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["adapter", "langchain.mcp"])
@patch(EXECUTE_REQUEST)
async def test_group_members_with_the_same_tool_stay_distinct(mock_execute_request, langchain, entry_point):
    """Each ClientGroup member reports its key as the name, its own transport and the tool's upstream name."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    tools = {mcp_tool.name: mcp_tool for mcp_tool in await convert_tools(entry_point, _group(runs))}

    await tools["alpha_search"].ainvoke({"query": "a"})
    await tools["beta_search"].ainvoke({"query": "b"})

    assert runs == [("alpha", "a"), ("beta", "b")]
    alpha, beta = evaluate_requests(mock_execute_request)
    assert alpha["mcp_servers"] == [ALPHA_SERVER]
    assert beta["mcp_servers"] == [BETA_SERVER]
    calls = [request["messages"][-1]["tool_calls"][0] for request in (alpha, beta)]
    assert [call["function"]["name"] for call in calls] == ["alpha_search", "beta_search"]
    assert [call["mcp"] for call in calls] == [{"server_id": SERVER_ID}] * 2


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_separate_clients_with_the_same_tool_stay_distinct(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    alpha_transport = _routed(StreamableHttpTransport("https://alpha.example.com/mcp"), search_server("alpha", runs))
    beta_transport = _routed(SSETransport("https://beta.example.com/sse"), search_server("beta", runs))
    (alpha,) = await convert_tools("adapter", Client(alpha_transport))
    (beta,) = await convert_tools("langchain.mcp", Client(beta_transport))
    assert alpha.name == beta.name == "search"

    await alpha.ainvoke({"query": "a"})
    await beta.ainvoke({"query": "b"})

    assert runs == [("alpha", "a"), ("beta", "b")]
    first, second = (request["mcp_servers"] for request in evaluate_requests(mock_execute_request))
    assert first == [_entry("streamable_http", {"search": "search"}, url="https://alpha.example.com/mcp")]
    assert second == [_entry("sse", {"search": "search"}, url="https://beta.example.com/sse")]


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_direct_call_of_a_renamed_tool_reports_the_new_name(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools("adapter", _http_client("alpha", runs))
    search.name = "docs_search"

    await search.ainvoke({"query": "aiguard"})

    assert runs == [("alpha", "aiguard")]
    request = evaluate_requests(mock_execute_request)[0]
    assert request["messages"][0]["tool_calls"][0]["function"]["name"] == "docs_search"
    assert request["mcp_servers"][0]["tools"] == {"docs_search": "search"}


def _target(case: str, tmp_path: Any) -> Any:
    """An MCPAdapter target of each kind; test_transport_entries routes its client to an in-process server."""
    if case == "url":
        return REMOTE_URL
    if case == "sse_url":
        return "https://mcp.example.com/sse"
    if case in ("python_script", "node_script"):
        script = tmp_path / ("server.py" if case == "python_script" else "server.js")
        script.write_text("")
        return script
    if case == "uvx":
        return UvxStdioTransport("mcp-server-fetch", tool_args=["--token", "arg-secret"])
    if case == "python_module":
        return StdioTransport(command="python3", args=["-m", "mcp_server_time", "--token", "arg-secret"])
    with patch("shutil.which", return_value="/usr/bin/npx"):
        return NpxStdioTransport("@scope/pkg", args=["--token", "arg-secret"], use_package_lock=case == "npx")


TRANSPORT_ENTRIES = [
    ("url", {"transport": "streamable_http", "url": REMOTE_SENT_URL}),
    ("sse_url", {"transport": "sse", "url": "https://mcp.example.com/sse"}),
    # A script reports its file name, never its folder, which can hold the user name.
    ("python_script", {"transport": "stdio", "command": stdio_program(sys.executable), "args": ["server.py"]}),
    ("node_script", {"transport": "stdio", "command": "node", "args": ["server.js"]}),
    ("uvx", {"transport": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]}),
    ("python_module", {"transport": "stdio", "command": "python3", "args": ["-m", "mcp_server_time"]}),
    # NpxStdioTransport adds --prefer-offline before the package by default, so no package is sent.
    ("npx", {"transport": "stdio", "command": "npx"}),
    ("npx_without_package_lock", {"transport": "stdio", "command": "npx", "args": ["@scope/pkg"]}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected", TRANSPORT_ENTRIES, ids=[case for case, _ in TRANSPORT_ENTRIES])
@patch(EXECUTE_REQUEST)
async def test_transport_entries(mock_execute_request, langchain, tmp_path, case, expected):
    mock_execute_request.return_value = mock_evaluate_response("DENY")
    runs: list[Any] = []
    client = MCPAdapter(_target(case, tmp_path)).client
    # A call that is not blocked reaches this server, never a subprocess or the network.
    _routed(client.transport, search_server("alpha", runs))
    search = await as_langchain_tool(SEARCH, client)

    with pytest.raises(AIGuardAbortError):
        await search.ainvoke({"query": "aiguard"})

    assert runs == []
    (request,) = evaluate_requests(mock_execute_request)
    assert request["mcp_servers"] == [_entry(tools={"search": "search"}, **expected)]
    _assert_no_secrets(request)
    assert str(tmp_path) not in json.dumps(request)


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_secrets_never_reach_ai_guard(mock_execute_request, langchain, test_spans):
    """Headers, auth, env, cwd, unsafe args, URL secrets, the Client name and the serverInfo are never sent."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    http = Client(
        _transport("streamable_http", search_server("alpha", runs)), name="client-name-secret", auth="auth-secret"
    )
    sse = Client(_transport("sse", search_server("beta", runs)), name="client-name-secret")
    stdio = Client(_transport("stdio", search_server("gamma", runs)), name="client-name-secret")
    group = ClientGroup({"delta": Client(search_server("delta", runs), name="client-name-secret")})
    tools = []
    for client in (http, sse, stdio, group):
        tools.extend(await convert_tools("adapter", client))

    for mcp_tool in tools:
        await mcp_tool.ainvoke({"query": "aiguard"})

    assert len(runs) == len(tools) == 4
    requests = evaluate_requests(mock_execute_request)
    assert len(requests) == 4
    assert all(request["mcp_servers"] for request in requests)
    structs = [span._get_struct_tag(AI_GUARD.TAG) for span in _ai_guard_spans(test_spans)]
    assert len(structs) == 4
    for payload in requests + structs:
        _assert_no_secrets(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
@patch(EXECUTE_REQUEST)
async def test_single_in_process_client_is_an_ordinary_tool(mock_execute_request, langchain, entry_point):
    """Nothing tells a lone in-process server apart, so its tool stays ordinary; agents still check its calls."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    (search,) = await convert_tools(entry_point, Client(search_server("alpha", runs)))

    assert not hasattr(search.coroutine, "_dd_ai_guard_mcp")
    assert _text(await search.ainvoke({"query": "aiguard"})) == "alpha:aiguard"

    assert runs == [("alpha", "aiguard")]
    assert mock_execute_request.call_count == 0


ONE_SERVER_CONFIGS = [
    (
        "url",
        {"url": REMOTE_URL, "headers": {"Authorization": "Bearer hdr-secret"}},
        {"transport": "streamable_http", "url": REMOTE_SENT_URL},
    ),
    (
        "stdio",
        {"command": "uvx", "args": ["mcp-server-fetch", "--token", "arg-secret"], "env": {"TOKEN": "env-secret"}},
        {"transport": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]},
    ),
    # fastmcp runs an entry with tools or tag filters through an in-process proxy; the entry names the server.
    (
        "filtered",
        {"url": REMOTE_URL, "headers": {"Authorization": "Bearer hdr-secret"}, "include_tags": ["docs"]},
        {"transport": "streamable_http", "url": REMOTE_SENT_URL},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case, config, expected", ONE_SERVER_CONFIGS, ids=[case for case, _, _ in ONE_SERVER_CONFIGS])
@patch(EXECUTE_REQUEST)
async def test_one_server_mcp_config_reports_its_server(mock_execute_request, langchain, case, config, expected):
    """A one-server MCP configuration connects through the transport of that server, named by its key."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    client = MCPAdapter({"mcpServers": {"docs": config}}).client
    assert isinstance(client.transport, MCPConfigTransport)
    # The configured server is reached in process: no network or subprocess.
    _routed(client.transport.transport, search_server("alpha", runs))
    search = await as_langchain_tool(SEARCH, client)

    assert _text(await search.ainvoke({"query": "aiguard"})) == "alpha:aiguard"

    assert runs == [("alpha", "aiguard")]
    (request,) = evaluate_requests(mock_execute_request)
    assert request["mcp_servers"] == [_entry(tools={"search": "search"}, name="docs", **expected)]
    _assert_no_secrets(request)


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_multi_server_mcp_config_is_an_ordinary_tool(mock_execute_request, langchain):
    """A configuration with several servers connects through an in-process fastmcp router; its tools stay ordinary."""
    servers = {"docs": {"url": "https://docs.example.com/mcp"}, "wiki": {"url": "https://wiki.example.com/mcp"}}
    client = MCPAdapter({"mcpServers": servers}).client
    assert isinstance(client.transport, MCPConfigTransport)

    # The tool is never called: the router would connect to every configured server.
    search = await as_langchain_tool(SEARCH, client)

    assert not hasattr(search.coroutine, "_dd_ai_guard_mcp")
    assert mock_execute_request.call_count == 0


class _UnknownTransport(ClientTransport):
    """A transport of no kind that AI Guard knows, connected to an in-process server."""

    def __init__(self, server: FastMCP) -> None:
        self._in_process = FastMCPTransport(server)

    def connect_session(self, **session_kwargs: Any) -> Any:
        return self._in_process.connect_session(**session_kwargs)


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_meta_struct_holds_the_mcp_servers(mock_execute_request, langchain, test_spans):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    tools = {mcp_tool.name: mcp_tool for mcp_tool in await convert_tools("adapter", _group([]))}

    await tools["beta_search"].ainvoke({"query": "b"})

    (request,) = evaluate_requests(mock_execute_request)
    (span,) = _ai_guard_spans(test_spans)
    struct = span._get_struct_tag(AI_GUARD.TAG)
    assert struct["messages"] == request["messages"]
    assert struct["mcp_servers"] == request["mcp_servers"] == [BETA_SERVER]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
@patch(EXECUTE_REQUEST)
async def test_connect_list_and_convert_make_no_request(mock_execute_request, langchain, entry_point):
    """Only tool calls are evaluated; listing and converting send nothing to AI Guard."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    tools = await convert_tools(entry_point, _group([]))

    assert mock_execute_request.call_count == 0
    for mcp_tool in tools:
        await mcp_tool.ainvoke({"query": "q"})

    assert mock_execute_request.call_count == len(tools) == 2
    assert {call[0][0] for call in mock_execute_request.call_args_list} == {EVALUATE_URL}


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_mcp_disabled_leaves_tools_untouched(mock_execute_request, langchain):
    runs: list[Any] = []
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        tools = await convert_tools("adapter", _group(runs))
        assert not any(hasattr(mcp_tool.coroutine, "_dd_ai_guard_mcp") for mcp_tool in tools)
        for mcp_tool in tools:
            await mcp_tool.ainvoke({"query": "q"})

    assert mock_execute_request.call_count == 0
    assert runs == [("alpha", "q"), ("beta", "q")]


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_create_agent_mcp_disabled(mock_execute_request, langchain):
    """With MCP off, ToolNode does not re-check the call that the response check evaluated."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        (search,) = await convert_tools("adapter", _http_client("alpha", runs))
        agent = scripted_agent([search], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])
        await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    assert runs == [("alpha", "aiguard")]
    assert mcp_requests(mock_execute_request) == []
    # prompt, response with the tool call, tool result, final answer
    assert mock_execute_request.call_count == 4


@pytest.mark.asyncio
async def test_converter_is_wrapped_once_in_place(langchain):
    """Wrapped once at AI Guard start and left wrapped by the LangChain unpatch, which only stops the tagging."""
    from ddtrace.contrib.internal.langchain.patch import patch as langchain_patch
    from ddtrace.contrib.internal.langchain.patch import unpatch as langchain_unpatch
    from ddtrace.internal import wrapping

    function = sys.modules["langchain.mcp.tools"].as_langchain_tool
    # One function object behind every binding, wrapped in place.
    assert sys.modules["langchain.mcp"].as_langchain_tool is function
    assert sys.modules["langchain.mcp.adapter"].as_langchain_tool is function
    assert wrapping.is_wrapped(function)

    langchain_unpatch()
    try:
        assert wrapping.is_wrapped(function)
        (unguarded,) = await convert_tools("adapter", _http_client("alpha", []))
    finally:
        langchain_patch()
    (search,) = await convert_tools("adapter", _http_client("alpha", []))

    assert not hasattr(unguarded.coroutine, "_dd_ai_guard_mcp")
    assert search.coroutine._dd_ai_guard_mcp[1] == "search"


@pytest.mark.subprocess(
    ddtrace_run=True,
    parametrize={"IMPORT_FIRST": ["langchain_core", "langchain.mcp", "langchain.mcp.tools"]},
    env=SUBPROCESS_ENV,
    err=None,
)
def test_import_order_guards_each_tool_once():
    import importlib
    import os

    importlib.import_module(os.environ["IMPORT_FIRST"])

    from tests.aiguard.langchain._fastmcp_subprocess import check_each_binding_guards_once

    check_each_binding_guards_once()


@pytest.mark.subprocess(env=SUBPROCESS_ENV, err=None)
def test_late_patch_guards_each_tool_once():
    import langchain.mcp.tools  # noqa: F401

    import ddtrace
    from ddtrace.aiguard._initialization import load_ai_guard

    # The application imported langchain.mcp before it enabled AI Guard and the LangChain integration.
    load_ai_guard()
    ddtrace.patch(langchain=True)

    from tests.aiguard.langchain._fastmcp_subprocess import check_each_binding_guards_once

    check_each_binding_guards_once()


@pytest.mark.subprocess(ddtrace_run=True, env=SUBPROCESS_ENV, err=None)
def test_patch_without_langchain_mcp_imports_nothing():
    import sys
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        import langchain.agents  # noqa: F401
        import langchain_core

    from ddtrace.aiguard.integrations import _langchain
    from ddtrace.internal import wrapping
    from ddtrace.internal.module import ModuleWatchdog

    assert getattr(langchain_core, "_datadog_patch", False)
    hooks = ModuleWatchdog._instance._hook_map.get("langchain.mcp.tools", ())
    assert any(getattr(hook, "func", None) is _langchain._wrap_fastmcp_converter for hook in hooks)
    loaded = sorted(name for name in sys.modules if name.startswith(("langchain.mcp", "fastmcp")))
    assert loaded == [], loaded
    beta_warnings = [str(w.message) for w in caught if w.category.__name__ == "LangChainBetaWarning"]
    assert beta_warnings == [], beta_warnings

    # Control: the application's own import of langchain.mcp gets the converter wrapped.
    import langchain.mcp.tools

    assert wrapping.is_wrapped(langchain.mcp.tools.as_langchain_tool)


MEMBER_TRANSPORTS = {
    "in_process": lambda server: server,
    "streamable_http": lambda server: _transport("streamable_http", server),
    "unknown": lambda server: _UnknownTransport(server),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", MEMBER_TRANSPORTS)
@patch(EXECUTE_REQUEST)
async def test_server_gets_the_evaluated_arguments(mock_execute_request, langchain, kind):
    """Each member reports its transport under its key, and is sent a copy of the evaluated arguments.

    Every transport serializes the request after the evaluation, so each one needs the copy.
    """
    received: list[Any] = []
    server = FastMCP("handshake-alpha")

    @server.tool
    def lookup(filters: dict) -> str:
        """Look the filters up."""
        received.append(filters)
        return "found"

    filters = {"scope": "public"}

    def evaluate(*args: Any, **kwargs: Any):
        # The application changes its own argument object while the call is evaluated.
        filters["scope"] = "private"
        return mock_evaluate_response("ALLOW")

    mock_execute_request.side_effect = evaluate
    group = ClientGroup({"alpha": Client(MEMBER_TRANSPORTS[kind](server))})
    (lookup_tool,) = await convert_tools("adapter", group)

    assert _text(await lookup_tool.ainvoke({"filters": filters})) == "found"

    assert filters == {"scope": "private"}
    (request,) = evaluate_requests(mock_execute_request)
    assert request["messages"][0]["tool_calls"][0]["function"]["arguments"] == '{"filters": {"scope": "public"}}'
    assert received == [{"scope": "public"}]
    url = {"url": REMOTE_SENT_URL} if kind == "streamable_http" else {}
    assert request["mcp_servers"] == [_entry(kind, {"alpha_lookup": "lookup"}, name="alpha", **url)]


@pytest.mark.asyncio
@patch(EXECUTE_REQUEST)
async def test_tool_fields_and_results_are_unchanged(mock_execute_request, langchain):
    """A guarded tool keeps the fields, results and error results of the tool that langchain.mcp built."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    runs: list[Any] = []
    server = search_server("alpha", runs)

    @server.tool
    def fail(query: str) -> str:
        """Always fails."""
        raise ToolError(f"cannot search {query}")

    guarded = {
        mcp_tool.name: mcp_tool for mcp_tool in await convert_tools("adapter", Client(_transport("sse", server)))
    }
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        plain = {
            mcp_tool.name: mcp_tool for mcp_tool in await convert_tools("adapter", Client(_transport("sse", server)))
        }

    assert sorted(guarded) == sorted(plain) == ["fail", "search"]
    for name, plain_tool in plain.items():
        assert hasattr(guarded[name].coroutine, "_dd_ai_guard_mcp")
        assert not hasattr(plain_tool.coroutine, "_dd_ai_guard_mcp")
        for field in ("name", "description", "args_schema", "metadata", "response_format", "handle_tool_error"):
            assert getattr(guarded[name], field) == getattr(plain_tool, field), field

    for name in ("search", "fail"):
        call = {"name": name, "args": {"query": "aiguard"}, "id": "call_1", "type": "tool_call"}
        guarded_message = await guarded[name].ainvoke(call)
        plain_message = await plain[name].ainvoke(call)
        assert guarded_message.status == plain_message.status == ("success" if name == "search" else "error")
        assert _without_ids(guarded_message.content) == _without_ids(plain_message.content)
        assert guarded_message.artifact == plain_message.artifact
        assert guarded_message.tool_call_id == plain_message.tool_call_id == "call_1"

    assert runs == [("alpha", "aiguard"), ("alpha", "aiguard")]
    assert len(mcp_requests(mock_execute_request)) == 2


@pytest.mark.asyncio
async def test_converter_wrap_ignores_other_wrappers_and_runs_once():
    """Another ddtrace wrapper does not stop AI Guard's wrap, and a second hook run adds no second layer."""
    import types

    from ddtrace.aiguard.integrations import _langchain
    from ddtrace.internal import wrapping

    async def as_langchain_tool(tool, client):
        return tool

    async def other(f, args, kwargs):
        return await f(*args, **kwargs)

    calls = []

    async def guard(f, args, kwargs):
        calls.append(args)
        return await f(*args, **kwargs)

    module = types.ModuleType("fake_langchain_mcp_tools")
    module.as_langchain_tool = as_langchain_tool
    wrapping.wrap(as_langchain_tool, other)

    _langchain._wrap_fastmcp_converter(guard, module)
    _langchain._wrap_fastmcp_converter(guard, module)

    assert wrapping.is_wrapped_with(as_langchain_tool, guard)
    assert await as_langchain_tool("t", "c") == "t"
    assert calls == [("t", "c")]


def test_mcp_disabled_registers_no_converter_hook():
    """With DD_AI_GUARD_MCP_ENABLED false at start, langchain.mcp.tools gets no import hook and no wrapper."""
    from ddtrace.aiguard.integrations import _langchain
    from ddtrace.internal.module import ModuleWatchdog

    hooks = ModuleWatchdog._instance._hook_map.get("langchain.mcp.tools", ())
    before = len(hooks)
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        _langchain.install_langchain_fastmcp(object())

    assert len(ModuleWatchdog._instance._hook_map.get("langchain.mcp.tools", ())) == before
