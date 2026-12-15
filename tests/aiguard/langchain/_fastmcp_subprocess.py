"""Helpers of test_langchain_fastmcp.py, also imported by its subprocess tests once their own setup is done."""

import asyncio
import importlib
from typing import Any
from unittest.mock import patch

from fastmcp import Client
from fastmcp import FastMCP
from fastmcp.client.group import ClientGroup
from langchain.mcp import MCPAdapter

from tests.aiguard.utils import mock_evaluate_response


EXECUTE_REQUEST = "ddtrace.aiguard._api_client.AIGuardClient._execute_request"
# The three bindings of as_langchain_tool: MCPAdapter.list_tools, langchain.mcp and langchain.mcp.tools.
ENTRY_POINTS = ("adapter", "langchain.mcp", "langchain.mcp.tools")


def search_server(name: str, runs: list[Any]) -> FastMCP:
    """An in-process server whose search tool records each run."""
    server = FastMCP(f"handshake-{name}", version="version-secret")

    @server.tool
    def search(query: str) -> str:
        """Search the docs."""
        runs.append((name, query))
        return f"{name}:{query}"

    return server


async def convert_tools(entry_point: str, client: Any) -> list[Any]:
    """The LangChain tools of a fastmcp client or group, converted through one binding of as_langchain_tool."""
    if entry_point == "adapter":
        return await MCPAdapter(client).list_tools()
    convert = importlib.import_module(entry_point).as_langchain_tool
    async with client:
        return [await convert(mcp_tool, client) for mcp_tool in await client.list_tools()]


def check_each_binding_guards_once() -> None:
    """Convert a tool through every binding of as_langchain_tool; each call is evaluated once, then runs once."""
    runs: list[Any] = []

    async def check() -> None:
        group = ClientGroup({"alpha": Client(search_server("alpha", runs))})
        tools = []
        for entry_point in ENTRY_POINTS:
            tools.extend(await convert_tools(entry_point, group))
        with patch(EXECUTE_REQUEST, return_value=mock_evaluate_response("ALLOW")) as execute:
            for tool in tools:
                execute.reset_mock()
                await tool.ainvoke({"query": "q"})
                # The connection checks of the group's member go to /policies/evaluate.
                evaluations = [call for call in execute.call_args_list if call[0][0].endswith("/ai-guard/evaluate")]
                assert len(evaluations) == 1, execute.call_args_list
        assert runs == [("alpha", "q")] * len(ENTRY_POINTS), runs

    asyncio.run(check())
