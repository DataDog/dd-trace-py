"""AI Guard claims around real strands.Agent runs.

The model stands in for a Strands model backed by OpenAI: each request dispatches the event the
OpenAI integration dispatches, so the OpenAI AI Guard listener decides whether to evaluate it.
"""

import asyncio
from unittest.mock import patch

from pydantic import BaseModel
import pytest
from strands import Agent
from strands import ToolContext
from strands import tool
from strands.models import Model

from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard.integrations.strands import _CLAIM_KEY_PREFIX
from ddtrace.internal import core
from tests.aiguard.strands_hooks.conftest import make_hook
from tests.aiguard.strands_hooks.conftest import make_plugin
from tests.aiguard.utils import mock_evaluate_response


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


@pytest.fixture(params=["plugin", "hook_provider"])
def make_agent(request):
    def _make(model, tools=None):
        if request.param == "plugin":
            return Agent(model=model, tools=tools, callback_handler=None, plugins=[make_plugin()])
        return Agent(model=model, tools=tools, callback_handler=None, hooks=[make_hook()])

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


def _record_claims(claimed):
    request = _OpenAIBackedModel._request

    def _wrapped(self, messages):
        claimed.append(is_aiguard_context_active())
        return request(self, messages)

    return _wrapped
