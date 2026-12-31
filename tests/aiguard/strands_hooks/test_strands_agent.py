"""AI Guard claims, evaluations and blocks around real strands.Agent runs.

The model stands in for a Strands model backed by OpenAI: each request dispatches the event the
OpenAI integration dispatches, so the OpenAI AI Guard listener decides whether to evaluate it.
"""

import asyncio
import importlib.metadata
import time
from unittest.mock import patch

from pydantic import BaseModel
import pytest
from strands import Agent
from strands import ToolContext
from strands import tool
from strands.hooks import AfterModelCallEvent
from strands.hooks import AfterToolCallEvent
from strands.hooks import BeforeModelCallEvent
from strands.hooks import BeforeToolCallEvent
from strands.models import Model
from strands.tools.executors import SequentialToolExecutor

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard.integrations.strands import _CLAIM_KEY_PREFIX
from ddtrace.internal import core
from tests.aiguard.strands_hooks.conftest import make_hook
from tests.aiguard.strands_hooks.conftest import make_plugin
from tests.aiguard.strands_hooks.conftest import requires_plugin_api
from tests.aiguard.utils import mock_evaluate_response


_STRANDS_VERSION = tuple(int(part) for part in importlib.metadata.version("strands-agents").split(".")[:2])


class _Answer(BaseModel):
    value: str


class _Overlap:
    """Holds each model request until every agent has sent one, so their invocations overlap."""

    def __init__(self, agents):
        self._pending = agents
        self._all_sent = asyncio.Event()

    async def wait(self):
        self._pending -= 1
        if not self._pending:
            self._all_sent.set()
        await self._all_sent.wait()


class _OpenAIBackedModel(Model):
    def __init__(self, error=None, overlap=None):
        self.error = error
        self.overlap = overlap

    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    def _request(self, messages):
        openai_messages = [
            {"role": m["role"], "content": " ".join(block.get("text", "") for block in m["content"])} for m in messages
        ]
        core.dispatch(
            "openai.chat.completions.create.before",
            ({"model": "gpt-4o", "messages": openai_messages},),
            allow_raise=True,
        )
        if self.error is not None:
            raise self.error

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        self._request(prompt)
        yield {"output": output_model(value="4")}

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self._request(messages)
        if self.overlap is not None:
            await self.overlap.wait()
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockDelta": {"delta": {"text": "4"}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}


class _ToolThenAnswerModel(_OpenAIBackedModel):
    """Asks for a tool (add by default) on the first call and answers on the next one."""

    def __init__(self, overlap=None, tool_name="add", tool_input='{"a": 2, "b": 2}'):
        super().__init__(overlap=overlap)
        self.calls = 0
        self.tool_name = tool_name
        self.tool_input = tool_input

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.calls += 1
        if self.calls > 1:
            async for event in super().stream(messages, tool_specs, system_prompt, **kwargs):
                yield event
            return
        self._request(messages)
        if self.overlap is not None:
            await self.overlap.wait()
        tool_use = {"toolUseId": f"{self.tool_name}-1", "name": self.tool_name}
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {"toolUse": tool_use}}}
        yield {"contentBlockDelta": {"delta": {"toolUse": {"input": self.tool_input}}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}


@pytest.fixture(params=[pytest.param("plugin", marks=requires_plugin_api), "hook_provider"])
def make_agent(request):
    def _make(model, tools=None, tool_executor=None, **options):
        kwargs = dict(model=model, tools=tools, tool_executor=tool_executor, callback_handler=None)
        if request.param == "plugin":
            return Agent(plugins=[make_plugin(**options)], **kwargs)
        return Agent(hooks=[make_hook(**options)], **kwargs)

    return _make


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_structured_output_async_is_evaluated_by_the_provider(mock_execute_request, make_agent):
    """Strands fires no model-call events here: nothing stays claimed and the OpenAI listener evaluates the call."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent = make_agent(_OpenAIBackedModel())

    async def _caller():
        answer = await agent.structured_output_async(_Answer, "What is 2 + 2?")
        return answer, is_aiguard_context_active()

    answer, claimed = asyncio.run(_caller())

    assert answer == _Answer(value="4")
    assert claimed is False
    mock_execute_request.assert_called_once()
    payload = mock_execute_request.call_args[0][1]
    assert payload["data"]["attributes"]["messages"] == [{"role": "user", "content": "What is 2 + 2?"}]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_structured_output_is_evaluated_by_the_provider(mock_execute_request, make_agent):
    """The sync method runs structured_output_async in a worker thread; the OpenAI listener evaluates the call."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent = make_agent(_OpenAIBackedModel())

    assert agent.structured_output(_Answer, "What is 2 + 2?") == _Answer(value="4")

    mock_execute_request.assert_called_once()
    payload = mock_execute_request.call_args[0][1]
    assert payload["data"]["attributes"]["messages"] == [{"role": "user", "content": "What is 2 + 2?"}]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_structured_output_async_that_raises_leaves_no_claim(mock_execute_request, make_agent):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent = make_agent(_OpenAIBackedModel(error=RuntimeError("model unavailable")))

    async def _caller():
        with pytest.raises(RuntimeError, match="model unavailable"):
            await agent.structured_output_async(_Answer, "What is 2 + 2?")
        return is_aiguard_context_active()

    assert asyncio.run(_caller()) is False


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_invocation_claims_its_model_calls_until_it_ends(mock_execute_request, make_agent):
    """Strands evaluates the prompt and the answer, so the OpenAI listener skips the request."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent = make_agent(_OpenAIBackedModel())

    async def _caller():
        await agent.invoke_async("What is 2 + 2?")
        return is_aiguard_context_active()

    assert asyncio.run(_caller()) is False
    assert mock_execute_request.call_count == 2


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_overlapping_invocations_sharing_invocation_state_claim_their_own_calls(mock_execute_request, make_agent):
    """Parallel Graph nodes: one task per node agent, all on the Graph's invocation_state."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")

    async def _graph():
        overlap = _Overlap(agents=2)
        agents = [make_agent(_OpenAIBackedModel(overlap=overlap)) for _ in range(2)]
        invocation_state = {}
        await asyncio.gather(
            *(agent.invoke_async("What is 2 + 2?", invocation_state=invocation_state) for agent in agents)
        )
        return invocation_state

    invocation_state = asyncio.run(_graph())

    # Strands evaluates each prompt and answer; the OpenAI listener skips both requests.
    assert mock_execute_request.call_count == 4
    assert not [key for key in invocation_state if key.startswith(_CLAIM_KEY_PREFIX)]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_claim_survives_the_end_of_a_sibling_invocation(mock_execute_request, make_agent):
    """A parallel node that ends first releases only its own claim, not the one of a node still running."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    claimed = []

    async def _graph():
        overlap = _Overlap(agents=2)
        sibling_done = asyncio.Event()

        @tool
        async def add(a: int, b: int) -> int:
            """Add two numbers."""
            await sibling_done.wait()
            claimed.append(is_aiguard_context_active())
            return a + b

        slow = make_agent(_ToolThenAnswerModel(overlap), tools=[add])
        fast = make_agent(_OpenAIBackedModel(overlap=overlap))
        invocation_state = {}

        async def _fast():
            await fast.invoke_async("What is 2 + 2?", invocation_state=invocation_state)
            sibling_done.set()

        with patch.object(_OpenAIBackedModel, "_request", autospec=True, side_effect=_record_claims(claimed)):
            await asyncio.gather(slow.invoke_async("Add 2 and 2", invocation_state=invocation_state), _fast())
        return invocation_state

    invocation_state = asyncio.run(_graph())

    # The two first model calls, the slow agent's tool after the fast agent ended, then its last model call.
    assert claimed == [True, True, True, True]
    assert not [key for key in invocation_state if key.startswith(_CLAIM_KEY_PREFIX)]


def _add_tool(calls):
    @tool
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        calls.append((a, b))
        return a + b

    return add


async def _run(agent, prompt, stream):
    """Run one invocation with invoke_async, or by reading every event of stream_async."""
    if stream:
        async for _ in agent.stream_async(prompt):
            pass
    else:
        await agent.invoke_async(prompt)


def _deny_tool_call(mock_execute_request):
    def _execute_request(*args, **kwargs):
        # The prompt is evaluated first, then the tool call.
        return mock_evaluate_response("DENY" if mock_execute_request.call_count == 2 else "ALLOW")

    return _execute_request


@pytest.mark.parametrize("stream", [False, True], ids=["invoke_async", "stream_async"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_slow_evaluations_leave_the_event_loop_free(mock_execute_request, make_agent, stream):
    """A concurrent coroutine keeps running while each model-call and tool-call evaluation waits on AI Guard."""
    ticks = 0
    ticks_during_evaluations = []

    def execute_request(*args, **kwargs):
        start = ticks
        time.sleep(0.1)
        ticks_during_evaluations.append(ticks - start)
        return mock_evaluate_response("ALLOW")

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    async def caller():
        ticker_task = asyncio.create_task(ticker())
        try:
            await _run(agent, "Add 2 and 2", stream)
        finally:
            ticker_task.cancel()
            await asyncio.gather(ticker_task, return_exceptions=True)

    mock_execute_request.side_effect = execute_request
    calls = []
    agent = make_agent(_ToolThenAnswerModel(), tools=[_add_tool(calls)])

    asyncio.run(caller())

    assert calls == [(2, 2)]
    # The prompt, the tool call, its result, the prompt with the tool result and the answer. The claim
    # still reaches the model calls: the OpenAI listener skips both requests.
    assert len(ticks_during_evaluations) == 5
    assert all(count > 1 for count in ticks_during_evaluations), ticks_during_evaluations


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_sync_call_is_evaluated(mock_execute_request, make_agent):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    calls = []
    agent = make_agent(_ToolThenAnswerModel(), tools=[_add_tool(calls)])

    result = agent("Add 2 and 2")

    assert result.message["content"] == [{"text": "4"}]
    assert calls == [(2, 2)]
    assert mock_execute_request.call_count == 5


@pytest.mark.parametrize("stream", [False, True], ids=["invoke_async", "stream_async"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_evaluations_keep_the_trace_context(mock_execute_request, make_agent, tracer, test_spans, stream):
    """The evaluations run in worker threads, and their ai_guard spans still join the caller's trace."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    agent = make_agent(_ToolThenAnswerModel(), tools=[_add_tool([])])

    async def caller():
        with tracer.trace("request") as request_span:
            await _run(agent, "Add 2 and 2", stream)
        return request_span

    request_span = asyncio.run(caller())

    ai_guard_spans = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert len(ai_guard_spans) == 5
    parents = {(span.trace_id, span.parent_id) for span in ai_guard_spans}
    assert parents == {(request_span.trace_id, request_span.span_id)}


@pytest.mark.parametrize("stream", [False, True], ids=["invoke_async", "stream_async"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_model_call_block_raises(mock_execute_request, make_agent, stream):
    mock_execute_request.return_value = mock_evaluate_response("DENY")
    model = _ToolThenAnswerModel()
    agent = make_agent(model)

    with pytest.raises(AIGuardAbortError):
        asyncio.run(_run(agent, "Add 2 and 2", stream))

    assert model.calls == 0
    mock_execute_request.assert_called_once()


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_tool_call_block_cancels_the_tool(mock_execute_request, make_agent):
    mock_execute_request.side_effect = _deny_tool_call(mock_execute_request)
    calls = []
    agent = make_agent(_ToolThenAnswerModel(), tools=[_add_tool(calls)])

    asyncio.run(agent.invoke_async("Add 2 and 2"))

    assert calls == []
    tool_result = agent.messages[2]["content"][0]["toolResult"]
    assert tool_result["content"] == [{"text": "[DATADOG AI GUARD] 'add' has been canceled for security reasons"}]


@pytest.mark.parametrize(
    "executor_class",
    [
        pytest.param(SequentialToolExecutor, id="sequential"),
        # None keeps the agent's default, ConcurrentToolExecutor.
        pytest.param(
            None,
            id="default",
            marks=pytest.mark.skipif(
                _STRANDS_VERSION < (1, 70),
                reason="before strands-agents 1.70 ConcurrentToolExecutor drops a BaseException raised in a tool task",
            ),
        ),
    ],
)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_tool_call_block_raises_with_raise_error_on_tool_calls(mock_execute_request, make_agent, executor_class):
    mock_execute_request.side_effect = _deny_tool_call(mock_execute_request)
    calls = []
    agent = make_agent(
        _ToolThenAnswerModel(),
        tools=[_add_tool(calls)],
        tool_executor=executor_class() if executor_class is not None else None,
        raise_error_on_tool_calls=True,
    )

    with pytest.raises(AIGuardAbortError):
        asyncio.run(agent.invoke_async("Add 2 and 2"))

    assert calls == []


def _plugin_with_overrides(overrides):
    """A plugin subclass that overrides the model and tool hooks as the upgrade note says: async, awaiting super()."""
    # Imported here so the module still loads on strands-agents releases without the Plugin API.
    from strands.plugins import hook

    from ddtrace.aiguard.integrations.strands import AIGuardStrandsPlugin

    class _OverridingPlugin(AIGuardStrandsPlugin):
        @hook
        async def on_before_model_call(self, event: BeforeModelCallEvent) -> None:
            overrides.append("before_model_call")
            await super().on_before_model_call(event)

        @hook
        async def on_after_model_call(self, event: AfterModelCallEvent) -> None:
            overrides.append("after_model_call")
            await super().on_after_model_call(event)

        @hook
        async def on_before_tool_call(self, event: BeforeToolCallEvent) -> None:
            overrides.append("before_tool_call")
            await super().on_before_tool_call(event)

        @hook
        async def on_after_tool_call(self, event: AfterToolCallEvent) -> None:
            overrides.append("after_tool_call")
            await super().on_after_tool_call(event)

    return make_plugin(plugin_class=_OverridingPlugin)


@requires_plugin_api
@pytest.mark.parametrize("stream", [False, True], ids=["invoke_async", "stream_async"])
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_subclass_overrides_that_await_super_evaluate(mock_execute_request, stream):
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    overrides = []
    calls = []
    agent = Agent(
        model=_ToolThenAnswerModel(),
        tools=[_add_tool(calls)],
        plugins=[_plugin_with_overrides(overrides)],
        callback_handler=None,
    )

    asyncio.run(_run(agent, "Add 2 and 2", stream))

    assert calls == [(2, 2)]
    assert overrides == [
        "before_model_call",
        "after_model_call",
        "before_tool_call",
        "after_tool_call",
        "before_model_call",
        "after_model_call",
    ]
    assert mock_execute_request.call_count == 5


@requires_plugin_api
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_subclass_model_call_override_that_awaits_super_blocks(mock_execute_request):
    mock_execute_request.return_value = mock_evaluate_response("DENY")
    model = _ToolThenAnswerModel()
    agent = Agent(model=model, plugins=[_plugin_with_overrides([])], callback_handler=None)

    with pytest.raises(AIGuardAbortError):
        asyncio.run(agent.invoke_async("Add 2 and 2"))

    assert model.calls == 0


@requires_plugin_api
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_subclass_tool_call_override_that_awaits_super_cancels_the_tool(mock_execute_request):
    mock_execute_request.side_effect = _deny_tool_call(mock_execute_request)
    calls = []
    agent = Agent(
        model=_ToolThenAnswerModel(),
        tools=[_add_tool(calls)],
        plugins=[_plugin_with_overrides([])],
        callback_handler=None,
    )

    asyncio.run(agent.invoke_async("Add 2 and 2"))

    assert calls == []
    tool_result = agent.messages[2]["content"][0]["toolResult"]
    assert tool_result["content"] == [{"text": "[DATADOG AI GUARD] 'add' has been canceled for security reasons"}]


@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_nested_agent_sharing_invocation_state_leaves_no_claim(mock_execute_request, make_agent):
    """A tool runs a sub-agent on the outer invocation_state; no claim outlives the outer invocation."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    claimed = []
    expert = make_agent(_OpenAIBackedModel())

    @tool(context=True)
    async def ask_expert(question: str, tool_context: ToolContext) -> str:
        """Ask the expert agent."""
        return str(await expert.invoke_async(question, invocation_state=tool_context.invocation_state))

    agent = make_agent(
        _ToolThenAnswerModel(tool_name="ask_expert", tool_input='{"question": "What is 2 + 2?"}'), tools=[ask_expert]
    )

    async def _caller():
        invocation_state = {}
        with patch.object(_OpenAIBackedModel, "_request", autospec=True, side_effect=_record_claims(claimed)):
            await agent.invoke_async("Ask the expert what 2 + 2 is", invocation_state=invocation_state)
        return is_aiguard_context_active(), invocation_state

    claimed_after, invocation_state = asyncio.run(_caller())

    # The agent's first model call, the sub-agent's model call, then the agent's last model call.
    assert claimed == [True, True, True]
    assert claimed_after is False
    assert not [key for key in invocation_state if key.startswith(_CLAIM_KEY_PREFIX)]


@requires_plugin_api
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_plugin_and_hook_provider_on_one_agent_leave_no_claim(mock_execute_request):
    """Both entry points on one agent: the request is claimed, and no claim outlives the invocation."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    claimed = []
    agent = Agent(model=_OpenAIBackedModel(), callback_handler=None, plugins=[make_plugin()], hooks=[make_hook()])

    async def _caller():
        invocation_state = {}
        with patch.object(_OpenAIBackedModel, "_request", autospec=True, side_effect=_record_claims(claimed)):
            await agent.invoke_async("What is 2 + 2?", invocation_state=invocation_state)
        return is_aiguard_context_active(), invocation_state

    claimed_after, invocation_state = asyncio.run(_caller())

    assert claimed == [True]
    assert claimed_after is False
    assert not [key for key in invocation_state if key.startswith(_CLAIM_KEY_PREFIX)]


@pytest.mark.skipif(
    _STRANDS_VERSION != (1, 28), reason="only strands-agents 1.28 takes Agent(plugins=...) without the hook decorator"
)
@patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
def test_plugin_stub_lets_the_agent_run_on_strands_1_28(mock_execute_request):
    """The 1.28 plugin registry reads name and calls init_agent: the stub must allow both and register nothing."""
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    with patch("ddtrace.aiguard.integrations.strands.logger") as mock_logger:
        plugin = make_plugin()
    calls = []
    agent = Agent(model=_ToolThenAnswerModel(), tools=[_add_tool(calls)], plugins=[plugin], callback_handler=None)

    asyncio.run(agent.invoke_async("Add 2 and 2"))

    assert calls == [(2, 2)]
    # No Strands hook claims the calls, so only the OpenAI listener evaluates: once per model request.
    assert mock_execute_request.call_count == 2
    mock_logger.warning.assert_called_once()
    assert "strands-agents>=1.29.0" in mock_logger.warning.call_args.args[0]


def _record_claims(claimed):
    request = _OpenAIBackedModel._request

    def _wrapped(self, messages):
        claimed.append(is_aiguard_context_active())
        return request(self, messages)

    return _wrapped
