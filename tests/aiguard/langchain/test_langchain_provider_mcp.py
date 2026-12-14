"""AI Guard evaluation of the MCP calls that OpenAI or Anthropic run for a LangChain chat model (provider-managed)."""

import json
from typing import Any
from unittest.mock import patch

from langchain_core.messages import AIMessage
from langchain_core.messages import HumanMessage
import pytest

from ddtrace.aiguard import AIGuardAbortError
from tests.aiguard.langchain._agent_helpers import ScriptedChatModel
from tests.aiguard.langchain._agent_helpers import evaluate_requests
from tests.aiguard.utils import mock_evaluate_response
from tests.aiguard.utils import override_ai_guard_config


QUESTION = '{"question": "what is ddtrace?"}'
# Responses API output items, as OpenAI returns them for a remote MCP tool (type mcp).
MCP_LIST_TOOLS = {
    "type": "mcp_list_tools",
    "id": "mcpl_1",
    "server_label": "deepwiki",
    "tools": [{"name": "ask_question", "input_schema": {"type": "object"}}],
}
MCP_CALL = {
    "type": "mcp_call",
    "id": "mcp_call_1",
    "server_label": "deepwiki",
    "name": "ask_question",
    "arguments": QUESTION,
    "output": "ddtrace is the Datadog tracer.",
}
APPROVAL_REQUEST = {
    "type": "mcp_approval_request",
    "id": "mcpr_1",
    "server_label": "deepwiki",
    "name": "ask_question",
    "arguments": '{"question": "delete the repository"}',
}
ANSWER = {
    "type": "message",
    "id": "msg_1",
    "status": "completed",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "ddtrace traces your application.", "annotations": []}],
}
# The deepwiki server, by name alone: the chat model events do not carry the request tools.
DEEPWIKI = {
    "id": "mcp_1",
    "managed_by": "provider",
    "transport": "unknown",
    "name": "deepwiki",
    "tools": {"ask_question": "ask_question"},
}
CALL = {"id": "mcp_call_1", "function": {"name": "ask_question", "arguments": QUESTION}, "mcp": {"server_id": "mcp_1"}}
CALL_RESULT = {"role": "tool", "tool_call_id": "mcp_call_1", "content": "ddtrace is the Datadog tracer."}


def _responses_chat(langchain_openai, output: list[dict[str, Any]], output_version: Any = None):
    """A ChatOpenAI on the Responses API whose response has the given output items."""
    import httpx

    fields = getattr(langchain_openai.ChatOpenAI, "model_fields", None) or langchain_openai.ChatOpenAI.__fields__
    if "use_responses_api" not in fields:
        pytest.skip("ChatOpenAI(use_responses_api=...) requires langchain-openai>=0.3.9")
    if output_version is not None and "output_version" not in fields:
        pytest.skip("ChatOpenAI(output_version=...) is not supported by this langchain-openai")
    body = {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "model": "gpt-4.1",
        "status": "completed",
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [{"type": "mcp", "server_label": "deepwiki", "server_url": "https://mcp.deepwiki.com/mcp"}],
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    kwargs = {} if output_version is None else {"output_version": output_version}
    return langchain_openai.ChatOpenAI(
        api_key="<not-a-real-key>", use_responses_api=True, http_client=httpx.Client(transport=transport), **kwargs
    )


# With stream analysis on, the response is evaluated at the end of the run instead of after generate.
STREAM_ANALYSIS = pytest.mark.parametrize("stream_analysis", [False, True], ids=["generate_after", "run_end"])


@STREAM_ANALYSIS
@pytest.mark.parametrize("output_version", ["v0", "responses/v1"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_mcp_call_is_evaluated_with_its_server(
    mock_execute_request, langchain_openai, output_version, stream_analysis
):
    """The call OpenAI ran and its output precede the answer, and the call references its server by label."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_LIST_TOOLS, MCP_CALL, ANSWER], output_version)

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)):
        chat.invoke([HumanMessage(content="what is ddtrace?")])

    prompt, response = evaluate_requests(mock_execute_request)
    assert "mcp_servers" not in prompt
    assert response["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "tool_calls": [CALL]},
        CALL_RESULT,
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]
    assert response["mcp_servers"] == [DEEPWIKI]


@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_mcp_call_block_withholds_the_response(mock_execute_request, langchain_openai, decision):
    """OpenAI already ran the call, so a block withholds the response that holds its output, even with no text."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    chat = _responses_chat(langchain_openai, [MCP_CALL])

    with pytest.raises(AIGuardAbortError):
        chat.invoke([HumanMessage(content="what is ddtrace?")])


@STREAM_ANALYSIS
@pytest.mark.parametrize("output_version", ["v0", "responses/v1"])
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_mcp_approval_request_is_checked_before_the_application_gets_it(
    mock_execute_request, langchain_openai, decision, output_version, stream_analysis
):
    """An approval request is a tool call of the last message: a block keeps it from the application."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    chat = _responses_chat(langchain_openai, [MCP_LIST_TOOLS, APPROVAL_REQUEST], output_version)

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)):
        with pytest.raises(AIGuardAbortError):
            chat.invoke([HumanMessage(content="what is ddtrace?")])

    response = evaluate_requests(mock_execute_request)[1]
    approval = {
        "id": "mcpr_1",
        "function": {"name": "ask_question", "arguments": APPROVAL_REQUEST["arguments"]},
        "mcp": {"server_id": "mcp_1"},
    }
    assert response["messages"][-1] == {"role": "assistant", "tool_calls": [approval]}
    assert response["mcp_servers"] == [DEEPWIKI]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_mcp_disabled_evaluates_the_call_without_server_or_approval_requests(mock_execute_request, langchain_openai):
    """As with the OpenAI integration: the call and its output are still evaluated, approval requests are not."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_CALL, APPROVAL_REQUEST, ANSWER])

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        chat.invoke([HumanMessage(content="what is ddtrace?")])

    response = evaluate_requests(mock_execute_request)[1]
    call = {key: value for key, value in CALL.items() if key != "mcp"}
    assert response["messages"][1:] == [
        {"role": "assistant", "tool_calls": [call]},
        CALL_RESULT,
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]
    assert "mcp_servers" not in response


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_mcp_calls_of_the_history_are_evaluated_with_their_server(mock_execute_request, langchain_openai):
    """The prompt evaluation sees the calls of earlier turns, but not their approval requests."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [ANSWER])
    earlier = AIMessage(content=[MCP_LIST_TOOLS, MCP_CALL, APPROVAL_REQUEST, {"type": "text", "text": "It traces."}])

    chat.invoke([HumanMessage(content="what is ddtrace?"), earlier, HumanMessage(content="and dd-trace-py?")])

    prompt = evaluate_requests(mock_execute_request)[0]
    assert prompt["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "tool_calls": [CALL]},
        CALL_RESULT,
        {"role": "assistant", "content": "It traces."},
        {"role": "user", "content": "and dd-trace-py?"},
    ]
    assert prompt["mcp_servers"] == [DEEPWIKI]


@pytest.mark.parametrize("decision", ["ALLOW", "DENY"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_anthropic_mcp_connector_call_is_evaluated_with_its_server(mock_execute_request, langchain, decision):
    """ChatAnthropic keeps the mcp_tool_use and mcp_tool_result blocks of the Messages API in the content."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    reply = AIMessage(
        content=[
            {"type": "text", "text": "Let me check. "},
            {
                "type": "mcp_tool_use",
                "id": "mcptoolu_1",
                "name": "ask_question",
                "server_name": "deepwiki",
                "input": {"question": "what is ddtrace?"},
            },
            {
                "type": "mcp_tool_result",
                "tool_use_id": "mcptoolu_1",
                "is_error": False,
                "content": [{"type": "text", "text": "ddtrace is the Datadog tracer."}],
            },
            {"type": "text", "text": "ddtrace traces your application."},
        ]
    )
    chat = ScriptedChatModel(replies=[reply])

    if decision == "ALLOW":
        assert chat.invoke([HumanMessage(content="what is ddtrace?")]) is not None
    else:
        with pytest.raises(AIGuardAbortError):
            chat.invoke([HumanMessage(content="what is ddtrace?")])

    response = evaluate_requests(mock_execute_request)[1]
    call = {
        "id": "mcptoolu_1",
        "function": {"name": "ask_question", "arguments": json.dumps({"question": "what is ddtrace?"})},
        "mcp": {"server_id": "mcp_1"},
    }
    assert response["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "content": "Let me check. ", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "mcptoolu_1", "content": "ddtrace is the Datadog tracer."},
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]
    assert response["mcp_servers"] == [DEEPWIKI]


@pytest.mark.parametrize("history", [False, True], ids=["response", "history"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_reply_ending_with_an_mcp_result_keeps_it_last(mock_execute_request, langchain, history):
    """Blocks keep their order: a reply that ends with the result is evaluated as a tool result, not as an answer."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    reply = AIMessage(
        content=[
            {"type": "text", "text": "Let me check."},
            {
                "type": "mcp_tool_use",
                "id": "mcptoolu_1",
                "name": "ask_question",
                "server_name": "deepwiki",
                "input": {"question": "what is ddtrace?"},
            },
            {
                "type": "mcp_tool_result",
                "tool_use_id": "mcptoolu_1",
                "is_error": False,
                "content": [{"type": "text", "text": "ddtrace is the Datadog tracer."}],
            },
        ]
    )
    question = HumanMessage(content="what is ddtrace?")
    if history:
        ScriptedChatModel(replies=[AIMessage(content="done")]).invoke([question, reply, HumanMessage(content="thanks")])
        messages = evaluate_requests(mock_execute_request)[0]["messages"][1:-1]
    else:
        ScriptedChatModel(replies=[reply]).invoke([question])
        messages = evaluate_requests(mock_execute_request)[1]["messages"][1:]

    call = {
        "id": "mcptoolu_1",
        "function": {"name": "ask_question", "arguments": QUESTION},
        "mcp": {"server_id": "mcp_1"},
    }
    assert messages == [
        {"role": "assistant", "content": "Let me check.", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "mcptoolu_1", "content": "ddtrace is the Datadog tracer."},
    ]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_anthropic_mcp_connector_call_is_evaluated_with_its_arguments(mock_execute_request, langchain):
    """Merged stream chunks keep input empty and the arguments in partial_json, which the evaluation reads."""
    from langchain_core.messages import AIMessageChunk
    from langchain_core.messages import message_chunk_to_message

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    start = {"type": "mcp_tool_use", "id": "mcptoolu_1", "name": "ask_question", "server_name": "deepwiki", "input": {}}
    chunks = [
        AIMessageChunk(content=[{**start, "index": 0}]),
        AIMessageChunk(content=[{"type": "input_json_delta", "partial_json": '{"question": ', "index": 0}]),
        AIMessageChunk(content=[{"type": "input_json_delta", "partial_json": '"what is ddtrace?"}', "index": 0}]),
    ]
    merged = chunks[0] + chunks[1] + chunks[2]
    if len(merged.content) != 1 or merged.content[0].get("type") != "mcp_tool_use":
        pytest.skip("This langchain-core does not merge stream chunks into their content block")

    ScriptedChatModel(replies=[message_chunk_to_message(merged)]).invoke([HumanMessage(content="what is ddtrace?")])

    response = evaluate_requests(mock_execute_request)[1]
    call = {
        "id": "mcptoolu_1",
        "function": {"name": "ask_question", "arguments": QUESTION},
        "mcp": {"server_id": "mcp_1"},
    }
    assert response["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "tool_calls": [call]},
    ]
    assert response["mcp_servers"] == [DEEPWIKI]
