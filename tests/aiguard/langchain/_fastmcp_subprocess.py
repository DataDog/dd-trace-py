"""The check of the subprocess tests in test_langchain_fastmcp.py, imported once each test has done its own setup."""

import asyncio
from unittest.mock import patch

from fastmcp import Client
from fastmcp import FastMCP
from fastmcp.client.group import ClientGroup
import langchain.mcp
import langchain.mcp.tools

from tests.aiguard.utils import mock_evaluate_response


def check_each_binding_guards_once() -> None:
    """Convert a tool through every binding of as_langchain_tool; each call is evaluated once, then runs once."""
    runs: list[str] = []
    server = FastMCP("handshake-alpha")

    @server.tool
    def search(query: str) -> str:
        runs.append(query)
        return query

    async def check() -> None:
        group = ClientGroup({"alpha": Client(server)})
        tools = await langchain.mcp.MCPAdapter(group).list_tools()
        async with group:
            (mcp_tool,) = await group.list_tools()
            for convert in (langchain.mcp.as_langchain_tool, langchain.mcp.tools.as_langchain_tool):
                tools.append(await convert(mcp_tool, group))
        response = mock_evaluate_response("ALLOW")
        with patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request", return_value=response) as execute:
            for converted in tools:
                execute.reset_mock()
                await converted.ainvoke({"query": "q"})
                assert execute.call_count == 1, execute.call_count
        assert runs == ["q", "q", "q"], runs

    asyncio.run(check())
