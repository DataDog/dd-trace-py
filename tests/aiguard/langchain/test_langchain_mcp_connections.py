"""AI Guard checks of the connections that langchain-mcp-adapters opens to client-managed MCP servers."""

import asyncio
import contextlib
import importlib
import json
import os
import sys
import time
from typing import Any
from unittest.mock import Mock
from unittest.mock import patch

import pytest


pytest.importorskip("langchain_mcp_adapters")

from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from mcp.types import CallToolResult  # noqa: E402
from mcp.types import Implementation  # noqa: E402
from mcp.types import InitializeResult  # noqa: E402
from mcp.types import ListToolsResult  # noqa: E402
from mcp.types import ServerCapabilities  # noqa: E402
from mcp.types import TextContent  # noqa: E402
from mcp.types import Tool as MCPTool  # noqa: E402

from ddtrace.aiguard import AIGuardAbortError  # noqa: E402
from ddtrace.aiguard._constants import AI_GUARD  # noqa: E402
from ddtrace.aiguard.integrations._mcp import stdio_program  # noqa: E402
from tests.aiguard.langchain._agent_helpers import add  # noqa: E402
from tests.aiguard.langchain._agent_helpers import scripted_agent  # noqa: E402
from tests.aiguard.langchain._agent_helpers import tool_call_reply  # noqa: E402
from tests.aiguard.utils import mock_evaluate_policies_response  # noqa: E402
from tests.aiguard.utils import mock_evaluate_response  # noqa: E402
from tests.aiguard.utils import override_ai_guard_config  # noqa: E402


QUERY_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
SEARCH = MCPTool(name="search", description="Search the docs.", inputSchema=QUERY_SCHEMA)
REMOTE_URL = "https://url-user:url-pass@MCP.example.com:8443/mcp/path?token=qs-secret#frag-secret"
# The sent URL: WHATWG host and path, without userinfo, query or fragment.
REMOTE_SENT_URL = "https://mcp.example.com:8443/mcp/path"
SECRETS = ("url-user", "url-pass", "qs-secret", "frag-secret", "hdr-secret", "env-secret", "arg-secret")
# The stdio MCP server of the Anthropic MCP tests, with an echo tool.
ECHO_SERVER = os.path.join(os.path.dirname(os.path.dirname(__file__)), "anthropic", "mcp_echo_server.py")
POLICIES_PATH = "/policies/evaluate"

requires_create_agent = pytest.mark.skipif(
    not hasattr(importlib.import_module("langchain.agents"), "create_agent"),
    reason="create_agent API introduced in langchain 1.0",
)
# The adapter's transport functions, looked up by create_session for every session it opens.
TRANSPORTS = {
    "_create_stdio_session": "stdio",
    "_create_sse_session": "sse",
    "_create_streamable_http_session": "streamable_http",
}


class FakeSession:
    """Stands in for the mcp.ClientSession of a transport: records what reaches the server."""

    def __init__(self, events: list[Any]) -> None:
        self.events = events

    async def initialize(self) -> InitializeResult:
        self.events.append(("initialize",))
        return InitializeResult(
            protocolVersion="2025-06-18",
            capabilities=ServerCapabilities(),
            serverInfo=Implementation(name="docs-server", version="1.0"),
        )

    async def list_tools(self, cursor=None) -> ListToolsResult:
        self.events.append(("list_tools",))
        return ListToolsResult(tools=[SEARCH])

    async def call_tool(self, name, arguments=None, *args, **kwargs) -> CallToolResult:
        self.events.append(("call_tool", name))
        return CallToolResult(content=[TextContent(type="text", text="found")])


@pytest.fixture
def connection_checks(langchain):
    with override_ai_guard_config(dict(_ai_guard_mcp_connections_enabled=True)):
        yield


@pytest.fixture
def events() -> list[Any]:
    """Ordered record of the AI Guard requests and of what each transport would reach."""
    return []


@pytest.fixture
def transports(events):
    """Replace the adapter transports: each opened connection is recorded, and yields a fake session."""
    from langchain_mcp_adapters import sessions

    def fake(transport: str):
        @contextlib.asynccontextmanager
        async def open_session(**params):
            events.append(("connect", transport, params.get("url") or params.get("command")))
            yield FakeSession(events)

        return open_session

    with contextlib.ExitStack() as stack:
        for name, transport in TRANSPORTS.items():
            stack.enter_context(patch.object(sessions, name, fake(transport)))
        yield


@pytest.fixture
def ai_guard(events):
    """AI Guard service mock; set .connect and .tool to the actions of the connection and tool-call checks."""

    class Service:
        connect = "ALLOW"
        tool = "ALLOW"
        connect_blocking = True

        def __call__(self, url: str, payload: dict[str, Any]) -> Any:
            attributes = payload["data"]["attributes"]
            if url.endswith(POLICIES_PATH):
                events.append(("check", attributes["targets"][0]["mcp_server"].get("name")))
                return mock_evaluate_policies_response(self.connect, block=self.connect_blocking)
            events.append(("evaluate",))
            return mock_evaluate_response(self.tool)

    service = Service()
    with patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request", side_effect=service) as execute:
        service.execute = execute
        yield service


def _targets(execute) -> list[dict[str, Any]]:
    """The targets of the policy evaluations, in the order they were sent."""
    return [
        call[0][1]["data"]["attributes"]["targets"][0]
        for call in execute.call_args_list
        if call[0][0].endswith(POLICIES_PATH)
    ]


def _connect_target(**mcp_server: Any) -> dict[str, Any]:
    return {"type": "mcp_server", "mcp_server": {"operation": "connect", "managed_by": "client", **mcp_server}}


def _remote(url: str = REMOTE_URL, transport: str = "streamable_http") -> dict[str, Any]:
    return {"transport": transport, "url": url, "headers": {"Authorization": "Bearer hdr-secret"}}


def _assert_no_secrets(execute) -> None:
    payload = json.dumps([call[0][1] for call in execute.call_args_list])
    for secret in SECRETS:
        assert secret not in payload


def _kinds(events: list[Any]) -> list[str]:
    return [event[0] for event in events]


def _multi_server_client(connections: dict[str, Any], **kwargs: Any) -> Any:
    from langchain_mcp_adapters.client import MultiServerMCPClient

    return MultiServerMCPClient(connections, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport, sent_transport",
    [("streamable_http", "streamable_http"), ("http", "streamable_http"), ("sse", "sse")],
)
async def test_session_checks_its_server_before_connecting(
    connection_checks, transports, ai_guard, events, transport, sent_transport
):
    """The configuration key names the server; the URL keeps no userinfo, query or fragment, and no headers."""
    client = _multi_server_client({"docs": _remote(transport=transport)})

    async with client.session("docs"):
        pass

    assert _kinds(events) == ["check", "connect", "initialize"]
    assert _targets(ai_guard.execute) == [_connect_target(transport=sent_transport, name="docs", url=REMOTE_SENT_URL)]
    _assert_no_secrets(ai_guard.execute)


@pytest.mark.asyncio
async def test_stdio_session_reports_the_program_and_package_only(connection_checks, transports, ai_guard, events):
    connection = {
        "transport": "stdio",
        "command": "/home/someone/.local/bin/npx",
        "args": ["-y", "@acme/docs-mcp", "--token", "arg-secret"],
        "env": {"DOCS_TOKEN": "env-secret"},
    }
    client = _multi_server_client({"docs": connection})

    async with client.session("docs"):
        pass

    assert _kinds(events) == ["check", "connect", "initialize"]
    assert _targets(ai_guard.execute) == [
        _connect_target(transport="stdio", name="docs", command="npx", args=["@acme/docs-mcp"])
    ]
    _assert_no_secrets(ai_guard.execute)
    assert "someone" not in json.dumps(_targets(ai_guard.execute))


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
async def test_block_prevents_the_session_connection(connection_checks, transports, ai_guard, events, decision):
    """No transport opens: no subprocess or network access, no initialization and no discovery."""
    ai_guard.connect = decision
    client = _multi_server_client({"docs": _remote()})

    with pytest.raises(AIGuardAbortError):
        async with client.session("docs"):
            pytest.fail("the session must not start")

    assert _kinds(events) == ["check"]


@pytest.mark.asyncio
@pytest.mark.parametrize("block_setting, service_blocking", [(False, True), (True, False)])
async def test_decision_without_blocking_lets_the_connection_start(
    connection_checks, transports, ai_guard, events, block_setting, service_blocking
):
    """DD_AI_GUARD_BLOCK=false, or a service that does not block, reports the denial without blocking."""
    ai_guard.connect = "DENY"
    ai_guard.connect_blocking = service_blocking
    client = _multi_server_client({"docs": _remote()})

    with override_ai_guard_config(dict(_ai_guard_block=block_setting, _ai_guard_mcp_connections_enabled=True)):
        async with client.session("docs"):
            pass

    assert _kinds(events) == ["check", "connect", "initialize"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "status", "response"])
async def test_failed_check_lets_the_connection_start(connection_checks, transports, events, failure):
    """A timeout or backend error fails open: the connection starts and the evaluation is reported as an error."""

    def execute(url: str, payload: dict[str, Any]) -> Any:
        events.append(("check",))
        if failure == "timeout":
            raise TimeoutError("timed out")
        response = Mock(status=500 if failure == "status" else 200)
        response.get_json.return_value = {} if failure == "status" else {"data": {"attributes": {"results": []}}}
        return response

    client = _multi_server_client({"docs": _remote()})
    with patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request", side_effect=execute):
        async with client.session("docs"):
            pass

    assert _kinds(events) == ["check", "connect", "initialize"]


@pytest.mark.asyncio
async def test_get_tools_checks_each_server_and_each_call(connection_checks, transports, ai_guard, events):
    """Tools of get_tools have no session: listing connects once per server, and each call connects again."""
    client = _multi_server_client(
        {"alpha": _remote("https://alpha.example.com/mcp"), "beta": _remote("https://beta.example.com/sse", "sse")},
        tool_name_prefix=True,
    )

    tools = {tool.name: tool for tool in await client.get_tools()}

    assert sorted(target["mcp_server"]["name"] for target in _targets(ai_guard.execute)) == ["alpha", "beta"]
    assert _kinds(events).count("connect") == 2
    del events[:]
    ai_guard.execute.reset_mock()

    assert "found" in str(await tools["beta_search"].ainvoke({"query": "aiguard"}))

    # The tool call is evaluated first, then the connection that the call opens.
    assert _kinds(events) == ["evaluate", "check", "connect", "initialize", "call_tool"]
    assert _targets(ai_guard.execute) == [
        _connect_target(transport="sse", name="beta", url="https://beta.example.com/sse")
    ]


@pytest.mark.asyncio
async def test_get_tools_block_of_one_server_prevents_its_connection(connection_checks, transports, ai_guard, events):
    """Each server is checked on its own; the block of one raises from get_tools, and that server never connects."""

    def evaluate(url: str, payload: dict[str, Any]) -> Any:
        name = payload["data"]["attributes"]["targets"][0]["mcp_server"]["name"]
        events.append(("check", name))
        return mock_evaluate_policies_response("DENY" if name == "beta" else "ALLOW")

    ai_guard.execute.side_effect = evaluate
    client = _multi_server_client(
        {"alpha": _remote("https://alpha.example.com/mcp"), "beta": _remote("https://beta.example.com/mcp")}
    )

    with pytest.raises(AIGuardAbortError):
        await client.get_tools()
    # get_tools does not wait for the listing of the other server once one fails.
    pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    await asyncio.gather(*pending, return_exceptions=True)

    assert ("connect", "streamable_http", "https://alpha.example.com/mcp") in events
    assert ("connect", "streamable_http", "https://beta.example.com/mcp") not in events


@pytest.mark.asyncio
async def test_block_of_a_tool_call_connection_prevents_it(connection_checks, transports, ai_guard, events):
    client = _multi_server_client({"docs": _remote()})
    (search,) = await client.get_tools()
    del events[:]
    ai_guard.connect = "DENY"

    with pytest.raises(AIGuardAbortError):
        await search.ainvoke({"query": "aiguard"})

    assert _kinds(events) == ["evaluate", "check"]


@pytest.mark.asyncio
async def test_tools_of_a_session_add_no_check(connection_checks, transports, ai_guard, events):
    """The session connected once and was checked once; its tools reuse it without another check."""
    from langchain_mcp_adapters.tools import load_mcp_tools

    client = _multi_server_client({"docs": _remote()})
    async with client.session("docs") as session:
        (search,) = await load_mcp_tools(session, server_name="docs")
        await search.ainvoke({"query": "a"})
        await search.ainvoke({"query": "b"})

    assert _kinds(events).count("check") == 1
    assert _kinds(events).count("connect") == 1
    assert _kinds(events).count("call_tool") == 2


@pytest.mark.asyncio
async def test_direct_load_without_a_session_is_checked(connection_checks, transports, ai_guard, events):
    from langchain_mcp_adapters.tools import load_mcp_tools

    (search,) = await load_mcp_tools(None, connection=_remote(), server_name="docs")

    assert _kinds(events) == ["check", "connect", "initialize", "list_tools"]
    assert _targets(ai_guard.execute) == [
        _connect_target(transport="streamable_http", name="docs", url=REMOTE_SENT_URL)
    ]


@pytest.mark.asyncio
async def test_server_without_identity_is_not_checked(connection_checks, transports, ai_guard, events):
    """With no name and no URL that can be sent safely, there is nothing to check: the connection starts."""
    from langchain_mcp_adapters.tools import load_mcp_tools

    # An IDN host gets no URL.
    await load_mcp_tools(None, connection=_remote("https://xn--bcher-kva.example/mcp"))

    assert _kinds(events) == ["connect", "initialize", "list_tools"]


@pytest.mark.asyncio
async def test_get_server_info_checks_every_server_before_any_connects(connection_checks, transports, ai_guard, events):
    """The block raises AIGuardAbortError, not the RuntimeError that get_server_info makes of a failed server."""
    client = _multi_server_client(
        {"alpha": _remote("https://alpha.example.com/mcp"), "beta": _remote("https://beta.example.com/mcp")}
    )
    if not hasattr(client, "get_server_info"):
        pytest.skip("get_server_info exists from langchain-mcp-adapters 0.3.1")

    info = await client.get_server_info()

    assert set(info) == {"alpha", "beta"}
    assert _kinds(events)[:2] == ["check", "check"]
    assert _kinds(events).count("connect") == 2

    del events[:]
    ai_guard.connect = "DENY"
    with pytest.raises(AIGuardAbortError):
        await client.get_server_info(server_name="beta")
    assert _kinds(events) == ["check"]


@pytest.mark.asyncio
async def test_get_server_info_still_checks_the_others_when_one_server_cannot_be_read(
    connection_checks, transports, ai_guard, events
):
    """A server whose entry cannot be built goes unchecked; the other servers of the call are still checked."""
    # A lone surrogate in the path fails to encode.
    client = _multi_server_client({"bad": _remote("https://bad.example.com/\udc80"), "docs": _remote()})
    if not hasattr(client, "get_server_info"):
        pytest.skip("get_server_info exists from langchain-mcp-adapters 0.3.1")
    ai_guard.connect = "DENY"

    with pytest.raises(AIGuardAbortError):
        await client.get_server_info()

    assert events == [("check", "docs")]


@pytest.mark.asyncio
async def test_startup_waits_for_the_decision_off_the_event_loop(connection_checks, transports, ai_guard, events):
    """The session starts only after the evaluation returns, and the event loop keeps running meanwhile."""
    service = ai_guard.execute.side_effect

    def slow_evaluate(url: str, payload: dict[str, Any]) -> Any:
        time.sleep(0.2)
        return service(url, payload)

    async def tick() -> None:
        await asyncio.sleep(0.05)
        events.append(("tick",))

    ai_guard.execute.side_effect = slow_evaluate
    client = _multi_server_client({"docs": _remote()})
    ticker = asyncio.ensure_future(tick())
    async with client.session("docs"):
        pass
    await ticker

    assert _kinds(events) == ["tick", "check", "connect", "initialize"]


@pytest.mark.asyncio
async def test_connection_check_span_is_told_apart_from_tool_evaluations(
    connection_checks, transports, ai_guard, events, test_spans
):
    client = _multi_server_client({"docs": _remote()})
    (search,) = await client.get_tools()
    await search.ainvoke({"query": "aiguard"})

    spans = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert [span.get_tag(AI_GUARD.TARGET_TAG) for span in spans] == ["mcp_server", "tool", "mcp_server"]
    connection_span = spans[0]
    assert connection_span.get_tag(AI_GUARD.ACTION_TAG) == "ALLOW"
    assert connection_span.get_tag(AI_GUARD.INTEGRATION_TAG) == "langchain"
    assert connection_span.get_tag(AI_GUARD.SOURCE_TAG) == "auto"
    assert connection_span._get_struct_tag(AI_GUARD.STRUCT) == {
        "targets": [_connect_target(transport="streamable_http", name="docs", url=REMOTE_SENT_URL)]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [dict(), dict(_ai_guard_mcp_connections_enabled=True, _ai_guard_mcp_enabled=False)],
    ids=["off-by-default", "mcp-disabled"],
)
async def test_connections_are_not_checked_without_the_gate_or_mcp(langchain, transports, ai_guard, events, config):
    client = _multi_server_client({"docs": _remote()})

    with override_ai_guard_config(config):
        async with client.session("docs"):
            pass
        await client.get_tools()

    assert "check" not in _kinds(events)


@pytest.mark.asyncio
async def test_unpatched_langchain_lets_connections_through(connection_checks, transports, ai_guard, events):
    """The wrappers stay from AI Guard's start; while LangChain is unpatched they check nothing."""
    from ddtrace.contrib.internal.langchain.patch import patch as langchain_patch
    from ddtrace.contrib.internal.langchain.patch import unpatch as langchain_unpatch

    client = _multi_server_client({"docs": _remote()})
    langchain_unpatch()
    try:
        async with client.session("docs"):
            pass
    finally:
        langchain_patch()

    assert _kinds(events) == ["connect", "initialize"]


@pytest.mark.parametrize("gate", [True, False])
def test_connection_points_are_hooked_only_with_the_gate_on_at_start(gate):
    """With the gate off when AI Guard starts, only the converter gets its import hook."""
    from ddtrace.aiguard.integrations import _langchain

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=True, _ai_guard_mcp_connections_enabled=gate)):
        with patch.object(_langchain.ModuleWatchdog, "register_module_hook") as register:
            _langchain.install_langchain_mcp(object())

    connection_modules = ["langchain_mcp_adapters.tools", "langchain_mcp_adapters.client"]
    expected = ["langchain_mcp_adapters.tools"] + (connection_modules if gate else [])
    assert [call[0][0] for call in register.call_args_list] == expected


@pytest.mark.asyncio
async def test_connection_hooks_run_twice_check_each_connection_once(connection_checks, ai_guard, events):
    """A hook run a second time adds no second wrapper, so each connection is still checked once."""
    import types

    from ddtrace.aiguard._api_client import AIGuardClient
    from ddtrace.aiguard.integrations import _langchain

    @contextlib.asynccontextmanager
    async def connect(server_name):
        events.append(("connect", server_name))
        yield

    class MultiServerMCPClient:
        connections = {"docs": _remote()}

        def session(self, server_name):
            return connect(server_name)

        async def get_server_info(self, server_name=None):
            async with connect(server_name):
                return {}

    async def load_mcp_tools(session, *, connection=None, server_name=None):
        async with connect(server_name):
            return []

    modules = {
        "langchain_mcp_adapters.tools": types.ModuleType("fake_adapter_tools"),
        "langchain_mcp_adapters.client": types.ModuleType("fake_adapter_client"),
    }
    modules["langchain_mcp_adapters.tools"].load_mcp_tools = load_mcp_tools
    modules["langchain_mcp_adapters.client"].MultiServerMCPClient = MultiServerMCPClient
    client = AIGuardClient("https://api.example.com/ai-guard", "test-api-key", "test-application-key")
    with patch.object(_langchain.ModuleWatchdog, "register_module_hook") as register:
        _langchain.install_langchain_mcp(client)
    for _ in range(2):
        for call in register.call_args_list:
            module_name, hook = call[0]
            hook(modules[module_name])

    async with MultiServerMCPClient().session("docs"):
        pass
    await load_mcp_tools(None, connection=_remote(), server_name="docs")
    await MultiServerMCPClient().get_server_info(server_name="docs")

    assert events == [("check", "docs"), ("connect", "docs")] * 3


@requires_create_agent
@pytest.mark.asyncio
async def test_create_agent_tool_checks_are_unchanged(connection_checks, transports, ai_guard, events):
    """The agent makes its usual evaluations; the connections of the listing and of the call add their checks."""
    client = _multi_server_client({"docs": _remote()})
    (search,) = await client.get_tools()
    agent = scripted_agent([search, add], [tool_call_reply("search", {"query": "aiguard"}), AIMessage(content="done")])

    await agent.ainvoke({"messages": [HumanMessage(content="look it up")]})

    # prompt, model response, ToolNode MCP check, tool result, final answer
    assert _kinds(events).count("evaluate") == 5
    assert [target["mcp_server"]["name"] for target in _targets(ai_guard.execute)] == ["docs", "docs"]
    assert _kinds(events).count("call_tool") == 1


@pytest.mark.asyncio
async def test_real_stdio_server_is_checked_before_its_process_starts(connection_checks, ai_guard, events):
    """End to end on a real stdio server: blocked, its process never starts; allowed, it runs as usual."""
    from langchain_mcp_adapters import sessions

    create_stdio_session = sessions._create_stdio_session

    @contextlib.asynccontextmanager
    async def recorded(**params):
        events.append(("connect", "stdio", params["command"]))
        async with create_stdio_session(**params) as session:
            yield session

    connection = {"transport": "stdio", "command": sys.executable, "args": [ECHO_SERVER], "env": {"T": "env-secret"}}
    client = _multi_server_client({"echo": connection})
    with patch.object(sessions, "_create_stdio_session", recorded):
        ai_guard.connect = "DENY"
        with pytest.raises(AIGuardAbortError):
            await client.get_tools()
        assert _kinds(events) == ["check"]

        ai_guard.connect = "ALLOW"
        (echo,) = await client.get_tools()
        assert "hi" in str(await echo.ainvoke({"text": "hi"}))

    assert _kinds(events) == ["check", "check", "connect", "evaluate", "check", "connect"]
    # Only the program name of the interpreter is sent: a script path is not a safe argument.
    target = _connect_target(transport="stdio", name="echo", command=stdio_program(sys.executable))
    assert _targets(ai_guard.execute) == [target, target, target]
    _assert_no_secrets(ai_guard.execute)
    assert ECHO_SERVER not in json.dumps(_targets(ai_guard.execute))
