"""AI Guard claims around real strands.Agent runs.

The model stands in for a Strands model backed by OpenAI: each request dispatches the event the
OpenAI integration dispatches, so the OpenAI AI Guard listener decides whether to evaluate it.
"""

import asyncio
from unittest.mock import patch

from pydantic import BaseModel
import pytest
from strands import Agent
from strands.models import Model

from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard.integrations.strands import _INVOCATION_CTX_KEY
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
        openai_messages = [{"role": m["role"], "content": m["content"][0]["text"]} for m in messages]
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


@pytest.fixture(params=["plugin", "hook_provider"])
def make_agent(request):
    def _make(model):
        if request.param == "plugin":
            return Agent(model=model, callback_handler=None, plugins=[make_plugin()])
        return Agent(model=model, callback_handler=None, hooks=[make_hook()])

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

    assert is_aiguard_context_active() is False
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
    assert not [key for key in invocation_state if key.startswith(_INVOCATION_CTX_KEY)]
