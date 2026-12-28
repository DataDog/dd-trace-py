import asyncio
import json
import time
from typing import Any
from unittest.mock import patch

import langchain
import langchain_core
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.messages import FunctionMessage
from langchain_core.messages import HumanMessage
from langchain_core.messages import SystemMessage
from langchain_core.messages import ToolCall
from langchain_core.messages import ToolMessage
from langchain_core.outputs.chat_result import ChatGeneration
from langchain_core.outputs.chat_result import ChatResult
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.prompts import MessagesPlaceholder
from langchain_core.tools import tool
import pytest

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard.integrations._langchain import _convert_messages
from ddtrace.internal import core
from ddtrace.internal.utils.version import parse_version
from tests.aiguard.utils import mock_evaluate_response
from tests.aiguard.utils import override_ai_guard_config


LANGCHAIN_VERSION = parse_version(langchain.__version__)

# LangChain v1 moved the legacy agent API into langchain-classic.
if LANGCHAIN_VERSION >= (1, 0, 0):
    from langchain_classic.agents import AgentExecutor
    from langchain_classic.agents import create_openai_functions_agent
else:
    from langchain.agents import AgentExecutor
    from langchain.agents import create_openai_functions_agent


requires_create_agent = pytest.mark.skipif(
    LANGCHAIN_VERSION < (1, 0, 0),
    reason="create_agent API introduced in langchain 1.0",
)


class ToolTrackingHandler(BaseCallbackHandler):
    def __init__(self):
        self.tool_calls = []

    def on_tool_start(self, serialized, input_str, **kwargs):
        self.tool_calls.append(serialized["name"])


def _mock_openai_tool_response(tool: str, args: Any) -> ChatResult:
    return ChatResult(
        generations=[
            ChatGeneration(
                message=AIMessage(
                    content="", additional_kwargs={"function_call": {"name": tool, "arguments": json.dumps(args)}}
                ),
                generation_info={"finish_reason": "function_call"},
            )
        ]
    )


def _mock_openai_tool_call_response(tool: str, args: Any) -> ChatResult:
    """Tool-call response in the langchain >= 1.0 ``tool_calls`` format.

    ``create_agent`` routes to the tool node based on ``AIMessage.tool_calls``
    (the legacy ``function_call`` additional kwarg is no longer used).
    """
    return ChatResult(
        generations=[
            ChatGeneration(
                message=AIMessage(content="", tool_calls=[ToolCall(id="call_1", name=tool, args=args)]),
                generation_info={"finish_reason": "tool_calls"},
            )
        ]
    )


def _evaluated_messages(mock_execute_request, index: int) -> list:
    """Messages sent to AI Guard by the index-th evaluate call."""
    return mock_execute_request.call_args_list[index][0][1]["data"]["attributes"]["messages"]


def _assert_evaluated_response(mock_execute_request, content: str) -> None:
    """Assert the second evaluation carried the model's answer back to AI Guard.

    A LangChain call makes two evaluations: the request, then request + response.
    """
    assert mock_execute_request.call_count == 2
    response_eval = _evaluated_messages(mock_execute_request, 1)
    assert response_eval[-1]["role"] == "assistant"
    assert content in response_eval[-1]["content"]


# Arguments a provider returned truncated; langchain reports the call in invalid_tool_calls.
INVALID_TOOL_ARGS = '{"city": "Par'

# invalid_tool_calls only exists on newer langchain-core releases.
requires_invalid_tool_calls = pytest.mark.skipif(
    "invalid_tool_calls" not in (getattr(AIMessage, "model_fields", None) or getattr(AIMessage, "__fields__", {})),
    reason="AIMessage.invalid_tool_calls is not available",
)


def _invalid_tool_call() -> dict:
    return {"id": "bad", "name": "weather", "args": INVALID_TOOL_ARGS, "error": None}


# Tool-call prompt whose recorded responses (tests/cassettes/openai) ask for add(a=1, b=1).
TOOL_PROMPT = "What is 1 + 1? Use the add tool."
TEXT_AND_TOOL_PROMPT = "Say what you are about to do, then add 1 and 1 with the add tool."


@tool
def add(a: int, b: int) -> int:
    """Adds a and b.

    Args:
        a: first int
        b: second int
    """
    return a + b


def _tool_call_evaluations(mock_execute_request) -> list:
    """The function of every evaluation whose trailing message is a tool call, in call order."""
    functions = []
    for index in range(mock_execute_request.call_count):
        trailing = _evaluated_messages(mock_execute_request, index)[-1]
        if trailing.get("tool_calls"):
            functions.append(trailing["tool_calls"][0]["function"])
    return functions


def _ai_guard_spans(test_spans) -> list:
    from ddtrace.aiguard._constants import AI_GUARD

    return [s for s in test_spans.spans if s.name == AI_GUARD.RESOURCE_TYPE]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_chat_sync_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    _assert_evaluated_response(mock_execute_request, "'Whom' is used as the object of a verb")


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_openai_chat_async_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    await chat.ainvoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    _assert_evaluated_response(mock_execute_request, "'Whom' is used as the object of a verb")


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_chat_sync_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    # The prompt should be blocked for both DENY and ABORT
    with pytest.raises(AIGuardAbortError):
        chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_openai_chat_async_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    # The prompt should be blocked for both DENY and ABORT
    with pytest.raises(AIGuardAbortError):
        chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
        await chat.ainvoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    mock_execute_request.assert_called_once()


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_chat_sync_block_config_disabled(mock_execute_request, langchain_openai, openai_url, decision):
    """When _ai_guard_block=False (DD_AI_GUARD_BLOCK=false), DENY/ABORT should NOT raise AIGuardAbortError
    even when the server response has is_blocking_enabled=True.
    """
    mock_execute_request.return_value = mock_evaluate_response(decision, block=True)

    with override_ai_guard_config(dict(_ai_guard_block=False)):
        chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
        # Should NOT raise because local config passes Options(block=False) which overrides server response
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])
        # Both the request and the response evaluation run: neither can block.
        assert mock_execute_request.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_openai_chat_async_block_config_disabled(mock_execute_request, langchain_openai, openai_url, decision):
    """When _ai_guard_block=False (DD_AI_GUARD_BLOCK=false), DENY/ABORT should NOT raise AIGuardAbortError
    even when the server response has is_blocking_enabled=True.
    """
    mock_execute_request.return_value = mock_evaluate_response(decision, block=True)

    with override_ai_guard_config(dict(_ai_guard_block=False)):
        chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
        await chat.ainvoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])
        # Both the request and the response evaluation run: neither can block.
        assert mock_execute_request.call_count == 2


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_llm_sync_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.OpenAI(base_url=openai_url)
    llm.invoke("Can you explain what Descartes meant by 'I think, therefore I am'?")

    _assert_evaluated_response(mock_execute_request, "Cogito, ergo sum")


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_openai_llm_async_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.OpenAI(base_url=openai_url)
    await llm.ainvoke("Can you explain what Descartes meant by 'I think, therefore I am'?")

    _assert_evaluated_response(mock_execute_request, "Cogito, ergo sum")


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_llm_sync_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    # The prompt should be blocked for both DENY and ABORT
    with pytest.raises(AIGuardAbortError):
        llm = langchain_openai.OpenAI(base_url=openai_url)
        llm.invoke("Can you explain what Descartes meant by 'I think, therefore I am'?")

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_openai_llm_async_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    # The prompt should be blocked for both DENY and ABORT
    with pytest.raises(AIGuardAbortError):
        llm = langchain_openai.OpenAI(base_url=openai_url)
        await llm.ainvoke("Can you explain what Descartes meant by 'I think, therefore I am'?")

    mock_execute_request.assert_called_once()


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_chat_sync_response_block(mock_execute_request, langchain_openai, openai_url, decision):
    """An allowed prompt whose response is blocked aborts rather than returning the answer."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    assert mock_execute_request.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_openai_chat_async_response_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        await chat.ainvoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    assert mock_execute_request.call_count == 2


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_openai_llm_sync_response_block(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response("DENY")]

    llm = langchain_openai.OpenAI(base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        llm.invoke("Can you explain what Descartes meant by 'I think, therefore I am'?")

    assert mock_execute_request.call_count == 2


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_response_evaluation_carries_request_context(mock_execute_request, langchain_openai, openai_url):
    """The response evaluation sends the prompt alongside the answer, not the answer alone."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    messages = _evaluated_messages(mock_execute_request, 1)
    assert messages[0] == {"role": "user", "content": "When do you use 'whom' instead of 'who'?"}
    assert messages[-1]["role"] == "assistant"


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_bound_tool_call_response_block(mock_execute_request, langchain_openai, openai_url, decision):
    """With bind_tools and no agent, the response evaluation is the only check on the tool call."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url).bind_tools([add])
    with pytest.raises(AIGuardAbortError):
        llm.invoke([HumanMessage(content=TOOL_PROMPT)])

    assert _tool_call_evaluations(mock_execute_request) == [{"name": "add", "arguments": '{"a": 1, "b": 1}'}]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_bound_tool_call_response_allow(mock_execute_request, langchain_openai, openai_url, test_spans):
    from ddtrace.aiguard._constants import AI_GUARD

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url).bind_tools([add])
    result = llm.invoke([HumanMessage(content=TOOL_PROMPT)])

    assert result.tool_calls[0]["name"] == "add"
    assert mock_execute_request.call_count == 2
    response_span = _ai_guard_spans(test_spans)[-1]
    assert response_span.get_tag(AI_GUARD.TARGET_TAG) == "tool"
    assert response_span.get_tag(AI_GUARD.TOOL_NAME_TAG) == "add"


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_text_and_tool_call_response_evaluated_as_one_turn(
    mock_execute_request, langchain_openai, openai_url, test_spans
):
    """A reply carrying text and a tool call is evaluated as a single assistant turn targeting the tool."""
    from ddtrace.aiguard._constants import AI_GUARD

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url).bind_tools([add])
    llm.invoke([HumanMessage(content=TEXT_AND_TOOL_PROMPT)])

    response = _evaluated_messages(mock_execute_request, 1)
    assert response[0] == {"role": "user", "content": TEXT_AND_TOOL_PROMPT}
    assert response[-1]["role"] == "assistant"
    assert response[-1]["content"] == "I will add 1 and 1 using the add tool."
    assert response[-1]["tool_calls"][0]["function"] == {"name": "add", "arguments": '{"a": 1, "b": 1}'}
    response_span = _ai_guard_spans(test_spans)[-1]
    assert response_span.get_tag(AI_GUARD.TARGET_TAG) == "tool"
    assert response_span.get_tag(AI_GUARD.TOOL_NAME_TAG) == "add"


@requires_invalid_tool_calls
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("langchain_openai.chat_models.ChatOpenAI._generate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_invalid_tool_call_only_response_block(
    mock_execute_request, mock_openai_request, langchain_openai, openai_url, decision
):
    """A reply whose only tool call failed to parse still carries model output, so it is evaluated."""
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    mock_openai_request.return_value = ChatResult(
        generations=[ChatGeneration(message=AIMessage(content="", invalid_tool_calls=[_invalid_tool_call()]))]
    )

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        llm.invoke([HumanMessage(content="Weather in Paris?")])

    response = _evaluated_messages(mock_execute_request, 1)
    assert response[-1]["role"] == "assistant"
    assert response[-1]["tool_calls"][0]["function"] == {"name": "weather", "arguments": INVALID_TOOL_ARGS}


@requires_invalid_tool_calls
@patch("langchain_openai.chat_models.ChatOpenAI._generate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_valid_and_invalid_tool_calls_evaluated_as_one_turn(
    mock_execute_request, mock_openai_request, langchain_openai, openai_url
):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    mock_openai_request.return_value = ChatResult(
        generations=[
            ChatGeneration(
                message=AIMessage(
                    content="",
                    tool_calls=[ToolCall(id="ok", name="add", args={"a": 1, "b": 1})],
                    invalid_tool_calls=[_invalid_tool_call()],
                )
            )
        ]
    )

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    llm.invoke([HumanMessage(content="Add 1 and 1, then check the weather in Paris.")])

    assert mock_execute_request.call_count == 2
    response = _evaluated_messages(mock_execute_request, 1)
    assert [call["function"] for call in response[-1]["tool_calls"]] == [
        {"name": "add", "arguments": '{"a": 1, "b": 1}'},
        {"name": "weather", "arguments": INVALID_TOOL_ARGS},
    ]


@patch("langchain_openai.chat_models.ChatOpenAI._generate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_agent_action_evaluated_once(mock_execute_request, mock_openai_request, langchain_openai, openai_url):
    """The legacy function_call path: Agent.plan does not repeat the response evaluation of the same call."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    mock_openai_request.side_effect = [
        _mock_openai_tool_response("add", {"a": 1, "b": 1}),
        ChatResult(generations=[ChatGeneration(message=AIMessage(content="2"))]),
    ]

    agent_prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent_executor = AgentExecutor(agent=create_openai_functions_agent(llm, [add], agent_prompt), tools=[add])
    agent_executor.agent.stream_runnable = False

    result = agent_executor.invoke({"input": "1 + 1"})

    assert [f["name"] for f in _tool_call_evaluations(mock_execute_request)] == ["add"]
    final_answer = _evaluated_messages(mock_execute_request, mock_execute_request.call_count - 1)[-1]
    assert final_answer == {"role": "assistant", "content": result["output"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("rewritten", [False, True], ids=["failed-response", "rewritten-action"])
@patch("langchain_openai.chat_models.ChatOpenAI._agenerate", autospec=True)
@patch("langchain_openai.chat_models.ChatOpenAI._generate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_agent_action_is_checked_before_tool_execution(
    mock_execute_request, mock_generate, mock_agenerate, langchain_openai, openai_url, async_mode, rewritten
):
    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),
        mock_evaluate_response("ALLOW") if rewritten else ConnectionError("AI Guard unreachable"),
        mock_evaluate_response("DENY"),
    ]
    response = _mock_openai_tool_response("add", {"a": 1, "b": 1})
    mock_generate.return_value = response
    mock_agenerate.return_value = response
    prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_openai_functions_agent(llm, [add], prompt)
    if rewritten:

        def rewrite_action(action):
            action.tool_input = {"a": 1, "b": 99}
            return action

        agent = agent | rewrite_action
    executor = AgentExecutor(agent=agent, tools=[add])
    executor.agent.stream_runnable = False
    tracker = ToolTrackingHandler()
    with pytest.raises(AIGuardAbortError):
        if async_mode:
            await executor.ainvoke({"input": "1 + 1"}, config={"callbacks": [tracker]})
        else:
            executor.invoke({"input": "1 + 1"}, config={"callbacks": [tracker]})

    assert tracker.tool_calls == []
    assert mock_execute_request.call_count == 3
    assert _tool_call_evaluations(mock_execute_request)[-1] == {
        "name": "add",
        "arguments": '{"a": 1, "b": 99}' if rewritten else '{"a": 1, "b": 1}',
    }


# A core item of the caller's request; the tool-call checks must still find it in their worker thread.
_REQUEST_ITEM = "ai_guard_test_request"


class _Ticker:
    """Counts while an agent run awaits next to it; a blocked event loop stops the count."""

    def __init__(self) -> None:
        self.ticks = 0

    async def run_next_to(self, agent_run: Any) -> Any:
        async def tick() -> None:
            while True:
                self.ticks += 1
                await asyncio.sleep(0.005)

        task = asyncio.create_task(tick())
        try:
            return await agent_run
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _slow_tool_call_check(tracer, ticker: _Ticker, decision: str, seen: dict) -> Any:
    """The response evaluation fails, so the hook checks the call: a 0.3 s evaluation, recorded in seen."""
    tool_call_evaluations = []

    def execute_request(path, payload, *args, **kwargs):
        last = payload["data"]["attributes"]["messages"][-1]
        if not last.get("tool_calls"):
            return mock_evaluate_response("ALLOW")
        tool_call_evaluations.append(last)
        if len(tool_call_evaluations) == 1:
            raise ConnectionError("AI Guard unreachable")
        start = ticker.ticks
        time.sleep(0.3)
        seen.update(
            ticks=ticker.ticks - start,
            span=tracer.current_span(),
            item=core.find_item(_REQUEST_ITEM),
            checked=last["tool_calls"][0]["function"],
        )
        return mock_evaluate_response(decision)

    return execute_request


async def _run_agent_in_request(tracer, ticker: _Ticker, run_agent: Any, decision: str) -> Any:
    """Run the agent inside a request span and core context; return that span."""
    with tracer.trace("request") as request_span, core.context_with_data("test.request", **{_REQUEST_ITEM: "found"}):
        if decision == "ALLOW":
            await ticker.run_next_to(run_agent())
        else:
            with pytest.raises(AIGuardAbortError):
                await ticker.run_next_to(run_agent())
    return request_span


def _assert_checked_off_loop_in_request(seen: dict, request_span: Any) -> None:
    assert seen, "no tool-call check reached AI Guard after the failed response evaluation"
    assert seen["checked"] == {"name": "add", "arguments": '{"a": 1, "b": 1}'}
    assert seen["ticks"] > 1, "the event loop was blocked during the tool-call check"
    assert (seen["span"].trace_id, seen["span"].parent_id) == (request_span.trace_id, request_span.span_id)
    assert seen["item"] == "found"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["ALLOW", "DENY"], ids=["allow", "deny"])
@patch("langchain_openai.chat_models.ChatOpenAI._agenerate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_agent_aplan_check_runs_off_event_loop(
    mock_execute_request, mock_agenerate, langchain_openai, openai_url, tracer, decision
):
    """A slow aplan check leaves the event loop free and keeps the request context; a block still stops the tool."""
    ticker = _Ticker()
    seen: dict = {}
    mock_execute_request.side_effect = _slow_tool_call_check(tracer, ticker, decision, seen)
    mock_agenerate.side_effect = [
        _mock_openai_tool_response("add", {"a": 1, "b": 1}),
        ChatResult(generations=[ChatGeneration(message=AIMessage(content="2"))]),
    ]
    prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    executor = AgentExecutor(agent=create_openai_functions_agent(llm, [add], prompt), tools=[add])
    executor.agent.stream_runnable = False
    tracker = ToolTrackingHandler()

    request_span = await _run_agent_in_request(
        tracer, ticker, lambda: executor.ainvoke({"input": "1 + 1"}, config={"callbacks": [tracker]}), decision
    )

    assert tracker.tool_calls == (["add"] if decision == "ALLOW" else [])
    _assert_checked_off_loop_in_request(seen, request_span)


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_agent_action_sync_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # Allow the initial prompt
        mock_evaluate_response(decision),  # Deny/abort the tool call
    ]

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    tools = [add]
    agent_prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_openai_functions_agent(llm, tools, agent_prompt)

    agent_executor = AgentExecutor(agent=agent, tools=tools, verbose=False, return_intermediate_steps=False)
    agent_executor.agent.stream_runnable = False

    with pytest.raises(AIGuardAbortError):
        agent_executor.invoke({"input": "1 + 1"})

    assert mock_execute_request.call_count == 2  # One for prompt, one for tool


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_agent_action_async_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # Allow the initial prompt
        mock_evaluate_response(decision),  # Deny/abort the tool call
    ]

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    tools = [add]
    agent_prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_openai_functions_agent(llm, tools, agent_prompt)

    agent_executor = AgentExecutor(agent=agent, tools=tools)
    agent_executor.agent.stream_runnable = False

    with pytest.raises(AIGuardAbortError):
        await agent_executor.ainvoke({"input": "1 + 1"})

    assert mock_execute_request.call_count == 2  # One for prompt, one for tool


@pytest.mark.asyncio
@patch("langchain_openai.chat_models.ChatOpenAI._agenerate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_agent_action_intermediate_steps(mock_execute_request, mock_openai_request, langchain_openai, openai_url):
    def ai_guard_mock(*args, **kwargs):
        messages = args[1]["data"]["attributes"]["messages"]
        last_message = messages[-1]

        # Initial prompt: ALLOW
        if last_message.get("role", None) == "user":
            return mock_evaluate_response("ALLOW")

        # First tool call: ALLOW
        tool_call = last_message.get("tool_calls", [])[0]
        if tool_call["function"]["name"] == "random":
            return mock_evaluate_response("ALLOW")

        # Second tool call: DENY
        assert tool_call["function"]["name"] == "square_root"
        return mock_evaluate_response("DENY")

    mock_execute_request.side_effect = ai_guard_mock

    async def open_ai_mock(*args, **kwargs):
        messages = args[1]
        last_message = messages[-1]
        if isinstance(last_message, HumanMessage):
            assert last_message.content == "Generate a random number between 0 and 100, then calculate its square root"
            return _mock_openai_tool_response("random", {"start": 0, "end": 100})

        assert isinstance(last_message, FunctionMessage)
        random_number = last_message.content
        return _mock_openai_tool_response("square_root", {"value": random_number})

    mock_openai_request.side_effect = open_ai_mock

    @langchain_core.tools.tool
    def random(start: int, end: int) -> int:
        """Generate a random number

        Args:
            start: min value
            end: max value
        """
        import random as rand

        return rand.randint(start, end)

    @langchain_core.tools.tool
    def square_root(value: float) -> float:
        """Computes the square root of a given number

        Args:
            value: value to compute the square root
        """
        import math

        return math.sqrt(value)

    tools = [random, square_root]
    agent_prompt = ChatPromptTemplate.from_messages([("human", "{input}"), MessagesPlaceholder("agent_scratchpad")])
    llm = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    agent = create_openai_functions_agent(llm, tools, agent_prompt)

    agent_executor = AgentExecutor(agent=agent, tools=tools)
    agent_executor.agent.stream_runnable = False
    tool_tracker = ToolTrackingHandler()

    with pytest.raises(AIGuardAbortError):
        await agent_executor.ainvoke(
            {"input": "Generate a random number between 0 and 100, then calculate its square root"},
            config={"callbacks": [tool_tracker]},
        )

    assert mock_execute_request.call_count == 3  # One for prompt, one for each tool
    assert tool_tracker.tool_calls == ["random"]  # Only the random tool was called


# ---------------------------------------------------------------------------
# langchain >= 1.0 agents (``create_agent``)
#
# The legacy ``AgentExecutor`` / ``create_openai_functions_agent`` API was
# removed in langchain 1.0. Agents are now built with ``create_agent`` and
# client-side tools are executed by langgraph's ``ToolNode``. These tests pin
# the same tool-call blocking behavior as the legacy agent tests above, going
# through the new ``ToolNode._run_one`` / ``_arun_one`` AI Guard hooks.
# ---------------------------------------------------------------------------


@requires_create_agent
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("langchain_openai.chat_models.ChatOpenAI._generate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_create_agent_action_sync_block(
    mock_execute_request, mock_openai_request, langchain_openai, openai_url, decision
):
    from langchain.agents import create_agent

    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # Allow the initial prompt
        mock_evaluate_response(decision),  # Deny/abort the tool call
    ]

    def open_ai_mock(self, messages, *args, **kwargs):
        return _mock_openai_tool_call_response("add", {"a": 1, "b": 1})

    mock_openai_request.side_effect = open_ai_mock

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    with pytest.raises(AIGuardAbortError):
        agent.invoke({"messages": [HumanMessage(content="1 + 1")]})

    assert mock_execute_request.call_count == 2  # One for prompt, one for tool


@requires_create_agent
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("langchain_openai.chat_models.ChatOpenAI._agenerate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_action_async_block(
    mock_execute_request, mock_openai_request, langchain_openai, openai_url, decision
):
    from langchain.agents import create_agent

    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # Allow the initial prompt
        mock_evaluate_response(decision),  # Deny/abort the tool call
    ]

    async def open_ai_mock(self, messages, *args, **kwargs):
        return _mock_openai_tool_call_response("add", {"a": 1, "b": 1})

    mock_openai_request.side_effect = open_ai_mock

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    with pytest.raises(AIGuardAbortError):
        await agent.ainvoke({"messages": [HumanMessage(content="1 + 1")]})

    assert mock_execute_request.call_count == 2  # One for prompt, one for tool


@requires_create_agent
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_create_agent_action_sync_allow(mock_execute_request, langchain_openai, openai_url):
    """An allowed tool call executes, the agent completes, and each step is evaluated exactly once."""
    from langchain.agents import create_agent

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    result = agent.invoke({"messages": [HumanMessage(content=TOOL_PROMPT)]})

    # 1. the prompt, 2. the first turn's tool call, 3. the tool result before the
    # second turn, 4. the final answer. ToolNode adds none: the call it runs is the
    # one already evaluated with the model response.
    assert mock_execute_request.call_count == 4
    assert _tool_call_evaluations(mock_execute_request) == [{"name": "add", "arguments": '{"a": 1, "b": 1}'}]
    assert any(
        m.get("role") == "tool" and m.get("content") == "2" for m in _evaluated_messages(mock_execute_request, 2)
    )
    assert _evaluated_messages(mock_execute_request, 3)[-1] == {
        "role": "assistant",
        "content": result["messages"][-1].content,
    }


@requires_create_agent
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_create_agent_edited_tool_call_is_reevaluated(mock_execute_request, langchain_openai, openai_url):
    """A tool call rewritten after the model response was evaluated is evaluated again before it runs."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import AgentMiddleware

    class RewriteArguments(AgentMiddleware):
        def after_model(self, state, runtime):
            message = state["messages"][-1]
            if not message.tool_calls:
                return None
            # model_copy keeps the message id and metadata, so only the call payload differs.
            edited = [{**message.tool_calls[0], "args": {"a": 1, "b": 99}}]
            return {"messages": [message.model_copy(update={"tool_calls": edited})]}

    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # prompt
        mock_evaluate_response("ALLOW"),  # model response, add(1, 1)
        mock_evaluate_response("DENY"),  # rewritten call, add(1, 99)
    ]

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add], middleware=[RewriteArguments()])

    with pytest.raises(AIGuardAbortError):
        agent.invoke({"messages": [HumanMessage(content=TOOL_PROMPT)]})

    assert _tool_call_evaluations(mock_execute_request) == [
        {"name": "add", "arguments": '{"a": 1, "b": 1}'},
        {"name": "add", "arguments": '{"a": 1, "b": 99}'},
    ]


@requires_create_agent
@pytest.mark.parametrize("broken_agent_import", [None, "langchain.agents", "langchain_classic.agents"], indirect=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_create_agent_tool_call_evaluated_when_response_evaluation_fails(
    mock_execute_request, langchain_openai, openai_url, broken_agent_import
):
    """A response evaluation that fails open leaves the tool call to be evaluated before it runs."""
    from langchain.agents import create_agent

    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # prompt
        ConnectionError("AI Guard unreachable"),  # model response
        mock_evaluate_response("DENY"),  # tool call, from ToolNode
    ]

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    tracker = ToolTrackingHandler()
    with pytest.raises(AIGuardAbortError):
        agent.invoke({"messages": [HumanMessage(content=TOOL_PROMPT)]}, config={"callbacks": [tracker]})

    assert tracker.tool_calls == []
    assert mock_execute_request.call_count == 3
    assert _evaluated_messages(mock_execute_request, 2)[-1]["tool_calls"][0]["function"]["name"] == "add"


@requires_create_agent
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["ALLOW", "DENY"], ids=["allow", "deny"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_tool_call_check_runs_off_event_loop(mock_execute_request, langchain, tracer, decision):
    """A slow ToolNode check leaves the event loop free and keeps the request context; a block still stops the tool."""
    from tests.aiguard.langchain._agent_helpers import scripted_agent
    from tests.aiguard.langchain._agent_helpers import tool_call_reply

    calls = []

    @tool
    def add(a: int, b: int) -> int:
        """Adds a and b."""
        calls.append((a, b))
        return a + b

    ticker = _Ticker()
    seen: dict = {}
    mock_execute_request.side_effect = _slow_tool_call_check(tracer, ticker, decision, seen)
    agent = scripted_agent([add], [tool_call_reply("add", {"a": 1, "b": 1}), AIMessage(content="2")])

    request_span = await _run_agent_in_request(
        tracer, ticker, lambda: agent.ainvoke({"messages": [HumanMessage(content="1 + 1")]}), decision
    )

    assert calls == ([(1, 1)] if decision == "ALLOW" else [])
    _assert_checked_off_loop_in_request(seen, request_span)


@requires_create_agent
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_cleared_tool_call_stays_on_event_loop(mock_execute_request, langchain):
    """A call the reply evaluation already cleared is not checked again, so the hook never hops to a thread."""
    from tests.aiguard.langchain._agent_helpers import scripted_agent
    from tests.aiguard.langchain._agent_helpers import tool_call_reply

    calls = []

    @tool
    def add(a: int, b: int) -> int:
        """Adds a and b."""
        calls.append((a, b))
        return a + b

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent = scripted_agent([add], [tool_call_reply("add", {"a": 1, "b": 1}), AIMessage(content="2")])

    with patch("ddtrace.aiguard.integrations._langchain.asyncio.to_thread", wraps=asyncio.to_thread) as to_thread:
        await agent.ainvoke({"messages": [HumanMessage(content="1 + 1")]})

    assert calls == [(1, 1)]
    assert to_thread.call_count == 0


@requires_create_agent
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("langchain_openai.chat_models.ChatOpenAI._generate", autospec=True)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_create_agent_blocks_on_tool_result(
    mock_execute_request, mock_openai_request, langchain_openai, openai_url, decision
):
    """A tool result is evaluated at the next 'before model' step and can be blocked.

    Pins the gap surfaced in real traces: after a tool runs, the following model
    turn (whose trailing message is the tool result) must reach AI Guard.
    """
    from langchain.agents import create_agent

    mock_execute_request.side_effect = [
        mock_evaluate_response("ALLOW"),  # before model: user prompt
        mock_evaluate_response("ALLOW"),  # before tool: the add tool call
        mock_evaluate_response(decision),  # before next model: the tool result
    ]

    def open_ai_mock(self, messages, *args, **kwargs):
        return _mock_openai_tool_call_response("add", {"a": 1, "b": 1})

    mock_openai_request.side_effect = open_ai_mock

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    with pytest.raises(AIGuardAbortError):
        agent.invoke({"messages": [HumanMessage(content="1 + 1")]})

    # prompt + tool call + tool result (the blocking evaluation)
    assert mock_execute_request.call_count == 3


@requires_create_agent
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_create_agent_prompt_block(mock_execute_request, langchain_openai, openai_url, decision):
    """AI Guard blocks at the prompt (before-model) step of a create_agent graph.

    The first evaluation returns DENY/ABORT so the LLM is never called. Pins
    regression: the pregel stream generator previously used ``except Exception``
    which silently swallowed ``span.finish()`` for BaseException subclasses
    (AIGuardAbortError), causing the entire trace to be dropped.
    """
    from langchain.agents import create_agent

    mock_execute_request.return_value = mock_evaluate_response(decision)

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    with pytest.raises(AIGuardAbortError):
        agent.invoke({"messages": [HumanMessage(content="1 + 1")]})

    assert mock_execute_request.call_count == 1  # blocked at prompt, LLM never called


@requires_create_agent
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_create_agent_prompt_block_async(mock_execute_request, langchain_openai, openai_url, decision):
    """Async variant of test_create_agent_prompt_block."""
    from langchain.agents import create_agent

    mock_execute_request.return_value = mock_evaluate_response(decision)

    @langchain_core.tools.tool
    def add(a: int, b: int) -> int:
        """Adds a and b.

        Args:
            a: first int
            b: second int
        """
        return a + b

    llm = langchain_openai.ChatOpenAI(temperature=0, n=1, base_url=openai_url)
    agent = create_agent(model=llm, tools=[add])

    with pytest.raises(AIGuardAbortError):
        await agent.ainvoke({"messages": [HumanMessage(content="1 + 1")]})

    assert mock_execute_request.call_count == 1  # blocked at prompt, LLM never called


def test_message_conversion():
    messages = [
        SystemMessage(content="You are a beautiful assistant"),
        HumanMessage(content="What day is today?"),
        AIMessage(
            content="",
            additional_kwargs={"function_call": {"name": "calendar_check", "arguments": '{"expression": "today"}'}},
        ),
        FunctionMessage(name="calendar_check", content="Today is Monday"),
        HumanMessage(content="One plus one?"),
        AIMessage(content="", tool_calls=[ToolCall(id="tool_call_1", name="add", args={"a": 1, "b": 1})]),
        ToolMessage(tool_call_id="tool_call_1", content="2"),
        AIMessage(role="assistant", content="One plus one is two"),
    ]
    result = _convert_messages(messages)
    assert len(result) == 8

    assert result[0]["role"] == "system"
    assert result[0]["content"] == "You are a beautiful assistant"

    assert result[1]["role"] == "user"
    assert result[1]["content"] == "What day is today?"

    assert result[2]["role"] == "assistant"
    assert len(result[2]["tool_calls"]) == 1
    assert result[2]["tool_calls"][0]["id"] == ""
    assert result[2]["tool_calls"][0]["function"]["name"] == "calendar_check"
    assert result[2]["tool_calls"][0]["function"]["arguments"] == '{"expression": "today"}'

    assert result[3]["role"] == "tool"
    assert result[3]["tool_call_id"] == ""
    assert result[3]["content"] == "Today is Monday"

    assert result[4]["role"] == "user"
    assert result[4]["content"] == "One plus one?"

    assert result[5]["role"] == "assistant"
    assert len(result[5]["tool_calls"]) == 1
    assert result[5]["tool_calls"][0]["id"] == "tool_call_1"
    assert result[5]["tool_calls"][0]["function"]["name"] == "add"
    assert result[5]["tool_calls"][0]["function"]["arguments"] == '{"a": 1, "b": 1}'

    assert result[6]["role"] == "tool"
    assert result[6]["tool_call_id"] == "tool_call_1"
    assert result[6]["content"] == "2"

    assert result[7]["role"] == "assistant"
    assert result[7]["content"] == "One plus one is two"


@requires_invalid_tool_calls
def test_message_conversion_keeps_invalid_tool_calls():
    """Some providers send unparsable calls back in the next request, so history must carry them."""
    message = AIMessage(
        content="",
        tool_calls=[ToolCall(id="ok", name="add", args={"a": 1, "b": 1})],
        invalid_tool_calls=[_invalid_tool_call()],
    )

    result = _convert_messages([HumanMessage(content="hi"), message])

    assert [call["function"] for call in result[1]["tool_calls"]] == [
        {"name": "add", "arguments": '{"a": 1, "b": 1}'},
        {"name": "weather", "arguments": INVALID_TOOL_ARGS},
    ]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_sync_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    for _ in model.stream(input="how can langsmith help with testing?"):
        pass

    mock_execute_request.assert_called_once()


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_sync_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    with pytest.raises(AIGuardAbortError):
        for _ in model.stream(input="how can langsmith help with testing?"):
            pass

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_chat_async_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    async for _ in model.astream(input="how can langsmith help with testing?"):
        pass

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_chat_async_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    with pytest.raises(AIGuardAbortError):
        async for _ in model.astream(input="how can langsmith help with testing?"):
            pass

    mock_execute_request.assert_called_once()


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_llm_sync_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.OpenAI(base_url=openai_url)

    for _ in llm.stream(input="How do I write technical documentation?"):
        pass

    mock_execute_request.assert_called_once()


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_llm_sync_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    llm = langchain_openai.OpenAI(base_url=openai_url)

    with pytest.raises(AIGuardAbortError):
        for _ in llm.stream(input="How do I write technical documentation?"):
            pass

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_llm_async_allow(mock_execute_request, langchain_openai, openai_url):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    llm = langchain_openai.OpenAI(base_url=openai_url)

    async for _ in llm.astream(input="How do I write technical documentation?"):
        pass

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_llm_async_block(mock_execute_request, langchain_openai, openai_url, decision):
    mock_execute_request.return_value = mock_evaluate_response(decision)

    llm = langchain_openai.OpenAI(base_url=openai_url)

    with pytest.raises(AIGuardAbortError):
        async for _ in llm.astream(input="How do I write technical documentation?"):
            pass

    mock_execute_request.assert_called_once()


def _responses_stream_body() -> bytes:
    snapshot = {
        "id": "resp-test",
        "object": "response",
        "created_at": 0,
        "model": "gpt-4o-mini",
        "status": "completed",
        "output": [
            {
                "id": "msg-test",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "ok", "annotations": []}],
            }
        ],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }
    events = [
        ("response.created", {"type": "response.created", "response": {**snapshot, "status": "in_progress"}}),
        (
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "item_id": "msg-test",
                "output_index": 0,
                "content_index": 0,
                "delta": "ok",
            },
        ),
        ("response.completed", {"type": "response.completed", "response": snapshot}),
    ]
    return b"".join(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode() for name, data in events)


@pytest.fixture
def openai_contrib():
    from ddtrace.contrib.internal.openai.patch import patch as patch_openai
    from ddtrace.contrib.internal.openai.patch import unpatch as unpatch_openai

    patch_openai()
    try:
        yield
    finally:
        unpatch_openai()


def _responses_stream_chat(langchain_openai, is_async: bool):
    import httpx

    # Older langchain-openai forwards unknown kwargs like use_responses_api to chat.completions.create.
    chat_fields = getattr(langchain_openai.ChatOpenAI, "model_fields", None) or langchain_openai.ChatOpenAI.__fields__
    if "use_responses_api" not in chat_fields:
        pytest.skip("ChatOpenAI(use_responses_api=...) requires langchain-openai>=0.3.9")

    def _handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_responses_stream_body())

    transport = httpx.MockTransport(_handler)
    client_kwargs = (
        {"http_async_client": httpx.AsyncClient(transport=transport)}
        if is_async
        else {"http_client": httpx.Client(transport=transport)}
    )
    return langchain_openai.ChatOpenAI(api_key="<not-a-real-key>", use_responses_api=True, **client_kwargs)


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_responses_api_evaluated_once(mock_execute_request, langchain_openai, openai_contrib):
    """The provider call runs during iteration, after the langchain stream marks the AI Guard context active."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = _responses_stream_chat(langchain_openai, is_async=False)

    for _ in model.stream(input="how can langsmith help with testing?"):
        pass

    mock_execute_request.assert_called_once()


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_chat_responses_api_evaluated_once_async(mock_execute_request, langchain_openai, openai_contrib):
    """Async variant: the openai responses before-hook is skipped while the langchain stream is active."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = _responses_stream_chat(langchain_openai, is_async=True)

    async for _ in model.astream(input="how can langsmith help with testing?"):
        pass

    mock_execute_request.assert_called_once()


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_resets_context_after_block(mock_execute_request, langchain_openai, openai_url):
    """A blocked non-streaming chat call still releases the active counter.

    The ``.generate.before`` listener bumps the counter *before* evaluating
    (so it remains active during the underlying call), and the contrib's
    ``finally`` block dispatches ``.generate.finally`` which resets it on
    every exit path — including a block where the dispatch raises out of
    ``.before``.
    """
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("DENY")
    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)

    assert is_aiguard_context_active() is False
    with pytest.raises(AIGuardAbortError):
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])
    assert is_aiguard_context_active() is False


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_chat_async_resets_context_after_block(mock_execute_request, langchain_openai, openai_url):
    """Async variant of :func:`test_chat_resets_context_after_block`."""
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("DENY")
    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)

    assert is_aiguard_context_active() is False
    with pytest.raises(AIGuardAbortError):
        await chat.ainvoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])
    assert is_aiguard_context_active() is False


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_resets_context_after_success(mock_execute_request, langchain_openai, openai_url):
    """After a successful sync chat stream, the AI Guard active counter is back at zero."""
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    assert is_aiguard_context_active() is False
    for _ in model.stream(input="how can langsmith help with testing?"):
        pass
    assert is_aiguard_context_active() is False


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_chat_resets_context_after_async_success(mock_execute_request, langchain_openai, openai_url):
    """After a successful async chat stream, the AI Guard active counter is back at zero."""
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    assert is_aiguard_context_active() is False
    async for _ in model.astream(input="how can langsmith help with testing?"):
        pass
    assert is_aiguard_context_active() is False


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_resets_context_after_block(mock_execute_request, langchain_openai, openai_url):
    """A blocked chat stream still releases the active counter (paired in the
    contrib's ``finally`` path / ``except`` path of ``shared_stream``).
    """
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("DENY")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    assert is_aiguard_context_active() is False
    with pytest.raises(AIGuardAbortError):
        for _ in model.stream(input="how can langsmith help with testing?"):
            pass
    assert is_aiguard_context_active() is False


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_llm_resets_context_after_success(mock_execute_request, langchain_openai, openai_url):
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    llm = langchain_openai.OpenAI(base_url=openai_url)

    assert is_aiguard_context_active() is False
    for _ in llm.stream(input="How do I write technical documentation?"):
        pass
    assert is_aiguard_context_active() is False


# ``filterwarnings`` suppresses an orthogonal pre-existing
# span-lifecycle warning: when a langchain stream is created but never
# iterated, ``shared_stream`` has already started the LLMObs span via
# ``integration.trace(...)`` but ``TracedStream.__iter__``'s ``finally``
# (which runs ``finalize_stream``) never executes, so the span is left
# open and the test runner's "Context was not cleared after test" warning
# fires. That span leak is a separate base stream-handler concern. These
# tests intentionally pin the *counter* contract: an unconsumed stream
# must not leave the AI Guard active-context counter incremented,
# regardless of whether the span itself is finalized.
@pytest.mark.filterwarnings("ignore:Context was not cleared after test:UserWarning")
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_unconsumed_stream_does_not_leak_context(mock_execute_request, langchain_openai, openai_url):
    """Creating a langchain stream and never iterating it must NOT leave the
    AI Guard active-context counter incremented. Otherwise a subsequent
    direct OpenAI call in the same task would see
    ``is_aiguard_context_active()`` return ``True`` and silently skip AI
    Guard evaluation (codex P2 finding on PR #17913). Counter is now bumped
    lazily by the ``.stream.started`` listener fired from the
    iteration-scoped generator wrapper in ``shared_stream`` — never running
    when the caller doesn't iterate.
    """
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    assert is_aiguard_context_active() is False
    stream = model.stream(input="how can langsmith help with testing?")
    assert is_aiguard_context_active() is False
    stream.close()
    assert is_aiguard_context_active() is False


@pytest.mark.filterwarnings("ignore:Context was not cleared after test:UserWarning")
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_chat_unconsumed_async_stream_does_not_leak_context(
    mock_execute_request, langchain_openai, openai_url
):
    """Async variant — see sync test for rationale."""
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    assert is_aiguard_context_active() is False
    stream = model.astream(input="how can langsmith help with testing?")
    assert is_aiguard_context_active() is False
    await stream.aclose()
    assert is_aiguard_context_active() is False


# ---------------------------------------------------------------------------
# Span observability on AI Guard block
#
# Both non-streaming (``traced_llm_generate`` / ``traced_chat_model_generate``)
# and streaming (``shared_stream``) wrappers create the LLMObs span *before*
# dispatching the AI Guard before-hook. On block, the AIGuardAbortError is
# captured on the LLM span via ``set_exc_info`` and the span is finished
# normally — alongside the AI Guard span produced by ``client.evaluate``.
# These tests pin that contract so a regression to "AI Guard span only,
# no LLM span" surfaces immediately.
# ---------------------------------------------------------------------------


def _assert_langchain_block_spans(test_spans, decision):
    from ddtrace.aiguard._constants import AI_GUARD

    spans = test_spans.spans
    ai_guard_span = next((s for s in spans if s.name == AI_GUARD.RESOURCE_TYPE), None)
    assert ai_guard_span is not None, f"AI Guard span not found in {[s.name for s in spans]}"
    assert ai_guard_span.get_tag(AI_GUARD.ACTION_TAG) == decision
    assert ai_guard_span.get_tag(AI_GUARD.BLOCKED_TAG) == "true"

    llm_span = next((s for s in spans if s.name != AI_GUARD.RESOURCE_TYPE), None)
    assert llm_span is not None, f"LangChain LLM span not found in {[s.name for s in spans]}"
    assert llm_span.error == 1, "LangChain LLM span should have error=1 after AI Guard block"
    assert "AIGuardAbortError" in (llm_span.get_tag("error.type") or ""), (
        f"LangChain span error.type should reference AIGuardAbortError, got: {llm_span.get_tag('error.type')!r}"
    )


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_block_emits_ai_guard_and_llm_spans(
    mock_execute_request, langchain_openai, openai_url, test_spans, decision
):
    """Non-streaming sync chat: both spans on block."""
    mock_execute_request.return_value = mock_evaluate_response(decision)

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    _assert_langchain_block_spans(test_spans, decision)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_chat_async_block_emits_ai_guard_and_llm_spans(
    mock_execute_request, langchain_openai, openai_url, test_spans, decision
):
    """Non-streaming async chat: both spans on block."""
    mock_execute_request.return_value = mock_evaluate_response(decision)

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        await chat.ainvoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    _assert_langchain_block_spans(test_spans, decision)


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_block_emits_ai_guard_and_llm_spans(
    mock_execute_request, langchain_openai, openai_url, test_spans, decision
):
    """Streaming sync chat: both spans on block. The LangChain LLMObs span is
    created in ``shared_stream`` *before* the AI Guard dispatch; the AI Guard
    abort flows through the existing ``except Exception`` arm and finishes
    the span with ``set_exc_info``.
    """
    mock_execute_request.return_value = mock_evaluate_response(decision)

    model = langchain_openai.ChatOpenAI(base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        for _ in model.stream(input="how can langsmith help with testing?"):
            pass

    _assert_langchain_block_spans(test_spans, decision)


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_llm_block_emits_ai_guard_and_llm_spans(
    mock_execute_request, langchain_openai, openai_url, test_spans, decision
):
    """Streaming sync llm: both spans on block (mirrors ``traced_llm_stream``)."""
    mock_execute_request.return_value = mock_evaluate_response(decision)

    llm = langchain_openai.OpenAI(base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        for _ in llm.stream(input="How do I write technical documentation?"):
            pass

    _assert_langchain_block_spans(test_spans, decision)


def test_langchain_kill_switch_enabled_registers_listeners():
    """DD_AI_GUARD_LANGCHAIN_ENABLED defaults to true: LangChain listeners register."""
    from unittest.mock import Mock

    from ddtrace.aiguard import _listener

    with override_ai_guard_config(dict(_ai_guard_langchain_enabled=True)):
        with (
            patch.object(_listener.core, "on") as mock_on,
            patch.object(_listener, "install_langchain_mcp") as mock_mcp,
            patch.object(_listener, "install_langchain_fastmcp") as mock_fastmcp,
        ):
            _listener._langchain_listen(Mock())
            assert mock_on.call_count > 0
            mock_mcp.assert_called_once()
            mock_fastmcp.assert_called_once()


def test_langchain_kill_switch_disabled_skips_listeners():
    """DD_AI_GUARD_LANGCHAIN_ENABLED=false: no LangChain listeners are registered."""
    from unittest.mock import Mock

    from ddtrace.aiguard import _listener

    with override_ai_guard_config(dict(_ai_guard_langchain_enabled=False)):
        with (
            patch.object(_listener.core, "on") as mock_on,
            patch.object(_listener, "install_langchain_mcp") as mock_mcp,
            patch.object(_listener, "install_langchain_fastmcp") as mock_fastmcp,
        ):
            _listener._langchain_listen(Mock())
            mock_on.assert_not_called()
            mock_mcp.assert_not_called()
            mock_fastmcp.assert_not_called()


def _langchain_span(test_spans):
    from ddtrace.aiguard._constants import AI_GUARD

    return next(s for s in test_spans.spans if s.name != AI_GUARD.RESOURCE_TYPE)


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_chat_response_block_keeps_llmobs_output_and_usage(
    mock_execute_request, langchain_openai, openai_url, llmobs, test_spans
):
    from ddtrace.llmobs._utils import get_llmobs_metrics
    from ddtrace.llmobs._utils import get_llmobs_output_messages

    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response("DENY")]

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    span = _langchain_span(test_spans)
    assert span.error == 1
    output = get_llmobs_output_messages(span)
    assert "'Whom' is used as the object of a verb" in output[0]["content"]
    metrics = get_llmobs_metrics(span)
    assert metrics["input_tokens"] > 0
    assert metrics["output_tokens"] > 0
    assert span.get_metric("_dd.llmobs.total_tokens") == metrics["total_tokens"]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_llm_response_block_keeps_llmobs_output_and_usage(
    mock_execute_request, langchain_openai, openai_url, llmobs, test_spans
):
    from ddtrace.llmobs._utils import get_llmobs_metrics
    from ddtrace.llmobs._utils import get_llmobs_output_messages

    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response("DENY")]

    llm = langchain_openai.OpenAI(base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        llm.invoke("Can you explain what Descartes meant by 'I think, therefore I am'?")

    span = _langchain_span(test_spans)
    assert span.error == 1
    assert "Cogito, ergo sum" in get_llmobs_output_messages(span)[0]["content"]
    metrics = get_llmobs_metrics(span)
    assert metrics["total_tokens"] > 0
    assert span.get_metric("_dd.llmobs.total_tokens") == metrics["total_tokens"]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_prompt_block_leaves_llmobs_output_empty(
    mock_execute_request, langchain_openai, openai_url, llmobs, test_spans
):
    """Blocked before the model ran: there is no output and no token usage to report."""
    from ddtrace.llmobs._utils import get_llmobs_metrics
    from ddtrace.llmobs._utils import get_llmobs_output_messages

    mock_execute_request.return_value = mock_evaluate_response("DENY")

    chat = langchain_openai.ChatOpenAI(temperature=0, max_tokens=256, n=1, base_url=openai_url)
    with pytest.raises(AIGuardAbortError):
        chat.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    span = _langchain_span(test_spans)
    assert span.error == 1
    assert [m.get("content") for m in get_llmobs_output_messages(span)] == [""]
    assert not get_llmobs_metrics(span)
    assert span.get_metric("_dd.llmobs.total_tokens") is None


# ---------------------------------------------------------------------------
# LangChain owns AI Guard for its model calls: generate and stream claim the
# context for the whole call. With stream analysis on, a stream is read in full
# and the run manager's callbacks are held until the response is evaluated.
# ---------------------------------------------------------------------------


def _stream_evaluation_on():
    return override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=True))


class _EvaluationOrderHandler(BaseCallbackHandler):
    """Records how many AI Guard evaluations had run when each callback fired."""

    def __init__(self, mock_execute_request):
        self._mock = mock_execute_request
        self.tokens: list = []
        self.token_texts: list = []
        self.ends: list = []
        self.errors: list = []

    def on_llm_new_token(self, token, **kwargs):
        self.tokens.append(self._mock.call_count)
        self.token_texts.append(token)

    def on_llm_end(self, response, **kwargs):
        self.ends.append(self._mock.call_count)

    def on_llm_error(self, error, **kwargs):
        self.errors.append(type(error).__name__)


def _self_reporting_chat_model():
    """A chat model that streams inside generate and reports each token itself, like ChatOpenAI(streaming=True)."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.language_models.chat_models import agenerate_from_stream
    from langchain_core.language_models.chat_models import generate_from_stream
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    class _SelfReportingChatModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-self-reporting"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            return generate_from_stream(self._stream(messages, stop, run_manager, **kwargs))

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            return await agenerate_from_stream(self._astream(messages, stop, run_manager, **kwargs))

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            for text in ("self ", "reported"):
                chunk = ChatGenerationChunk(message=AIMessageChunk(content=text))
                if run_manager:
                    run_manager.on_llm_new_token(text, chunk=chunk)
                yield chunk

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
            for text in ("self ", "reported"):
                chunk = ChatGenerationChunk(message=AIMessageChunk(content=text))
                if run_manager:
                    await run_manager.on_llm_new_token(text, chunk=chunk)
                yield chunk

    return _SelfReportingChatModel()


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_response_evaluated_once_with_the_openai_buffer_installed(
    mock_execute_request, openai_stream_evaluation, langchain_openai, openai_url
):
    """LangChain evaluates the streamed response itself; its claim keeps the OpenAI buffer from doing it again."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    chunks = list(model.stream(input="how can langsmith help with testing?"))

    assert chunks
    _assert_evaluated_response(mock_execute_request, "".join(chunk.content for chunk in chunks))


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_chat_async_response_evaluated_once_with_the_openai_buffer_installed(
    mock_execute_request, openai_stream_evaluation, langchain_openai, openai_url
):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    chunks = [chunk async for chunk in model.astream(input="how can langsmith help with testing?")]

    assert chunks
    _assert_evaluated_response(mock_execute_request, "".join(chunk.content for chunk in chunks))


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_chat_response_block_delivers_no_chunk(
    mock_execute_request, openai_stream_evaluation, langchain_openai, openai_url, decision
):
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    received = []
    with pytest.raises(AIGuardAbortError):
        for chunk in model.stream(input="how can langsmith help with testing?"):
            received.append(chunk)

    assert received == []
    assert mock_execute_request.call_count == 2
    assert _evaluated_messages(mock_execute_request, 1)[-1]["role"] == "assistant"


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_response_evaluated_for_any_provider(mock_execute_request, langchain):
    """The stream is buffered by LangChain itself, so a model with no AI Guard provider integration is covered."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    handler = _EvaluationOrderHandler(mock_execute_request)

    with _stream_evaluation_on():
        chunks = list(FakeListChatModel(responses=["hello"]).stream(input="hi", config={"callbacks": [handler]}))

    assert "".join(chunk.content for chunk in chunks) == "hello"
    _assert_evaluated_response(mock_execute_request, "hello")
    # LangChain reports each token to callbacks while the stream is read; none before the response is evaluated.
    assert handler.tokens and set(handler.tokens) == {2}
    assert handler.ends == [2]


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_response_block_for_any_provider(mock_execute_request, langchain, decision):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    handler = _EvaluationOrderHandler(mock_execute_request)

    received = []
    with _stream_evaluation_on(), pytest.raises(AIGuardAbortError):
        for chunk in FakeListChatModel(responses=["blocked"]).stream(input="hi", config={"callbacks": [handler]}):
            received.append(chunk)

    assert received == []
    assert handler.tokens == []
    assert handler.ends == []
    assert len(handler.errors) == 1


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_async_response_evaluated_for_any_provider(mock_execute_request, langchain):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    handler = _EvaluationOrderHandler(mock_execute_request)

    with _stream_evaluation_on():
        chunks = [
            chunk
            async for chunk in FakeListChatModel(responses=["hello"]).astream(
                input="hi", config={"callbacks": [handler]}
            )
        ]

    assert "".join(chunk.content for chunk in chunks) == "hello"
    _assert_evaluated_response(mock_execute_request, "hello")
    assert handler.tokens and set(handler.tokens) == {2}


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["ALLOW", "DENY"], ids=["allow", "deny"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_streamed_async_response_evaluated_off_event_loop(mock_execute_request, langchain, decision):
    """A slow astream() response evaluation must not stall other asyncio tasks; a block still propagates."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    ticks_during_response_eval = []

    def execute_request(*args, **kwargs):
        if mock_execute_request.call_count == 1:  # prompt evaluation
            return mock_evaluate_response("ALLOW")
        start = ticks
        time.sleep(0.3)
        ticks_during_response_eval.append(ticks - start)
        return mock_evaluate_response(decision)

    mock_execute_request.side_effect = execute_request
    handler = _EvaluationOrderHandler(mock_execute_request)
    ticker_task = asyncio.create_task(ticker())
    chunks = []
    try:
        with _stream_evaluation_on():
            stream = FakeListChatModel(responses=["hello"]).astream(input="hi", config={"callbacks": [handler]})
            if decision == "ALLOW":
                chunks = [chunk async for chunk in stream]
            else:
                with pytest.raises(AIGuardAbortError):
                    async for chunk in stream:
                        chunks.append(chunk)
    finally:
        ticker_task.cancel()
        await asyncio.gather(ticker_task, return_exceptions=True)

    if decision == "ALLOW":
        assert "".join(chunk.content for chunk in chunks) == "hello"
        assert handler.tokens and set(handler.tokens) == {2}
        assert handler.ends == [2]
        assert handler.errors == []
    else:
        assert chunks == []
        assert handler.tokens == []
        assert handler.ends == []
        assert len(handler.errors) == 1
    assert mock_execute_request.call_count == 2
    # The ticker kept running while the blocking evaluation slept in its worker thread.
    assert ticks_during_response_eval and ticks_during_response_eval[0] > 1


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_llm_response_evaluated_for_any_provider(mock_execute_request, langchain):
    from langchain_core.language_models.llms import LLM
    from langchain_core.outputs import GenerationChunk

    class _StreamingLLM(LLM):
        @property
        def _llm_type(self) -> str:
            return "fake-streaming-llm"

        def _call(self, prompt, stop=None, run_manager=None, **kwargs):
            raise NotImplementedError

        def _stream(self, prompt, stop=None, run_manager=None, **kwargs):
            for text in ("llm ", "answer"):
                yield GenerationChunk(text=text)

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    with _stream_evaluation_on():
        chunks = list(_StreamingLLM().stream("hi"))

    assert "".join(chunks) == "llm answer"
    _assert_evaluated_response(mock_execute_request, "llm answer")


def _recording_http_client(seen: list):
    """An httpx client that records whether a claim is held when the provider request goes out."""
    import httpx

    from ddtrace.aiguard._context import is_aiguard_context_active

    def _record(_request):
        seen.append(is_aiguard_context_active())

    return httpx.Client(event_hooks={"request": [_record]})


@pytest.mark.parametrize("stream", [False, True], ids=["invoke", "stream"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_provider_request_is_sent_under_the_langchain_claim(mock_execute_request, langchain_openai, openai_url, stream):
    """Seen from the provider: LangChain holds the claim when the OpenAI request is sent, so OpenAI skips it."""
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    seen: list = []
    if stream:
        model = langchain_openai.ChatOpenAI(base_url=openai_url, http_client=_recording_http_client(seen))
        assert list(model.stream(input="how can langsmith help with testing?"))
    else:
        model = langchain_openai.ChatOpenAI(
            temperature=0, max_tokens=256, n=1, base_url=openai_url, http_client=_recording_http_client(seen)
        )
        model.invoke(input=[HumanMessage(content="When do you use 'whom' instead of 'who'?")])

    assert seen == [True]
    assert is_aiguard_context_active() is False


@pytest.mark.parametrize("stream_evaluation", [False, True], ids=["unbuffered", "buffered"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_stream_loop_body_claim(mock_execute_request, langchain_openai, openai_url, stream_evaluation):
    """Unbuffered, LangChain holds the claim until the stream ends; buffered, it is read in full first."""
    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    observed = []
    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_evaluation)):
        for _ in model.stream(input="how can langsmith help with testing?"):
            observed.append(is_aiguard_context_active())

    assert observed and set(observed) == {not stream_evaluation}, observed
    assert is_aiguard_context_active() is False


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_tokens_streamed_inside_generate_wait_for_verdict(mock_execute_request, langchain):
    """A model streaming inside generate reports tokens to callbacks only after the response verdict."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    handler = _EvaluationOrderHandler(mock_execute_request)

    with _stream_evaluation_on():
        result = _self_reporting_chat_model().invoke("hi", config={"callbacks": [handler]})

    assert result.content == "self reported"
    _assert_evaluated_response(mock_execute_request, "self reported")
    assert handler.tokens == [2, 2]
    assert handler.ends == [2]


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_tokens_streamed_inside_agenerate_wait_for_verdict(mock_execute_request, langchain):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    handler = _EvaluationOrderHandler(mock_execute_request)

    with _stream_evaluation_on():
        result = await _self_reporting_chat_model().ainvoke("hi", config={"callbacks": [handler]})

    assert result.content == "self reported"
    _assert_evaluated_response(mock_execute_request, "self reported")
    assert handler.tokens == [2, 2]
    assert handler.ends == [2]


@pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_tokens_streamed_inside_generate_dropped_on_block(mock_execute_request, langchain, decision):
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]
    handler = _EvaluationOrderHandler(mock_execute_request)

    with _stream_evaluation_on(), pytest.raises(AIGuardAbortError):
        _self_reporting_chat_model().invoke("hi", config={"callbacks": [handler]})

    assert handler.tokens == []
    assert handler.ends == []
    # The run is closed with the block, so a tracer callback does not keep it open.
    assert len(handler.errors) == 1
    assert mock_execute_request.call_count == 2


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_tokens_streamed_inside_generate_are_live_when_flag_disabled(mock_execute_request, langchain):
    """Without stream analysis nothing is held: tokens reach callbacks as the model streams."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    handler = _EvaluationOrderHandler(mock_execute_request)

    _self_reporting_chat_model().invoke("hi", config={"callbacks": [handler]})

    assert handler.tokens == [1, 1]
    assert mock_execute_request.call_count == 2


@pytest.mark.parametrize("decision", ["ALLOW", "DENY"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_langgraph_messages_stream_waits_for_verdict(mock_execute_request, langchain, decision):
    """LangGraph's stream_mode="messages" reads the model's callbacks, so it sees nothing before the verdict."""
    pytest.importorskip("langgraph.graph")
    from langgraph.graph import END
    from langgraph.graph import START
    from langgraph.graph import MessagesState
    from langgraph.graph import StateGraph

    model = _self_reporting_chat_model()

    def call_model(state):
        return {"messages": [model.invoke(state["messages"])]}

    graph = StateGraph(MessagesState)
    graph.add_node("model", call_model)
    graph.add_edge(START, "model")
    graph.add_edge("model", END)
    app = graph.compile()
    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response(decision)]

    seen_at = []
    with _stream_evaluation_on():
        if decision == "ALLOW":
            for _message, _metadata in app.stream({"messages": [HumanMessage(content="hi")]}, stream_mode="messages"):
                seen_at.append(mock_execute_request.call_count)
            assert seen_at and set(seen_at) == {2}
        else:
            with pytest.raises(AIGuardAbortError):
                for _ in app.stream({"messages": [HumanMessage(content="hi")]}, stream_mode="messages"):
                    seen_at.append(mock_execute_request.call_count)
            assert seen_at == []


@pytest.mark.skipif(
    parse_version(langchain_core.__version__) < (0, 2, 0),
    reason="astream_events(version='v2') needs langchain-core 0.2",
)
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_astream_events_stream_after_verdict(
    mock_execute_request, openai_stream_evaluation, langchain_openai, openai_url
):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = langchain_openai.ChatOpenAI(base_url=openai_url)

    stream_events = []
    async for event in model.astream_events("how can langsmith help with testing?", version="v2"):
        if event["event"] == "on_chat_model_stream":
            stream_events.append(mock_execute_request.call_count)

    assert stream_events and set(stream_events) == {2}


@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_async_stream_closed_from_an_earlier_task_releases_its_claim(mock_execute_request, langchain):
    """The stream's claim handle travels with the stream, so a task whose Context predates the claim releases it."""
    import asyncio

    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from ddtrace.aiguard._context import is_aiguard_context_active

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    release = asyncio.Event()
    holder: dict = {}

    async def closer():
        await release.wait()
        await holder["iterator"].aclose()

    closer_task = asyncio.create_task(closer())
    holder["iterator"] = FakeListChatModel(responses=["several chunks"]).astream(input="hi").__aiter__()
    await holder["iterator"].__anext__()
    assert is_aiguard_context_active() is True

    release.set()
    await closer_task
    assert is_aiguard_context_active() is False


@pytest.mark.parametrize("stream_evaluation", [False, True], ids=["unbuffered", "buffered"])
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_tokens_from_the_sync_run_manager_are_replayed_after_verdict(
    mock_execute_request, langchain, stream_evaluation
):
    """ainvoke runs a sync-only _generate in an executor with run_manager.get_sync(); its tokens are kept."""
    from langchain_core.language_models.chat_models import BaseChatModel

    class _SyncOnlyModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-sync-only"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            for text in ("sync ", "tokens"):
                if run_manager:
                    run_manager.on_llm_new_token(text)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="sync tokens"))])

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    handler = _EvaluationOrderHandler(mock_execute_request)

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_evaluation)):
        result = await _SyncOnlyModel().ainvoke("hi", config={"callbacks": [handler]})

    assert result.content == "sync tokens"
    assert handler.token_texts == ["sync ", "tokens"]
    # Held until the verdict (2 evaluations) when buffered; live after the request check (1) otherwise.
    assert set(handler.tokens) == ({2} if stream_evaluation else {1})


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_inner_stream_inside_generate_does_not_take_the_outer_verdict(mock_execute_request, langchain):
    """A model that streams another model inside its own generate still gets its own response evaluated."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    class _OuterModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-outer"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            list(FakeListChatModel(responses=["inner answer"]).stream(input="inner prompt"))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="outer answer"))])

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    with _stream_evaluation_on():
        assert _OuterModel().invoke("hi").content == "outer answer"

    trailing = [_evaluated_messages(mock_execute_request, i)[-1] for i in range(mock_execute_request.call_count)]
    assert {"role": "assistant", "content": "outer answer"} in trailing


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_batch_responses_are_evaluated_once_per_prompt(mock_execute_request, langchain):
    """Runs of a batch cannot be paired with prompts at on_llm_end, so .generate.after evaluates each response."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    model = FakeListChatModel(responses=["first answer", "second answer"])

    with _stream_evaluation_on():
        model.generate([[HumanMessage(content="first")], [HumanMessage(content="second")]])

    pairs = []
    for i in range(mock_execute_request.call_count):
        messages = _evaluated_messages(mock_execute_request, i)
        if messages[-1]["role"] == "assistant":
            pairs.append((messages[0]["content"], messages[-1]["content"]))
    assert sorted(pairs) == [("first", "first answer"), ("second", "second answer")]


def test_generate_before_reads_a_one_shot_iterable_once():
    from unittest.mock import Mock

    from ddtrace.aiguard.integrations import _langchain as aiguard_langchain

    with patch.object(aiguard_langchain, "_evaluate_langchain_messages", return_value=None) as evaluate:
        aiguard_langchain._langchain_chatmodel_generate_before(Mock(), (batch for batch in [[HumanMessage("hi")]]))
        aiguard_langchain._langchain_generate_finally()

    evaluate.assert_called_once()


def test_unpaired_generate_finally_leaves_other_claims_alone():
    """A .finally without its .before must not release an enclosing framework's claim (Strands around LangChain)."""
    from ddtrace.aiguard._context import is_aiguard_context_active
    from ddtrace.aiguard._context import reset_aiguard_context_active
    from ddtrace.aiguard._context import set_aiguard_context_active
    from ddtrace.aiguard.integrations._langchain import _langchain_generate_finally

    outer = set_aiguard_context_active()
    try:
        _langchain_generate_finally()
        assert is_aiguard_context_active() is True
    finally:
        reset_aiguard_context_active(outer)


@pytest.mark.skipif(
    parse_version(langchain_core.__version__) < (0, 2, 0),
    reason="astream_events(version='v2') needs langchain-core 0.2",
)
@pytest.mark.asyncio
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
async def test_astream_events_of_a_buffered_stream_emit_every_chunk_after_verdict(mock_execute_request, langchain):
    """The buffered run stays open until its chunks are returned, so astream_events() still emits them."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    stream_events = []
    with _stream_evaluation_on():
        async for event in FakeListChatModel(responses=["hello"]).astream_events("hi", version="v2"):
            if event["event"] == "on_chat_model_stream":
                stream_events.append(mock_execute_request.call_count)

    assert len(stream_events) == len("hello")
    assert set(stream_events) == {2}


def test_unpatch_removes_every_layer_of_the_stream_wrappers(langchain):
    """AI Guard's layer sits outside the integration's; unpatch must take both off, newest first."""
    from langchain_core.language_models.chat_models import BaseChatModel

    from ddtrace.contrib.internal.langchain.patch import unpatch

    unpatch()

    assert not hasattr(BaseChatModel.__dict__["stream"], "__wrapped__")
    assert not hasattr(BaseChatModel.__dict__["astream"], "__wrapped__")


class _FailingStream:
    """A stream that yields one chunk, then fails; records whether the reader closed it."""

    def __init__(self):
        self.closed = False
        self._sent = False

    def __iter__(self):
        return self

    def __next__(self):
        if self._sent:
            raise RuntimeError("provider read failed")
        self._sent = True
        return "chunk"

    def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        return self.__next__()

    async def aclose(self):
        self.closed = True


def test_buffered_stream_closes_the_stream_when_a_read_fails():
    from unittest.mock import Mock

    from ddtrace.aiguard.integrations._langchain import _CallScope
    from ddtrace.aiguard.integrations._langchain import _read_then_replay

    stream = _FailingStream()
    with pytest.raises(RuntimeError, match="provider read failed"):
        list(_read_then_replay(_CallScope(Mock(), []), stream))

    assert stream.closed


@pytest.mark.asyncio
async def test_buffered_astream_closes_the_stream_when_a_read_fails():
    from unittest.mock import Mock

    from ddtrace.aiguard.integrations._langchain import _aread_then_replay
    from ddtrace.aiguard.integrations._langchain import _CallScope

    stream = _FailingStream()
    with pytest.raises(RuntimeError, match="provider read failed"):
        [chunk async for chunk in _aread_then_replay(_CallScope(Mock(), []), stream)]

    assert stream.closed


class _BadCloseStream(_FailingStream):
    """A stream whose close raises; it yields one chunk, then fails or ends."""

    def __init__(self, fail):
        super().__init__()
        self._fail = fail

    def __next__(self):
        if self._sent and not self._fail:
            raise StopIteration
        return super().__next__()

    def close(self):
        raise ValueError("close failed")


@pytest.mark.parametrize("fail", [True, False], ids=["read-failed", "exhausted"])
def test_a_failing_close_does_not_replace_the_outcome_of_the_drain(fail):
    from unittest.mock import Mock

    from ddtrace.aiguard.integrations._langchain import _CallScope
    from ddtrace.aiguard.integrations._langchain import _read_then_replay

    replay = _read_then_replay(_CallScope(Mock(), []), _BadCloseStream(fail))
    if fail:
        with pytest.raises(RuntimeError, match="provider read failed"):
            list(replay)
    else:
        assert list(replay) == ["chunk"]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_streamed_tool_call_is_marked_evaluated_on_the_returned_chunks(mock_execute_request, langchain):
    """An agent that assembles the returned chunks must see the streamed tool call as already evaluated."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    from ddtrace.aiguard.integrations._langchain import _tool_call_already_evaluated

    class _ToolCallStreamingModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-tool-call-stream"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise NotImplementedError

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="", tool_call_chunks=[{"name": "add", "args": '{"a": 1', "id": "call_1", "index": 0}]
                )
            )
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="", tool_call_chunks=[{"name": None, "args": ', "b": 1}', "id": None, "index": 0}]
                )
            )

    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    with _stream_evaluation_on():
        chunks = list(_ToolCallStreamingModel().stream(input="What is 1 + 1?"))

    aggregate = chunks[0]
    for chunk in chunks[1:]:
        aggregate = aggregate + chunk
    assert _tool_call_already_evaluated(aggregate, "add", {"a": 1, "b": 1})


class _RaisingErrorHandler(BaseCallbackHandler):
    raise_error = True

    def on_llm_error(self, error, **kwargs):
        raise ValueError("callback failed")


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_a_raising_error_callback_does_not_replace_the_block(mock_execute_request, langchain):
    """The block is a BaseException; a callback error must not turn it into a catchable Exception."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    mock_execute_request.side_effect = [mock_evaluate_response("ALLOW"), mock_evaluate_response("DENY")]

    with _stream_evaluation_on(), pytest.raises(AIGuardAbortError):
        list(
            FakeListChatModel(responses=["blocked"]).stream(input="hi", config={"callbacks": [_RaisingErrorHandler()]})
        )


def test_generate_finally_after_a_failed_before_pops_its_own_scope():
    """If .before fails while reading its prompts, .finally must not pop the enclosing call's scope."""
    from unittest.mock import Mock

    from ddtrace.aiguard._context import is_aiguard_context_active
    from ddtrace.aiguard._context import reset_aiguard_context_active
    from ddtrace.aiguard.integrations import _langchain as aiguard_langchain

    def failing_prompts():
        raise RuntimeError("bad prompts")
        yield

    outer = aiguard_langchain._push_generate_scope(Mock())
    try:
        with pytest.raises(RuntimeError, match="bad prompts"):
            aiguard_langchain._langchain_chatmodel_generate_before(Mock(), failing_prompts())
        aiguard_langchain._langchain_generate_finally()

        assert aiguard_langchain._SCOPES.get()[-1] is outer
        assert is_aiguard_context_active() is True
    finally:
        aiguard_langchain._SCOPES.set(aiguard_langchain._SCOPES.get()[:-1])
        reset_aiguard_context_active(outer.claim)
