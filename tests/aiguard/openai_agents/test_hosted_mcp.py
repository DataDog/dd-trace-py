"""AI Guard evaluation of the OpenAI hosted MCP approval requests of openai-agents runs."""

import asyncio
import json
from unittest.mock import patch

from agents import Agent
from agents import HostedMCPTool
from agents import RunConfig
from agents import Runner
from agents.models.openai_responses import OpenAIResponsesModel
import openai
import pytest

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard.integrations._mcp import approval_decisions
from ddtrace.contrib.internal.openai.patch import patch as openai_patch
from ddtrace.contrib.internal.openai.patch import unpatch as openai_unpatch
from tests.aiguard.openai._http_client import _http_client_module
from tests.aiguard.utils import mock_evaluate_response


httpx = _http_client_module()
EXECUTE_REQUEST = "ddtrace.aiguard._api_client.AIGuardClient._execute_request"
# OpenAI lists the server tools and asks the application to approve the call instead of running it.
APPROVAL_OUTPUT = [
    {
        "id": "mcpl_test",
        "type": "mcp_list_tools",
        "server_label": "deepwiki",
        "tools": [{"name": "ask_question", "input_schema": {"type": "object"}}],
    },
    {
        "id": "mcpr_test",
        "type": "mcp_approval_request",
        "server_label": "deepwiki",
        "name": "ask_question",
        "arguments": '{"repoName":"DataDog/dd-trace-py"}',
    },
]
ANSWER_OUTPUT = [
    {
        "id": "msg_test",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "done", "annotations": []}],
    }
]


@pytest.fixture(autouse=True)
def openai_patched():
    openai_patch()
    yield
    openai_unpatch()


@pytest.fixture(autouse=True)
def _reset_approval_decisions():
    approval_decisions.clear()
    yield
    approval_decisions.clear()


def _response(output):
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 0,
        "model": "gpt-4o-mini",
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "output": output,
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "temperature": 1.0,
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1.0,
        "usage": None,
        "user": None,
        "metadata": {},
    }


class _ResponsesAPI(httpx.AsyncBaseTransport):
    """Answers the first turn with an approval request and the approved continuation with a message."""

    def __init__(self):
        self.requests = []

    async def handle_async_request(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        items = body.get("input") if isinstance(body.get("input"), list) else []
        approved = any(isinstance(item, dict) and item.get("type") == "mcp_approval_response" for item in items)
        output = ANSWER_OUTPUT if approved else APPROVAL_OUTPUT
        if not body.get("stream"):
            return httpx.Response(200, json=_response(output))
        events = [
            {"type": "response.output_item.done", "output_index": index, "item": item, "sequence_number": index}
            for index, item in enumerate(output)
        ]
        events.append({"type": "response.completed", "response": _response(output), "sequence_number": len(output)})
        sse = b"".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(sse))


def _evaluations(events, approval_action="ALLOW"):
    """_execute_request stand-in: logs each evaluation in events and answers approval_action to approval checks."""

    def execute_request(url, payload):
        last = payload["data"]["attributes"]["messages"][-1]
        approvals = [
            tool_call["id"] for tool_call in last.get("tool_calls") or [] if tool_call["id"].startswith("mcpr_")
        ]
        events.append(("evaluate", approvals[0] if approvals else last["role"]))
        return mock_evaluate_response(approval_action if approvals else "ALLOW")

    return execute_request


async def _run(transport, events, streamed):
    def on_approval_request(request):
        events.append(("on_approval_request", request.data.id))
        return {"approve": True}

    client = openai.AsyncOpenAI(api_key="<not-a-real-key>", http_client=httpx.AsyncClient(transport=transport))
    tool = HostedMCPTool(
        tool_config={
            "type": "mcp",
            "server_label": "deepwiki",
            "server_url": "https://mcp.deepwiki.com/mcp",
            "require_approval": "always",
        },
        on_approval_request=on_approval_request,
    )
    agent = Agent(
        name="assistant",
        instructions="Be concise.",
        tools=[tool],
        model=OpenAIResponsesModel(model="gpt-4o-mini", openai_client=client),
    )
    prompt = "Ask deepwiki what dd-trace-py is."
    run_config = RunConfig(tracing_disabled=True)
    if not streamed:
        return (await Runner.run(agent, prompt, run_config=run_config)).final_output
    # From openai-agents 0.10.2, streamed turns go through responses.with_streaming_response.
    result = Runner.run_streamed(agent, prompt, run_config=run_config)
    async for _ in result.stream_events():
        pass
    return result.final_output


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
@patch(EXECUTE_REQUEST)
def test_approval_request_is_evaluated_before_the_app_approves_it(mock_execute_request, streamed):
    events = []
    mock_execute_request.side_effect = _evaluations(events)
    transport = _ResponsesAPI()

    assert asyncio.run(_run(transport, events, streamed)) == "done"

    assert events.index(("evaluate", "mcpr_test")) < events.index(("on_approval_request", "mcpr_test"))
    # The continuation that sends the approval reuses the verdict.
    assert events.count(("evaluate", "mcpr_test")) == 1
    assert len(transport.requests) == 2
    (attributes,) = [
        call.args[1]["data"]["attributes"]
        for call in mock_execute_request.call_args_list
        if call.args[1]["data"]["attributes"]["messages"][-1].get("tool_calls")
    ]
    (server,) = attributes["mcp_servers"]
    assert (server["name"], server["managed_by"]) == ("deepwiki", "provider")
    assert attributes["messages"][-1]["tool_calls"][0]["mcp"] == {"server_id": server["id"]}


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
@patch(EXECUTE_REQUEST)
def test_blocked_approval_request_stops_the_run(mock_execute_request, streamed):
    events = []
    mock_execute_request.side_effect = _evaluations(events, approval_action="DENY")
    transport = _ResponsesAPI()

    with pytest.raises(AIGuardAbortError):
        asyncio.run(_run(transport, events, streamed))

    # The application is never asked, and the continuation that would run the tool is never sent.
    assert ("on_approval_request", "mcpr_test") not in events
    assert len(transport.requests) == 1
