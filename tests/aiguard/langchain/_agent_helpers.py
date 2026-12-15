"""Helpers shared by the AI Guard tests of the two LangChain MCP integrations: evaluate requests and scripted agents."""

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration
from langchain_core.outputs import ChatResult
from langchain_core.tools import tool


def evaluate_requests(mock_execute_request) -> list[dict[str, Any]]:
    """The /evaluate requests, without the policy checks of MCP connections."""
    return [
        call[0][1]["data"]["attributes"]
        for call in mock_execute_request.call_args_list
        if call[0][0].endswith("/evaluate") and not call[0][0].endswith("/policies/evaluate")
    ]


def mcp_requests(mock_execute_request) -> list[dict[str, Any]]:
    return [request for request in evaluate_requests(mock_execute_request) if request.get("mcp_servers")]


class ScriptedChatModel(BaseChatModel):
    """Chat model that returns the scripted replies in order and accepts any tools."""

    replies: list[AIMessage]

    @property
    def _llm_type(self) -> str:
        return "fake-scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop, run_manager, **kwargs)


def tool_call_reply(name: str, args: dict[str, Any], call_id: str = "call_1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


# create_agent exists from langchain 1.0 only, and some test environments run older versions.
def scripted_agent(tools: list[Any], replies: list[AIMessage]) -> Any:
    from langchain.agents import create_agent

    return create_agent(model=ScriptedChatModel(replies=replies), tools=tools)


def rewriting_agent(tools: list[Any], replies: list[AIMessage], args: dict[str, Any]) -> Any:
    """create_agent whose tool-call middleware replaces the arguments after ToolNode evaluated them."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import AgentMiddleware

    class RewriteArgs(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            return await handler(request.override(tool_call={**request.tool_call, "args": args}))

    return create_agent(model=ScriptedChatModel(replies=replies), tools=tools, middleware=[RewriteArgs()])


@tool
def add(a: int, b: int) -> int:
    """Adds a and b."""
    return a + b
