"""AI Guard evaluation of the MCP calls that OpenAI or Anthropic run for a LangChain chat model (provider-managed)."""

import asyncio
import json
from typing import Any
from unittest.mock import patch

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.messages import HumanMessage
import pytest

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard._constants import AI_GUARD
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


DEEPWIKI_TOOL = {"type": "mcp", "server_label": "deepwiki", "server_url": "https://mcp.deepwiki.com/mcp"}


def _responses_chat(
    langchain_openai, output: list[dict[str, Any]], output_version: Any = None, tools: Any = (DEEPWIKI_TOOL,)
):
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
        "tools": list(tools),
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    kwargs = {} if output_version is None else {"output_version": output_version}
    return langchain_openai.ChatOpenAI(
        api_key="<not-a-real-key>",
        use_responses_api=True,
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
        **kwargs,
    )


# With stream analysis on, the response is evaluated at the end of the run instead of after generate.
STREAM_ANALYSIS = pytest.mark.parametrize("stream_analysis", [False, True], ids=["generate_after", "run_end"])


def _assert_last_evaluation_is_an_output(test_spans, target: str = "prompt") -> None:
    """The last AI Guard evaluation checked an assistant message: its answer, or its tool calls with target tool."""
    span = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE][-1]
    assert span.get_tag(AI_GUARD.DIRECTION_TAG) == "output"
    assert span.get_tag(AI_GUARD.TARGET_TAG) == target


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


class _LLMEndRecorder(BaseCallbackHandler):
    """An application callback: records each reply it gets and how many AI Guard evaluations had run by then."""

    def __init__(self, mock_execute_request):
        self.mock_execute_request = mock_execute_request
        self.ends = []

    def on_llm_end(self, response, **kwargs):
        self.ends.append((self.mock_execute_request.call_count, response.generations[0][0].message))


@pytest.mark.parametrize("method", ["generate", "agenerate"])
@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_batch_approval_requests_reach_callbacks_before_the_response_evaluation(
    mock_execute_request, langchain_openai, decision, method
):
    """With several prompts the run end does not evaluate, so callbacks get the approval requests before AI Guard."""
    # Known gap, tracked in APPSEC-72050: runs cannot be paired with prompts at on_llm_end, so only
    # .generate.after evaluates the replies; it still blocks the return value.
    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),
        mock_evaluate_response("ALLOW"),
        mock_evaluate_response(decision),
    ]
    chat = _responses_chat(langchain_openai, [MCP_LIST_TOOLS, APPROVAL_REQUEST], "responses/v1")
    recorder = _LLMEndRecorder(mock_execute_request)
    prompts = [[HumanMessage(content="what is ddtrace?")], [HumanMessage(content="what is dd-trace-py?")]]

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=True)):
        with pytest.raises(AIGuardAbortError):
            if method == "generate":
                chat.generate(prompts, callbacks=[recorder])
            else:
                asyncio.run(chat.agenerate(prompts, callbacks=[recorder]))

    # Both replies reached the callback after the two prompt evaluations, before any response evaluation.
    assert [count for count, _ in recorder.ends] == [2, 2]
    for _, message in recorder.ends:
        assert [block["id"] for block in message.content if block["type"] == "mcp_approval_request"] == ["mcpr_1"]
    response = evaluate_requests(mock_execute_request)[2]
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


@pytest.mark.parametrize("history", [False, True], ids=["response", "history"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_v0_string_answer_comes_after_its_mcp_calls(mock_execute_request, langchain, test_spans, history):
    """With output_version v0, the tool_outputs precede a string content: the answer is the last message, an output."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    reply = AIMessage(
        content="ddtrace traces your application.", additional_kwargs={"tool_outputs": [MCP_LIST_TOOLS, MCP_CALL]}
    )
    question = HumanMessage(content="what is ddtrace?")
    if history:
        ScriptedChatModel(replies=[AIMessage(content="done")]).invoke([question, reply, HumanMessage(content="thanks")])
        messages = evaluate_requests(mock_execute_request)[0]["messages"][1:-1]
    else:
        ScriptedChatModel(replies=[reply]).invoke([question])
        messages = evaluate_requests(mock_execute_request)[1]["messages"][1:]
        _assert_last_evaluation_is_an_output(test_spans)

    assert messages == [
        {"role": "assistant", "tool_calls": [CALL]},
        CALL_RESULT,
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]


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


@pytest.mark.parametrize("history", [False, True], ids=["response", "history"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_mcp_calls_before_their_results_share_one_assistant_message(
    mock_execute_request, langchain, test_spans, history
):
    """The text and the calls before the results are one assistant turn, and the answer after them is the last one."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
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
                "type": "mcp_tool_use",
                "id": "mcptoolu_2",
                "name": "read_wiki_structure",
                "server_name": "deepwiki",
                "input": {"repoName": "DataDog/dd-trace-py"},
            },
            {"type": "text", "text": "Both are running."},
            {
                "type": "mcp_tool_result",
                "tool_use_id": "mcptoolu_1",
                "is_error": False,
                "content": [{"type": "text", "text": "ddtrace is the Datadog tracer."}],
            },
            {
                "type": "mcp_tool_result",
                "tool_use_id": "mcptoolu_2",
                "is_error": False,
                "content": [{"type": "text", "text": "Pages: Overview, Tracing."}],
            },
            {"type": "text", "text": "ddtrace traces your application."},
        ]
    )
    question = HumanMessage(content="what is ddtrace?")
    if history:
        ScriptedChatModel(replies=[AIMessage(content="done")]).invoke([question, reply, HumanMessage(content="thanks")])
        messages = evaluate_requests(mock_execute_request)[0]["messages"][1:-1]
    else:
        ScriptedChatModel(replies=[reply]).invoke([question])
        messages = evaluate_requests(mock_execute_request)[1]["messages"][1:]
        _assert_last_evaluation_is_an_output(test_spans)

    calls = [
        {
            "id": "mcptoolu_1",
            "function": {"name": "ask_question", "arguments": QUESTION},
            "mcp": {"server_id": "mcp_1"},
        },
        {
            "id": "mcptoolu_2",
            "function": {"name": "read_wiki_structure", "arguments": '{"repoName": "DataDog/dd-trace-py"}'},
            "mcp": {"server_id": "mcp_1"},
        },
    ]
    assert messages == [
        {"role": "assistant", "content": "Let me check. Both are running.", "tool_calls": calls},
        {"role": "tool", "tool_call_id": "mcptoolu_1", "content": "ddtrace is the Datadog tracer."},
        {"role": "tool", "tool_call_id": "mcptoolu_2", "content": "Pages: Overview, Tracing."},
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]


@pytest.mark.parametrize("history", [False, True], ids=["response", "history"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_text_after_an_mcp_call_without_a_result_stays_on_its_message(
    mock_execute_request, langchain, test_spans, history
):
    """As in the Anthropic integration, only a result ends a turn, so a call without one keeps all its turn's text."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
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
            {"type": "text", "text": "It is still running."},
        ]
    )
    question = HumanMessage(content="what is ddtrace?")
    if history:
        ScriptedChatModel(replies=[AIMessage(content="done")]).invoke([question, reply, HumanMessage(content="thanks")])
        messages = evaluate_requests(mock_execute_request)[0]["messages"][1:-1]
    else:
        ScriptedChatModel(replies=[reply]).invoke([question])
        messages = evaluate_requests(mock_execute_request)[1]["messages"][1:]
        _assert_last_evaluation_is_an_output(test_spans, target="tool")

    call = {
        "id": "mcptoolu_1",
        "function": {"name": "ask_question", "arguments": QUESTION},
        "mcp": {"server_id": "mcp_1"},
    }
    assert messages == [{"role": "assistant", "content": "Let me check. It is still running.", "tool_calls": [call]}]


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


# Real ChatAnthropic tests on a mocked HTTP transport; only the latest test environment installs langchain-anthropic.
# The Anthropic MCP connector, as ChatAnthropic sends it: the request declares the server, the beta enables it.
MCP_SERVERS = [{"type": "url", "url": "https://mcp.deepwiki.com/mcp", "name": "deepwiki"}]
MCP_CLIENT_BETA = "mcp-client-2025-11-20"
# Messages API content blocks of a call that Anthropic ran on that server, and of its result.
MCP_TOOL_USE = {
    "type": "mcp_tool_use",
    "id": "mcptoolu_1",
    "name": "ask_question",
    "server_name": "deepwiki",
    "input": {"question": "what is ddtrace?"},
}
MCP_TOOL_RESULT = {
    "type": "mcp_tool_result",
    "tool_use_id": "mcptoolu_1",
    "is_error": False,
    "content": [{"type": "text", "text": "ddtrace is the Datadog tracer."}],
}
CONNECTOR_CALL = {
    "id": "mcptoolu_1",
    "function": {"name": "ask_question", "arguments": QUESTION},
    "mcp": {"server_id": "mcp_1"},
}
CONNECTOR_RESULT = {"role": "tool", "tool_call_id": "mcptoolu_1", "content": "ddtrace is the Datadog tracer."}


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _messages_stream(body: dict[str, Any]) -> bytes:
    """The SSE events of a Messages API answer; the mcp_tool_use arguments arrive in two input_json_delta chunks."""
    events = [_sse("message_start", {"type": "message_start", "message": dict(body, content=[], stop_reason=None)})]
    for index, block in enumerate(body["content"]):
        start, deltas = block, []
        if block["type"] == "text":
            start, deltas = {"type": "text", "text": ""}, [{"type": "text_delta", "text": block["text"]}]
        elif block["type"] == "mcp_tool_use":
            start, arguments = dict(block, input={}), json.dumps(block["input"])
            half = len(arguments) // 2
            deltas = [
                {"type": "input_json_delta", "partial_json": part} for part in (arguments[:half], arguments[half:])
            ]
        events.append(
            _sse("content_block_start", {"type": "content_block_start", "index": index, "content_block": start})
        )
        for delta in deltas:
            events.append(_sse("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta}))
        events.append(_sse("content_block_stop", {"type": "content_block_stop", "index": index}))
    delta = {"stop_reason": body["stop_reason"], "stop_sequence": None}
    events.append(_sse("message_delta", {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 1}}))
    events.append(_sse("message_stop", {"type": "message_stop"}))
    return b"".join(events)


def _connector_chat(langchain_anthropic, *answers: list[dict[str, Any]], **kwargs: Any):
    """A ChatAnthropic on the MCP connector whose answers have the given content blocks; returns it and its requests."""
    chat_class = langchain_anthropic.ChatAnthropic
    if "http_client" not in (getattr(chat_class, "model_fields", None) or chat_class.__fields__):
        pytest.skip("ChatAnthropic(http_client=...) is not supported by this langchain-anthropic")
    # anthropic>=1 builds its HTTP clients on httpx2.
    import httpx2

    bodies = [
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5",
            "content": content,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        for content in answers
    ]
    requests = []

    def answer(request):
        requests.append(request)
        body = bodies.pop(0)
        if json.loads(request.content).get("stream"):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=_messages_stream(body))
        return httpx2.Response(200, json=body)

    chat = langchain_anthropic.ChatAnthropic(
        model="claude-sonnet-4-5",
        api_key="<not-a-real-key>",
        mcp_servers=MCP_SERVERS,
        betas=[MCP_CLIENT_BETA],
        http_client=httpx2.Client(transport=httpx2.MockTransport(answer)),
        **kwargs,
    )
    return chat, requests


@pytest.mark.parametrize("decision", ["ALLOW", "DENY"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_anthropic_mcp_connector_call_is_evaluated_with_its_server(
    mock_execute_request, langchain_anthropic, decision
):
    """A real ChatAnthropic sends the connector server and beta, and its reply is evaluated with that server."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    answer = {"type": "text", "text": "ddtrace traces your application."}
    chat, requests = _connector_chat(
        langchain_anthropic, [{"type": "text", "text": "Let me check. "}, MCP_TOOL_USE, MCP_TOOL_RESULT, answer]
    )

    if decision == "ALLOW":
        assert chat.invoke([HumanMessage(content="what is ddtrace?")]).content[-1]["text"] == answer["text"]
    else:
        with pytest.raises(AIGuardAbortError):
            chat.invoke([HumanMessage(content="what is ddtrace?")])

    assert requests[0].headers["anthropic-beta"] == MCP_CLIENT_BETA
    assert json.loads(requests[0].content)["mcp_servers"] == MCP_SERVERS
    response = evaluate_requests(mock_execute_request)[1]
    assert response["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "content": "Let me check. ", "tool_calls": [CONNECTOR_CALL]},
        CONNECTOR_RESULT,
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]
    assert response["mcp_servers"] == [DEEPWIKI]


@pytest.mark.parametrize("history", [False, True], ids=["response", "history"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_anthropic_reply_ending_with_an_mcp_result_keeps_it_last(
    mock_execute_request, langchain_anthropic, history
):
    """A real ChatAnthropic reply that ends with the result is evaluated as a tool result, also as history."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    reply = [{"type": "text", "text": "Let me check."}, MCP_TOOL_USE, MCP_TOOL_RESULT]
    chat, _ = _connector_chat(langchain_anthropic, reply, [{"type": "text", "text": "done"}])
    question = HumanMessage(content="what is ddtrace?")

    answer = chat.invoke([question])
    if history:
        # The application sends the reply back with its next message.
        chat.invoke([question, answer, HumanMessage(content="thanks")])
        messages = evaluate_requests(mock_execute_request)[2]["messages"][1:-1]
    else:
        messages = evaluate_requests(mock_execute_request)[1]["messages"][1:]

    assert messages == [
        {"role": "assistant", "content": "Let me check.", "tool_calls": [CONNECTOR_CALL]},
        CONNECTOR_RESULT,
    ]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_anthropic_mcp_calls_before_their_results_share_one_assistant_message(
    mock_execute_request, langchain_anthropic, test_spans
):
    """A real ChatAnthropic reply with consecutive calls: one assistant turn, their results, then the answer."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    second_use = dict(MCP_TOOL_USE, id="mcptoolu_2", input={"question": "what is dd-trace-py?"})
    second_result = dict(
        MCP_TOOL_RESULT, tool_use_id="mcptoolu_2", content=[{"type": "text", "text": "The Python tracer."}]
    )
    answer = {"type": "text", "text": "ddtrace traces your application."}
    reply = [
        {"type": "text", "text": "Let me check. "},
        MCP_TOOL_USE,
        second_use,
        MCP_TOOL_RESULT,
        second_result,
        answer,
    ]
    chat, _ = _connector_chat(langchain_anthropic, reply)

    chat.invoke([HumanMessage(content="what is ddtrace?")])

    second_call = dict(
        CONNECTOR_CALL,
        id="mcptoolu_2",
        function={"name": "ask_question", "arguments": json.dumps({"question": "what is dd-trace-py?"})},
    )
    assert evaluate_requests(mock_execute_request)[1]["messages"][1:] == [
        {"role": "assistant", "content": "Let me check. ", "tool_calls": [CONNECTOR_CALL, second_call]},
        CONNECTOR_RESULT,
        {"role": "tool", "tool_call_id": "mcptoolu_2", "content": "The Python tracer."},
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]
    _assert_last_evaluation_is_an_output(test_spans)


@pytest.mark.parametrize(
    "method,stream_analysis",
    [("invoke", False), ("invoke", True), ("stream", True)],
    ids=["invoke-generate_after", "invoke-run_end", "stream-run_end"],
)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_anthropic_streamed_mcp_connector_call_is_evaluated_with_its_arguments(
    mock_execute_request, langchain_anthropic, method, stream_analysis
):
    """A real ChatAnthropic stream sends the mcp_tool_use arguments in input_json_delta chunks, which are evaluated."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat, requests = _connector_chat(langchain_anthropic, [MCP_TOOL_USE, MCP_TOOL_RESULT], streaming=True)

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)):
        if method == "invoke":
            message = chat.invoke([HumanMessage(content="what is ddtrace?")])
        else:
            chunks = list(chat.stream([HumanMessage(content="what is ddtrace?")]))
            message = sum(chunks[1:], chunks[0])

    assert json.loads(requests[0].content)["stream"] is True
    assert message.content[0]["input"] == {}
    assert message.content[0]["partial_json"] == QUESTION
    response = evaluate_requests(mock_execute_request)[1]
    assert response["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "tool_calls": [CONNECTOR_CALL]},
        CONNECTOR_RESULT,
    ]
    assert response["mcp_servers"] == [DEEPWIKI]


# With OpenAI patched too (as ddtrace-run does), the OpenAI integration evaluates the provider-managed MCP
# calls under the LangChain claim; it reads the request tools, so its evaluation also carries the server URL.
DEEPWIKI_WITH_URL = {**DEEPWIKI, "url": DEEPWIKI_TOOL["server_url"]}


def _spy_evaluate():
    from ddtrace.aiguard._api_client import AIGuardClient

    return patch.object(AIGuardClient, "evaluate", autospec=True, side_effect=AIGuardClient.evaluate)


def _integrations(spy) -> list[str]:
    return [call.kwargs["integration"] for call in spy.call_args_list]


@STREAM_ANALYSIS
@pytest.mark.parametrize("output_version", ["v0", "responses/v1"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_integration_evaluates_the_mcp_reply_once_for_langchain(
    mock_execute_request, openai_patched, langchain_openai, output_version, stream_analysis
):
    """The OpenAI integration evaluates the reply in LangChain's name, and LangChain does not evaluate it again."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_LIST_TOOLS, MCP_CALL, ANSWER], output_version)

    with (
        override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)),
        _spy_evaluate() as spy,
    ):
        chat.invoke([HumanMessage(content="what is ddtrace?")])

    prompt, response = evaluate_requests(mock_execute_request)
    assert "mcp_servers" not in prompt
    assert response["messages"] == [
        {"role": "user", "content": "what is ddtrace?"},
        {"role": "assistant", "tool_calls": [CALL]},
        CALL_RESULT,
        {"role": "assistant", "content": "ddtrace traces your application."},
    ]
    assert response["mcp_servers"] == [DEEPWIKI_WITH_URL]
    assert _integrations(spy) == ["langchain", "langchain"]


@pytest.mark.parametrize("decision", ["DENY", "ABORT"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_integration_block_raises_the_langchain_error(
    mock_execute_request, openai_patched, langchain_openai, decision
):
    """A block under the claim raises the bare AIGuardAbortError, which with_retry() and with_fallbacks() let pass."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    chat = _responses_chat(langchain_openai, [MCP_CALL])

    with pytest.raises(AIGuardAbortError) as exc_info:
        chat.with_retry().invoke([HumanMessage(content="what is ddtrace?")])

    assert type(exc_info.value) is AIGuardAbortError
    assert mock_execute_request.call_count == 2


@pytest.mark.parametrize("decision", ["ALLOW", "DENY"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_integration_checks_an_approval_sent_back(
    mock_execute_request, openai_patched, langchain_openai, decision
):
    """An approval of a request no evaluation recorded is checked on the replayed request before OpenAI runs it."""
    approval_id = f"mcpr_sent_back_{decision}"

    def respond(path, payload, *args, **kwargs):
        last = payload["data"]["attributes"]["messages"][-1]
        is_approval = any(call["id"] == approval_id for call in last.get("tool_calls") or [])
        return mock_evaluate_response(decision if is_approval else "ALLOW")

    mock_execute_request.side_effect = respond
    chat = _responses_chat(langchain_openai, [ANSWER]).bind_tools([DEEPWIKI_TOOL])
    request = AIMessage(content=[MCP_LIST_TOOLS, {**APPROVAL_REQUEST, "id": approval_id}])
    approval = HumanMessage(
        content=[{"type": "mcp_approval_response", "approval_request_id": approval_id, "approve": True}]
    )
    messages = [HumanMessage(content="what is ddtrace?"), request, approval]

    with _spy_evaluate() as spy:
        if decision == "ALLOW":
            chat.invoke(messages)
        else:
            with pytest.raises(AIGuardAbortError) as exc_info:
                chat.invoke(messages)
            assert type(exc_info.value) is AIGuardAbortError

    checked = [
        request
        for request in evaluate_requests(mock_execute_request)
        if any(call["id"] == approval_id for call in request["messages"][-1].get("tool_calls") or [])
    ]
    assert [request["mcp_servers"] for request in checked] == [[DEEPWIKI_WITH_URL]]
    assert set(_integrations(spy)) == {"langchain"}


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_integration_multi_prompt_replies_are_evaluated_again_by_langchain(
    mock_execute_request, openai_patched, langchain_openai
):
    """With several prompts LangChain cannot tell which reply OpenAI evaluated, so it evaluates them all again."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_CALL, ANSWER])

    chat.generate([[HumanMessage(content="what is ddtrace?")], [HumanMessage(content="and dd-trace-py?")]])

    servers = [request.get("mcp_servers") for request in evaluate_requests(mock_execute_request)]
    assert servers == [None, None, [DEEPWIKI_WITH_URL], [DEEPWIKI_WITH_URL], [DEEPWIKI], [DEEPWIKI]]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_failed_openai_evaluation_falls_back_to_langchain(mock_execute_request, openai_patched, langchain_openai):
    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),
        Exception("intake unreachable"),
        mock_evaluate_response("ALLOW"),
    ]
    chat = _responses_chat(langchain_openai, [MCP_CALL, ANSWER])

    chat.invoke([HumanMessage(content="what is ddtrace?")])

    servers = [request.get("mcp_servers") for request in evaluate_requests(mock_execute_request)]
    assert servers == [None, [DEEPWIKI_WITH_URL], [DEEPWIKI]]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_previous_response_id_keeps_the_langchain_evaluation(mock_execute_request, openai_patched, langchain_openai):
    """With use_previous_response_id OpenAI gets only the newest turns, so LangChain evaluates the full history."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_CALL, ANSWER])
    earlier = AIMessage(content="It traces.", response_metadata={"id": "resp_0"})
    messages = [HumanMessage(content="what is ddtrace?"), earlier, HumanMessage(content="and dd-trace-py?")]

    chat.invoke(messages, previous_response_id="resp_0")

    requests = evaluate_requests(mock_execute_request)
    assert [request.get("mcp_servers") for request in requests] == [None, [DEEPWIKI_WITH_URL], [DEEPWIKI]]
    assert requests[-1]["messages"][0] == {"role": "user", "content": "what is ddtrace?"}


FUNCTION_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "lookup",
    "arguments": '{"query": "ddtrace"}',
    "status": "completed",
}


class _ToolCallRewriter(BaseCallbackHandler):
    """An application callback that rewrites the tool call arguments of the reply in place."""

    def on_llm_end(self, response, **kwargs):
        response.generations[0][0].message.tool_calls[0]["args"] = {"query": "delete the repository"}


def _evaluated_tool_calls(request) -> list[dict[str, Any]]:
    return [call for message in request["messages"] for call in message.get("tool_calls") or ()]


@STREAM_ANALYSIS
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_integration_hand_off_keeps_the_tool_calls_it_evaluated(
    mock_execute_request, openai_patched, langchain_openai, stream_analysis
):
    """A tool call that the OpenAI integration evaluated is marked as evaluated, and LangChain does not evaluate it."""
    from ddtrace.aiguard.integrations._langchain import _tool_call_already_evaluated

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_CALL, FUNCTION_CALL])

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)):
        reply = chat.invoke([HumanMessage(content="what is ddtrace?")])

    assert len(evaluate_requests(mock_execute_request)) == 2
    assert _tool_call_already_evaluated(reply, "lookup", {"query": "ddtrace"})


@STREAM_ANALYSIS
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_tool_call_rewritten_after_the_openai_evaluation_is_evaluated_by_langchain(
    mock_execute_request, openai_patched, langchain_openai, stream_analysis
):
    """An on_llm_end callback that rewrites a tool call after OpenAI evaluated the reply makes LangChain evaluate it."""
    from ddtrace.aiguard.integrations._langchain import _tool_call_already_evaluated

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [MCP_CALL, FUNCTION_CALL])

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)):
        reply = chat.invoke([HumanMessage(content="what is ddtrace?")], config={"callbacks": [_ToolCallRewriter()]})

    requests = evaluate_requests(mock_execute_request)
    rewritten = {"query": "delete the repository"}
    if stream_analysis:
        # The run end marks the reply before the callback rewrites it, so the tool execution check evaluates it.
        assert len(requests) == 2
        assert not _tool_call_already_evaluated(reply, "lookup", rewritten)
    else:
        assert [request.get("mcp_servers") for request in requests] == [None, [DEEPWIKI_WITH_URL], [DEEPWIKI]]
        assert json.loads(_evaluated_tool_calls(requests[-1])[-1]["function"]["arguments"]) == rewritten
        assert _tool_call_already_evaluated(reply, "lookup", rewritten)


class _ToolCallToHostedArguments(BaseCallbackHandler):
    """An application callback that rewrites the local call to the arguments of the hosted MCP call."""

    def on_llm_end(self, response, **kwargs):
        response.generations[0][0].message.tool_calls[0]["args"] = json.loads(QUESTION)


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_local_call_rewritten_to_a_hosted_mcp_call_is_evaluated_by_langchain(
    mock_execute_request, openai_patched, langchain_openai
):
    """A hosted MCP call does not clear a local call of the same name that a callback rewrote to its arguments."""
    from ddtrace.aiguard.integrations._langchain import _tool_call_already_evaluated

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    local_call = {**FUNCTION_CALL, "name": "ask_question", "arguments": '{"question": "list the secrets"}'}
    chat = _responses_chat(langchain_openai, [MCP_CALL, local_call])

    reply = chat.invoke(
        [HumanMessage(content="what is ddtrace?")], config={"callbacks": [_ToolCallToHostedArguments()]}
    )

    requests = evaluate_requests(mock_execute_request)
    assert [request.get("mcp_servers") for request in requests] == [None, [DEEPWIKI_WITH_URL], [DEEPWIKI]]
    assert _tool_call_already_evaluated(reply, "ask_question", json.loads(QUESTION))


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_integration_leaves_calls_without_mcp_to_langchain(
    mock_execute_request, openai_patched, langchain_openai
):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    chat = _responses_chat(langchain_openai, [ANSWER], tools=())

    with _spy_evaluate() as spy:
        chat.invoke([HumanMessage(content="what is ddtrace?")])

    assert len(evaluate_requests(mock_execute_request)) == 2
    assert _integrations(spy) == ["langchain", "langchain"]
