"""AI Guard checks of the connections that the beta langchain.mcp MCPAdapter opens through fastmcp clients."""

import contextlib
import json
from typing import Any
from unittest.mock import patch

import pytest


pytest.importorskip("fastmcp")
pytest.importorskip("langchain.mcp")

from fastmcp import Client  # noqa: E402
from fastmcp import FastMCP  # noqa: E402
from fastmcp.client.group import ClientGroup  # noqa: E402
from fastmcp.client.transports import FastMCPTransport  # noqa: E402
from fastmcp.client.transports import StdioTransport  # noqa: E402
from fastmcp.client.transports import StreamableHttpTransport  # noqa: E402
from langchain.mcp import MCPAdapter  # noqa: E402
from langchain.mcp import as_langchain_tool  # noqa: E402
from mcp.types import Tool as MCPTool  # noqa: E402

from ddtrace.aiguard import AIGuardAbortError  # noqa: E402
from tests.aiguard.langchain._fastmcp_subprocess import EXECUTE_REQUEST  # noqa: E402
from tests.aiguard.langchain._fastmcp_subprocess import search_server  # noqa: E402
from tests.aiguard.utils import mock_evaluate_policies_response  # noqa: E402
from tests.aiguard.utils import mock_evaluate_response  # noqa: E402
from tests.aiguard.utils import override_ai_guard_config  # noqa: E402


REMOTE_URL = "https://url-user:url-pass@MCP.example.com:8443/mcp/path?token=qs-secret#frag-secret"
# The sent URL: WHATWG host and path, without userinfo, query or fragment.
REMOTE_SENT_URL = "https://mcp.example.com:8443/mcp/path"
SECRETS = ("url-user", "url-pass", "qs-secret", "frag-secret", "hdr-secret", "env-secret", "arg-secret")
POLICIES_PATH = "/policies/evaluate"
SEARCH = MCPTool(
    name="search",
    description="Search the docs.",
    input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
)


@pytest.fixture
def connection_checks(langchain):
    with override_ai_guard_config(dict(_ai_guard_mcp_connections_enabled=True)):
        yield


@pytest.fixture
def events() -> list[Any]:
    """Ordered record of the connection checks and of the connections that reach a server."""
    return []


@pytest.fixture
def ai_guard(events):
    """AI Guard service mock: the connection checks of the servers named in .deny get DENY, the others ALLOW."""

    class Service:
        deny: set[Any] = set()
        tool = "ALLOW"

        def __call__(self, url: str, payload: dict[str, Any]) -> Any:
            attributes = payload["data"]["attributes"]
            if url.endswith(POLICIES_PATH):
                name = attributes["targets"][0]["mcp_server"].get("name")
                events.append(("check", name))
                return mock_evaluate_policies_response("DENY" if name in self.deny else "ALLOW")
            events.append(("evaluate",))
            return mock_evaluate_response(self.tool)

    service = Service()
    with patch(EXECUTE_REQUEST, side_effect=service) as execute:
        service.execute = execute
        yield service


def _recorded(transport: Any, label: str, events: list[Any], runs: list[Any]) -> Any:
    """Connect transport to an in-process server, recording each connection: no network or subprocess."""
    in_process = FastMCPTransport(search_server(label, runs)).connect_session

    @contextlib.asynccontextmanager
    async def connect_session(**session_kwargs: Any) -> Any:
        events.append(("connect", label))
        async with in_process(**session_kwargs) as session:
            yield session

    transport.connect_session = connect_session
    return transport


def _remote(label: str, events: list[Any], runs: list[Any]) -> Client:
    transport = StreamableHttpTransport(REMOTE_URL, headers={"Authorization": "Bearer hdr-secret"})
    return Client(_recorded(transport, label, events, runs))


def _in_process(label: str, events: list[Any], runs: list[Any]) -> Client:
    return Client(_recorded(FastMCPTransport(FastMCP(label)), label, events, runs))


def _targets(execute) -> list[dict[str, Any]]:
    """The mcp_server of each policy evaluation, in the order they were sent."""
    return [
        call[0][1]["data"]["attributes"]["targets"][0]["mcp_server"]
        for call in execute.call_args_list
        if call[0][0].endswith(POLICIES_PATH)
    ]


def _connect(**mcp_server: Any) -> dict[str, Any]:
    return {"operation": "connect", "managed_by": "client", **mcp_server}


def _assert_no_secrets(execute) -> None:
    payload = json.dumps([call[0][1] for call in execute.call_args_list])
    for secret in SECRETS:
        assert secret not in payload


@pytest.mark.asyncio
async def test_adapter_checks_its_server_before_connecting(connection_checks, ai_guard, events):
    runs: list[Any] = []
    async with MCPAdapter(_remote("docs", events, runs)):
        pass

    assert events == [("check", None), ("connect", "docs")]
    assert _targets(ai_guard.execute) == [_connect(transport="streamable_http", url=REMOTE_SENT_URL)]
    _assert_no_secrets(ai_guard.execute)


@pytest.mark.asyncio
async def test_stdio_client_reports_the_program_and_package_only(connection_checks, ai_guard, events):
    stdio = StdioTransport(
        command="/opt/node/bin/npx", args=["-y", "@scope/pkg", "--token=arg-secret"], env={"TOKEN": "env-secret"}
    )
    async with MCPAdapter(Client(_recorded(stdio, "docs", events, []))):
        pass

    assert _targets(ai_guard.execute) == [_connect(transport="stdio", command="npx", args=["@scope/pkg"])]
    _assert_no_secrets(ai_guard.execute)


@pytest.mark.asyncio
async def test_block_prevents_the_adapter_connection(connection_checks, ai_guard, events):
    ai_guard.deny = {None}

    with pytest.raises(AIGuardAbortError):
        async with MCPAdapter(_remote("docs", events, [])):
            pass

    assert events == [("check", None)]


@pytest.mark.asyncio
async def test_failed_check_lets_the_connection_start(connection_checks, ai_guard, events):
    ai_guard.execute.side_effect = TimeoutError("AI Guard did not answer")

    async with MCPAdapter(_remote("docs", events, [])):
        pass

    assert events == [("connect", "docs")]


@pytest.mark.asyncio
async def test_listed_tools_check_each_call_made_outside_the_adapter(connection_checks, ai_guard, events):
    """list_tools connects once; each later call connects again, after its tool-call evaluation."""
    runs: list[Any] = []
    adapter = MCPAdapter(_remote("docs", events, runs))
    (search,) = await adapter.list_tools()
    assert events == [("check", None), ("connect", "docs")]

    del events[:]
    await search.ainvoke({"query": "aiguard"})
    assert events == [("evaluate",), ("check", None), ("connect", "docs")]

    del events[:]
    async with adapter:
        await search.ainvoke({"query": "inside"})
    # Inside the adapter the client is connected: the call adds no connection check.
    assert events == [("check", None), ("connect", "docs"), ("evaluate",)]
    assert runs == [("docs", "aiguard"), ("docs", "inside")]


@pytest.mark.asyncio
async def test_block_of_a_call_connection_prevents_it(connection_checks, ai_guard, events):
    search = await as_langchain_tool(SEARCH, _remote("docs", events, []))
    ai_guard.deny = {None}

    with pytest.raises(AIGuardAbortError):
        await search.ainvoke({"query": "aiguard"})

    assert events == [("evaluate",), ("check", None)]


@pytest.mark.asyncio
async def test_group_checks_each_member_under_its_alias(connection_checks, ai_guard, events):
    group = ClientGroup({"alpha": _in_process("alpha", events, []), "beta": _remote("beta", events, [])})

    async with MCPAdapter(group):
        pass

    assert [event for event in events if event[0] == "check"] == [("check", "alpha"), ("check", "beta")]
    assert sorted(event for event in events if event[0] == "connect") == [("connect", "alpha"), ("connect", "beta")]
    assert _targets(ai_guard.execute) == [
        _connect(transport="in_process", name="alpha"),
        _connect(transport="streamable_http", name="beta", url=REMOTE_SENT_URL),
    ]


@pytest.mark.asyncio
async def test_block_of_one_member_prevents_the_group_connection(connection_checks, ai_guard, events):
    """A group connects all its members at once, so the block of one stops every member's connection."""
    group = ClientGroup({"alpha": _in_process("alpha", events, []), "beta": _remote("beta", events, [])})
    ai_guard.deny = {"beta"}

    with pytest.raises(AIGuardAbortError):
        async with MCPAdapter(group):
            pass

    assert events == [("check", "alpha"), ("check", "beta")]


@pytest.mark.asyncio
async def test_multi_server_config_checks_each_server_by_its_key(connection_checks, ai_guard, events):
    """The block stops the adapter before fastmcp builds its router: nothing connects."""
    servers = {
        "docs": {"url": "https://docs.example.com/mcp", "headers": {"Authorization": "Bearer hdr-secret"}},
        "files": {"command": "uvx", "args": ["mcp-server-fetch", "--token", "arg-secret"], "env": {"T": "env-secret"}},
        "wiki": {"url": "https://wiki.example.com/sse", "transport": "sse"},
    }
    ai_guard.deny = {"wiki"}

    with pytest.raises(AIGuardAbortError):
        async with MCPAdapter({"mcpServers": servers}):
            pass

    assert _targets(ai_guard.execute) == [
        _connect(transport="streamable_http", name="docs", url="https://docs.example.com/mcp"),
        _connect(transport="stdio", name="files", command="uvx", args=["mcp-server-fetch"]),
        _connect(transport="sse", name="wiki", url="https://wiki.example.com/sse"),
    ]
    _assert_no_secrets(ai_guard.execute)


@pytest.mark.asyncio
async def test_multi_server_config_tool_checks_each_call(connection_checks, ai_guard, events):
    """Its tools have no MCP metadata, but each call outside the adapter connects every configured server."""
    servers = {"docs": {"url": "https://docs.example.com/mcp"}, "wiki": {"url": "https://wiki.example.com/mcp"}}
    search = await as_langchain_tool(SEARCH, MCPAdapter({"mcpServers": servers}).client)
    ai_guard.deny = {"wiki"}

    with pytest.raises(AIGuardAbortError):
        await search.ainvoke({"query": "aiguard"})

    assert events == [("check", "docs"), ("check", "wiki")]


@pytest.mark.asyncio
async def test_filtered_one_server_config_reports_the_configured_url(connection_checks, ai_guard, events):
    """fastmcp reaches a filtered entry through an in-process proxy; the check names the server it proxies."""
    config = {"url": REMOTE_URL, "headers": {"Authorization": "Bearer hdr-secret"}, "include_tags": ["docs"]}
    ai_guard.deny = {"docs"}

    with pytest.raises(AIGuardAbortError):
        async with MCPAdapter({"mcpServers": {"docs": config}}):
            pass

    assert _targets(ai_guard.execute) == [_connect(transport="streamable_http", name="docs", url=REMOTE_SENT_URL)]
    _assert_no_secrets(ai_guard.execute)


@pytest.mark.asyncio
async def test_connected_prebuilt_client_copy_is_checked(connection_checks, ai_guard, events):
    """The adapter copies a client without an elicitation handler, and the copy opens its own connection."""
    client = _remote("docs", events, [])
    async with client:
        async with MCPAdapter(client):
            pass

    assert events == [("connect", "docs"), ("check", None), ("connect", "docs")]


@pytest.mark.asyncio
async def test_connected_prebuilt_client_with_its_handler_is_not_checked(connection_checks, ai_guard, events):
    """A client with its own elicitation handler is used as is: connected already, it opens no connection."""

    async def answer(message, response_type, params, context):
        return None

    transport = StreamableHttpTransport(REMOTE_URL)
    client = Client(_recorded(transport, "docs", events, []), elicitation_handler=answer)
    async with client:
        async with MCPAdapter(client):
            pass

    assert events == [("connect", "docs")]


@pytest.mark.asyncio
async def test_in_process_server_without_a_name_is_not_checked(connection_checks, ai_guard, events):
    """A bare FastMCP instance has nothing to identify it, as in the tool-call checks."""
    async with MCPAdapter(FastMCP("handshake-name")):
        pass

    assert ai_guard.execute.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [dict(), dict(_ai_guard_mcp_connections_enabled=True, _ai_guard_mcp_enabled=False)],
    ids=["off-by-default", "mcp-disabled"],
)
async def test_connections_are_not_checked_without_the_gate_or_mcp(langchain, ai_guard, events, config):
    with override_ai_guard_config(config):
        async with MCPAdapter(_remote("docs", events, [])):
            pass

    assert events == [("connect", "docs")]


@pytest.mark.asyncio
async def test_unpatched_langchain_lets_connections_through(connection_checks, ai_guard, events):
    from ddtrace.contrib.internal.langchain.patch import patch as langchain_patch
    from ddtrace.contrib.internal.langchain.patch import unpatch as langchain_unpatch

    langchain_unpatch()
    try:
        async with MCPAdapter(_remote("docs", events, [])):
            pass
    finally:
        langchain_patch()

    assert events == [("connect", "docs")]


@pytest.mark.parametrize("gate", [True, False])
def test_adapter_is_hooked_only_with_the_gate_on_at_start(gate):
    from ddtrace.aiguard.integrations import _langchain

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=True, _ai_guard_mcp_connections_enabled=gate)):
        with patch.object(_langchain.ModuleWatchdog, "register_module_hook") as register:
            _langchain.install_langchain_fastmcp(object())

    expected = ["langchain.mcp.tools"] + (["langchain.mcp.adapter"] if gate else [])
    assert [call[0][0] for call in register.call_args_list] == expected


@pytest.mark.asyncio
async def test_adapter_hook_run_twice_checks_each_connection_once(connection_checks, ai_guard, events):
    import types

    from ddtrace.aiguard._api_client import AIGuardClient
    from ddtrace.aiguard.integrations import _langchain

    class FakeAdapter:
        def __init__(self, client: Any) -> None:
            self.client = client

        async def __aenter__(self) -> "FakeAdapter":
            await self.client.__aenter__()
            return self

    modules = {"langchain.mcp.tools": types.ModuleType("fake_tools"), "langchain.mcp.adapter": types.ModuleType("fake")}
    modules["langchain.mcp.adapter"].MCPAdapter = FakeAdapter
    client = AIGuardClient("https://api.example.com/ai-guard", "test-api-key", "test-application-key")
    with patch.object(_langchain.ModuleWatchdog, "register_module_hook") as register:
        _langchain.install_langchain_fastmcp(client)
    for _ in range(2):
        for call in register.call_args_list:
            module_name, hook = call[0]
            hook(modules[module_name])

    fastmcp_client = _remote("docs", events, [])
    await FakeAdapter(fastmcp_client).__aenter__()
    await fastmcp_client.__aexit__(None, None, None)

    assert events == [("check", None), ("connect", "docs")]
