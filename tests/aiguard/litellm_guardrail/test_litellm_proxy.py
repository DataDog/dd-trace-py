"""These tests send requests through the LiteLLM proxy app, which runs in this process.

The tests patch the OpenAI and LiteLLM integrations and send the model calls of LiteLLM to an offline stub.
"""

import asyncio
from collections import deque
import contextlib
import importlib
import inspect
import json
import os
import sys
from typing import Any
from typing import Optional
from unittest.mock import Mock
from unittest.mock import patch

from fastapi import HTTPException
import httpx
import litellm
from litellm import Router
from litellm.exceptions import GuardrailRaisedException
from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.proxy import proxy_server
from litellm.proxy._types import UserAPIKeyAuth
from litellm.types.utils import ChatCompletionMessageToolCall
from litellm.types.utils import Message as LiteLLMMessage
from mcp import ClientSession
import openai
import pytest

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import AIGuardClient
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._context import aiguard_context
from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard.integrations import _litellm
from ddtrace.aiguard.integrations._mcp import stdio_program
from ddtrace.aiguard.integrations.litellm import GUARDRAIL_NAME
from ddtrace.aiguard.integrations.litellm import DatadogAIGuardGuardrail
from ddtrace.contrib.internal.litellm.patch import patch as patch_litellm
from ddtrace.contrib.internal.litellm.patch import unpatch as unpatch_litellm
from ddtrace.contrib.internal.openai.patch import patch as patch_openai
from ddtrace.contrib.internal.openai.patch import unpatch as unpatch_openai
from tests.aiguard.litellm_guardrail.conftest import _AI_GUARD_CONFIG
from tests.aiguard.utils import mock_evaluate_response
from tests.aiguard.utils import override_ai_guard_config


# All tests use one event loop, because LiteLLM keeps asyncio objects (for example its logging queue) between requests.
pytestmark = pytest.mark.asyncio(loop_scope="module")

MODEL = "gpt-4o-mini"
CLAUDE = "claude-3-5-haiku-20241022"
ANSWER_PARTS = ["Hello", " there!"]
ANSWER = "".join(ANSWER_PARTS)
PROMPT = "Say hello"
# litellm 1.82 sends the /v1/messages requests of OpenAI models to the Responses API, unless this setting is True.
_MESSAGES_TO_RESPONSES = hasattr(litellm, "use_chat_completions_url_for_anthropic_messages")

# LiteLLM keeps its callbacks in these module lists and adds to them on each call.
_CALLBACK_LISTS = (
    "callbacks",
    "input_callback",
    "success_callback",
    "failure_callback",
    "_async_input_callback",
    "_async_success_callback",
    "_async_failure_callback",
    "service_callback",
)


def _chat_completion() -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": MODEL,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


def _chat_completion_events() -> bytes:
    def chunk(delta: dict[str, Any], finish_reason: Any = None) -> dict[str, Any]:
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    chunks = [chunk({"role": "assistant", "content": ""})]
    chunks += [chunk({"content": part}) for part in ANSWER_PARTS]
    chunks.append(chunk({}, finish_reason="stop"))
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


def _embeddings() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
        "model": MODEL,
        "usage": {"prompt_tokens": 2, "total_tokens": 2},
    }


def _output_message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_test",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _response(output: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1700000000,
        "status": "completed",
        "model": MODEL,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    }


def _anthropic_message() -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": CLAUDE,
        "content": [{"type": "text", "text": ANSWER}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }


class OpenAIStub:
    """This offline API answers OpenAI embeddings, chat completions and responses, and Anthropic messages.

    Chat streams use server-sent events. The output field sets the output items of the responses.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.output: list[dict[str, Any]] = [_output_message(ANSWER)]
        # A chat completion whose messages contain this text fails, so that litellm tries its fallbacks. With
        # failing_attempts, only that many requests fail.
        self.failing_text: Optional[str] = None
        self.failing_attempts: Optional[int] = None
        self.anthropic_message = _anthropic_message()
        self.anthropic_stream_error: Optional[dict[str, str]] = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(body)
        self.paths.append(request.url.path)
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json=_embeddings())
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json=_response(self.output))
        if request.url.path.endswith("/v1/messages"):
            if body.get("stream"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=_anthropic_events(self.anthropic_message, self.anthropic_stream_error),
                )
            return httpx.Response(200, json=self.anthropic_message)
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404, json={"error": {"message": f"no stub for {request.url.path}"}})
        if self.failing_text and self.failing_text in json.dumps(body.get("messages")) and self.failing_attempts != 0:
            if self.failing_attempts:
                self.failing_attempts -= 1
            return httpx.Response(500, json={"error": {"message": "model unavailable"}})
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_chat_completion_events())
        return httpx.Response(200, json=_chat_completion())


def _target(messages: list[Any]) -> str:
    return "answer" if messages[-1].get("role") == "assistant" else "prompt"


@pytest.fixture
def verdicts():
    """This fixture gives the AI Guard action for each target. Change it in a test to block a prompt or an answer.

    A list gives one action for each call, and an exception makes the call to AI Guard fail.
    """
    # A value can also be a function that gets the evaluated messages and gives the action.
    return {"prompt": "ALLOW", "answer": "ALLOW"}


@pytest.fixture
def evaluated_messages():
    """Record the messages of each AI Guard evaluation, in the order of the evaluations fixture."""
    return []


@pytest.fixture
def evaluated_payloads():
    """Record the payload of each AI Guard evaluation request."""
    return []


@pytest.fixture
def evaluations(verdicts, evaluated_messages, evaluated_payloads):
    """Record (integration, target) for each AI Guard evaluation."""
    calls: list[tuple[Any, str]] = []
    evaluate = AIGuardClient.evaluate

    def record(self: AIGuardClient, messages: list[Any], *args: Any, **kwargs: Any) -> Any:
        calls.append((kwargs.get("integration"), _target(messages)))
        evaluated_messages.append(list(messages))
        return evaluate(self, messages, *args, **kwargs)

    def verdict(url: str, payload: Any) -> Mock:
        evaluated_payloads.append(payload)
        action = verdicts[_target(payload["data"]["attributes"]["messages"])]
        if callable(action):
            action = action(payload["data"]["attributes"]["messages"])
        if isinstance(action, list):
            action = action.pop(0)
        if isinstance(action, Exception):
            raise action
        return mock_evaluate_response(action, reason="test", block=True)

    with (
        patch.object(AIGuardClient, "evaluate", record),
        patch.object(AIGuardClient, "_execute_request", side_effect=verdict),
    ):
        yield calls


@pytest.fixture
def openai_stub():
    """Patch the OpenAI and LiteLLM integrations, and send the model calls of LiteLLM to the stub."""
    stub = OpenAIStub()
    sessions = litellm.client_session, litellm.aclient_session
    patch_openai()
    patch_litellm()
    litellm.client_session = httpx.Client(transport=httpx.MockTransport(stub))
    litellm.aclient_session = httpx.AsyncClient(transport=httpx.MockTransport(stub))
    litellm.in_memory_llm_clients_cache.flush_cache()
    # LiteLLM sends the Responses API and the Anthropic calls with its own HTTP client, not with the SDKs.
    mock_transport = staticmethod(lambda *args, **kwargs: httpx.MockTransport(stub))
    try:
        with patch.object(AsyncHTTPHandler, "_create_async_transport", mock_transport):
            yield stub
    finally:
        litellm.in_memory_llm_clients_cache.flush_cache()
        litellm.client_session, litellm.aclient_session = sessions
        unpatch_litellm()
        unpatch_openai()


@pytest.fixture
def stream_analysis():
    """This fixture gives the value of DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED for the guardrail.

    Parametrize it to change it.
    """
    return False


@pytest.fixture
def litellm_proxy(openai_stub, evaluations, stream_analysis):
    """Configure the proxy with an OpenAI and an Anthropic deployment. Call the fixture value to add the guardrail."""
    saved_lists = {name: list(getattr(litellm, name)) for name in _CALLBACK_LISTS if hasattr(litellm, name)}
    saved_router = proxy_server.llm_router
    proxy_server.llm_router = Router(
        model_list=[
            {
                "model_name": MODEL,
                "litellm_params": {
                    "model": f"openai/{MODEL}",
                    "api_key": "sk-test",
                    "api_base": "http://openai.test/v1",
                },
            },
            {
                "model_name": CLAUDE,
                "litellm_params": {
                    "model": f"anthropic/{CLAUDE}",
                    "api_key": "sk-ant-test",
                    "api_base": "http://anthropic.test",
                },
            },
        ]
    )

    def add_guardrail(event_hook: tuple[str, ...] = ("pre_call", "post_call")) -> DatadogAIGuardGuardrail:
        with override_ai_guard_config(_AI_GUARD_CONFIG):
            guardrail = DatadogAIGuardGuardrail(block=True, event_hook=list(event_hook), default_on=True)
        litellm.callbacks.append(guardrail)
        return guardrail

    # The OpenAI listener reads this setting when each model stream is created, like the guardrail.
    # The Router retries a failed model call without its back-off, which takes seconds for each retry.
    # From litellm 1.113 the Router retries elsewhere; that suite runs only MCP gateway tests, which do not retry.
    no_backoff = (
        patch.object(Router, "_time_to_sleep_before_retry", return_value=0)
        if hasattr(Router, "_time_to_sleep_before_retry")
        else contextlib.nullcontext()
    )
    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=stream_analysis)), no_backoff:
        try:
            yield add_guardrail
        finally:
            proxy_server.llm_router = saved_router
            for name, saved in saved_lists.items():
                setattr(litellm, name, saved)


async def _settle() -> None:
    """Wait for the tasks that the proxy starts in the background, for example its deferred guardrails."""
    current = asyncio.current_task()
    pending = [
        task
        for task in asyncio.all_tasks()
        if task is not current and not getattr(task.get_coro(), "__qualname__", "").endswith("_worker_loop")
    ]
    if pending:
        await asyncio.wait(pending, timeout=5)


async def _post(path: str, body: dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy_server.app), base_url="http://proxy.test"
    ) as client:
        response = await client.post(path, json=body)
    await _settle()
    return response


def _events(response: httpx.Response) -> list[dict[str, Any]]:
    events = []
    for line in response.text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            events.append(json.loads(line[len("data: ") :]))
    return events


ONE_PROMPT_AND_ONE_ANSWER = [("litellm", "prompt"), ("litellm", "answer")]


async def test_chat_completion(litellm_proxy, openai_stub, evaluations):
    litellm_proxy()

    response = await _post("/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]})

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == ANSWER
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert len(openai_stub.requests) == 1
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("stream_analysis", [False, True])
async def test_chat_completion_stream(litellm_proxy, openai_stub, evaluations):
    litellm_proxy()

    response = await _post(
        "/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "stream": True}
    )

    assert response.status_code == 200, response.text
    contents = [event["choices"][0]["delta"].get("content") for event in _events(response) if event["choices"]]
    assert "".join(c for c in contents if c) == ANSWER
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert len(openai_stub.requests) == 1
    assert not is_aiguard_context_active()


async def test_tool_call_with_function_null(litellm_proxy, openai_stub, evaluations, evaluated_messages):
    """The guardrail reads a tool call with a null function as a call without a name and arguments."""
    litellm_proxy()
    messages = [
        {"role": "user", "content": PROMPT},
        {"role": "assistant", "tool_calls": [{"id": "call_1", "type": "function", "function": None}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "Sunny"},
    ]

    response = await _post("/chat/completions", {"model": MODEL, "messages": messages})

    assert response.status_code == 200, response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    tool_call = {"id": "call_1", "function": {"name": "", "arguments": "{}"}}
    assert [evaluated[1] for evaluated in evaluated_messages] == [{"role": "assistant", "tool_calls": [tool_call]}] * 2


async def test_text_completion(litellm_proxy, openai_stub, evaluations, evaluated_messages):
    litellm_proxy()

    response = await _post("/completions", {"model": MODEL, "prompt": PROMPT})

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["text"] == ANSWER
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert evaluated_messages[1] == [{"role": "user", "content": PROMPT}, {"role": "assistant", "content": ANSWER}]
    # LiteLLM sends the text completion of a chat model as a chat completion.
    assert openai_stub.requests[0]["messages"] == [{"role": "user", "content": PROMPT}]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("stream_analysis", [False, True])
async def test_text_completion_stream(litellm_proxy, openai_stub, evaluations):
    litellm_proxy()

    response = await _post("/completions", {"model": MODEL, "prompt": PROMPT, "stream": True})

    assert response.status_code == 200, response.text
    texts = [event["choices"][0].get("text") for event in _events(response) if event["choices"]]
    assert "".join(t for t in texts if t) == ANSWER
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert len(openai_stub.requests) == 1
    assert not is_aiguard_context_active()


async def test_client_metadata_cannot_skip_the_answer_evaluation(litellm_proxy, evaluations, verdicts):
    # The request body sets the metadata, so a key there must not switch off the answer evaluation.
    litellm_proxy()
    verdicts["answer"] = "DENY"

    response = await _post(
        "/chat/completions",
        {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "metadata": {"ai_guard_stream": True}},
    )

    assert response.status_code == 403, response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert not is_aiguard_context_active()


async def test_blocked_prompt(litellm_proxy, openai_stub, evaluations, verdicts):
    litellm_proxy()
    verdicts["prompt"] = "DENY"

    response = await _post("/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]})

    assert response.status_code == 403, response.text
    assert evaluations == [("litellm", "prompt")]
    assert openai_stub.requests == []
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("stream_analysis", [True])
async def test_blocked_streamed_answer(litellm_proxy, openai_stub, evaluations, verdicts):
    litellm_proxy()
    verdicts["answer"] = "DENY"

    response = await _post(
        "/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "stream": True}
    )

    assert response.status_code == 403, response.text
    assert "Datadog AI Guard: request blocked" in response.text
    assert "Traceback" not in response.text
    assert "chat.completion.chunk" not in response.text
    assert ANSWER_PARTS[-1] not in response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert not is_aiguard_context_active()


async def test_denied_live_streamed_answer_is_only_reported(litellm_proxy, evaluations, verdicts):
    # With stream analysis off, the client gets the chunks before AI Guard evaluates the answer.
    litellm_proxy()
    verdicts["answer"] = "DENY"

    response = await _post(
        "/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "stream": True}
    )

    assert response.status_code == 200, response.text
    contents = [event["choices"][0]["delta"].get("content") for event in _events(response) if event["choices"]]
    assert "".join(c for c in contents if c) == ANSWER
    assert "error" not in response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert not is_aiguard_context_active()


async def test_failed_prompt_evaluation_is_not_retried_by_the_openai_integration(litellm_proxy, evaluations, verdicts):
    # One check for each request: after an AI Guard error, the OpenAI listener still skips the claimed call.
    litellm_proxy()
    verdicts["prompt"] = OSError("AI Guard is not available")

    response = await _post("/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]})

    assert response.status_code == 200, response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert not is_aiguard_context_active()


async def test_post_call_only_claims_the_model_call(litellm_proxy, evaluations):
    # No guardrail hook runs before the model call in this mode, so the LiteLLM integration claims it.
    litellm_proxy(event_hook=("post_call",))

    response = await _post("/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]})

    assert response.status_code == 200, response.text
    assert evaluations == [("litellm", "answer")]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize(
    "stream, stream_analysis",
    [
        (False, False),
        (True, False),
        pytest.param(
            True,
            True,
            marks=pytest.mark.xfail(
                strict=True,
                reason="the claim of the model call ends before the stream is read, so the OpenAI listener also "
                "evaluates the answer",
            ),
        ),
    ],
)
async def test_post_call_only_evaluates_the_answer_with_the_prompt(
    litellm_proxy, evaluations, evaluated_messages, stream
):
    # Without the pre-call check, the guardrail gets the prompt from the request for the answer evaluation.
    litellm_proxy(event_hook=("post_call",))

    response = await _post(
        "/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "stream": stream}
    )

    assert response.status_code == 200, response.text
    assert evaluations == [("litellm", "answer")]
    assert evaluated_messages[0] == [{"role": "user", "content": PROMPT}, {"role": "assistant", "content": ANSWER}]


async def test_pre_call_only_mode_claims(litellm_proxy, evaluations):
    # One check for each request: the OpenAI listeners skip the call, so no hook evaluates the answer in this mode.
    litellm_proxy(event_hook=("pre_call",))

    response = await _post("/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]})

    assert response.status_code == 200, response.text
    assert evaluations == [("litellm", "prompt")]
    assert not is_aiguard_context_active()


FALLBACK_PROMPT = "Greet me from the fallback"
# Without a Router, the proxy sends a request with its model credentials to litellm, which runs the fallbacks.
DIRECT_MODEL = {"model": f"openai/{MODEL}", "api_key": "sk-test", "api_base": "http://openai.test/v1"}


def _fallback_request(router: bool, fallback: dict[str, Any]) -> dict[str, Any]:
    """Return a chat request with one fallback, for the Router of the proxy or for the litellm fallback loop."""
    if router:
        return {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "fallbacks": [fallback]}
    proxy_server.llm_router = None
    fallback = {**fallback, "model": DIRECT_MODEL["model"]}
    return {**DIRECT_MODEL, "messages": [{"role": "user", "content": PROMPT}], "fallbacks": [fallback]}


@pytest.mark.parametrize("router", [True, False])
@pytest.mark.parametrize("event_hook", [("pre_call",), ("post_call",), ("during_call",)])
async def test_replacement_prompt_of_a_fallback_is_left_to_the_openai_integration(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, event_hook, router
):
    # The guardrail checks only the prompt of the request, so the OpenAI listener checks the fallback prompt.
    litellm_proxy(event_hook=event_hook)
    openai_stub.failing_text = PROMPT
    fallback = {"model": MODEL, "messages": [{"role": "user", "content": FALLBACK_PROMPT}]}

    response = await _post("/chat/completions", _fallback_request(router, fallback))

    assert response.status_code == 200, response.text
    assert FALLBACK_PROMPT in json.dumps(openai_stub.requests[-1]["messages"])
    fallback_checks = [
        integration
        for (integration, target), messages in zip(evaluations, evaluated_messages)
        if target == "prompt" and FALLBACK_PROMPT in json.dumps(messages)
    ]
    assert fallback_checks == ["openai"]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("router", [True, False])
@pytest.mark.parametrize("event_hook", [("pre_call",), ("post_call",), ("during_call",)])
async def test_fallback_with_the_checked_prompt_stays_claimed(
    litellm_proxy, openai_stub, evaluations, event_hook, router
):
    # A fallback that keeps the messages of the request sends the prompt that the guardrail checks.
    litellm_proxy(event_hook=event_hook)
    openai_stub.failing_text = PROMPT
    # litellm tries the model 3 times before the fallback.
    openai_stub.failing_attempts = 3

    response = await _post("/chat/completions", _fallback_request(router, {"model": MODEL}))

    assert response.status_code == 200, response.text
    assert len(openai_stub.requests) == 4
    assert ("openai", "prompt") not in evaluations
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("action", ["DENY", "ABORT"])
@pytest.mark.parametrize("event_hook", [("pre_call",), ("post_call",), ("during_call",)])
async def test_blocked_replacement_prompt_of_a_fallback_never_reaches_the_provider(
    litellm_proxy, openai_stub, evaluations, verdicts, event_hook, action
):
    # The OpenAI listener checks the fallback prompt before the fallback request is sent.
    litellm_proxy(event_hook=event_hook)
    openai_stub.failing_text = PROMPT
    verdicts["prompt"] = lambda messages: action if FALLBACK_PROMPT in json.dumps(messages) else "ALLOW"
    fallback = {"model": MODEL, "messages": [{"role": "user", "content": FALLBACK_PROMPT}]}

    response = await _post(
        "/chat/completions",
        {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "fallbacks": [fallback]},
    )

    assert response.status_code >= 400, response.text
    assert not [request for request in openai_stub.requests if FALLBACK_PROMPT in json.dumps(request.get("messages"))]
    assert ("openai", "prompt") in evaluations
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("event_hook", [("pre_call",), ("post_call",), ("during_call",), ("pre_call", "post_call")])
async def test_guardrail_requested_by_the_request(litellm_proxy, evaluations, event_hook):
    # The guardrail is not on by default; the request asks for it, so it checks the request once.
    with override_ai_guard_config(_AI_GUARD_CONFIG):
        guardrail = DatadogAIGuardGuardrail(block=True, event_hook=list(event_hook), default_on=False)
    litellm.callbacks.append(guardrail)
    body = {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "guardrails": [guardrail.guardrail_name]}

    response = await _post("/chat/completions", body)

    assert response.status_code == 200, response.text
    expected = {
        ("pre_call",): [("litellm", "prompt")],
        ("post_call",): [("litellm", "answer")],
        ("during_call",): [("litellm", "prompt")],
        ("pre_call", "post_call"): [("litellm", "prompt"), ("litellm", "answer")],
    }
    assert evaluations == expected[event_hook]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("guardrail", [False, True])
async def test_requests_that_no_guardrail_checks_are_not_claimed(litellm_proxy, evaluations, guardrail):
    # The guardrail is not on by default and the request does not ask for it, so the OpenAI listener checks the call.
    if guardrail:
        with override_ai_guard_config(_AI_GUARD_CONFIG):
            litellm.callbacks.append(DatadogAIGuardGuardrail(block=True, event_hook=["pre_call", "post_call"]))

    response = await _post("/chat/completions", {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]})

    assert response.status_code == 200, response.text
    assert evaluations[0] == ("openai", "prompt")
    assert {integration for integration, _ in evaluations} == {"openai"}
    assert not is_aiguard_context_active()


SYSTEM = "You answer in English."
TOOL_RESULT = "Say hello in English"
# This /v1/messages body has a system prompt, a tool call of the model and the result of the tool.
MESSAGES_BODY = {
    "max_tokens": 64,
    "system": SYSTEM,
    "tools": [
        {
            "name": "lookup",
            "description": "Look up a phrase.",
            "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    ],
    "messages": [
        {"role": "user", "content": PROMPT},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"query": "hello"}}],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": TOOL_RESULT}]},
    ],
}
# The guardrail evaluates MESSAGES_BODY as these messages.
MESSAGES_PROMPT = [
    {"role": "system", "content": SYSTEM},
    {"role": "user", "content": PROMPT},
    {
        "role": "assistant",
        "tool_calls": [{"id": "toolu_1", "function": {"name": "lookup", "arguments": '{"query": "hello"}'}}],
    },
    {"role": "tool", "tool_call_id": "toolu_1", "content": TOOL_RESULT},
]
# The model, the chat completions setting and the upstream path of each provider path of /v1/messages.
_MESSAGES_PATHS = [
    pytest.param(MODEL, True, "/v1/chat/completions", id="openai-chat"),
    pytest.param(
        MODEL, False, "/v1/responses" if _MESSAGES_TO_RESPONSES else "/v1/chat/completions", id="openai-default"
    ),
    pytest.param(CLAUDE, False, "/v1/messages", id="anthropic"),
]


@pytest.mark.parametrize("model, chat_setting, upstream", _MESSAGES_PATHS)
async def test_messages_api(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, monkeypatch, model, chat_setting, upstream
):
    guardrail = litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", chat_setting, raising=False)

    response = await _post("/v1/messages", {"model": model, **MESSAGES_BODY})

    assert response.status_code == 200, response.text
    assert response.json()["content"][0]["text"] == ANSWER
    assert openai_stub.paths == [upstream]
    # The guardrail claims the request, so the OpenAI listener does not evaluate the prompt of the chat completion.
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert evaluated_messages == [MESSAGES_PROMPT, MESSAGES_PROMPT + [{"role": "assistant", "content": ANSWER}]]
    # The client sends no metadata. The response header must still show the guardrail.
    assert guardrail.guardrail_name in response.headers.get("x-litellm-applied-guardrails", "").split(",")
    assert not is_aiguard_context_active()


async def test_responses_api(litellm_proxy, openai_stub, evaluations, evaluated_messages):
    litellm_proxy()

    response = await _post("/v1/responses", {"model": MODEL, "input": PROMPT})

    assert response.status_code == 200, response.text
    assert response.json()["output"][0]["content"][0]["text"] == ANSWER
    # LiteLLM sends the Responses API call with its own HTTP client.
    assert openai_stub.paths == ["/v1/responses"]
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert evaluated_messages[1] == [{"role": "user", "content": PROMPT}, {"role": "assistant", "content": ANSWER}]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize(
    "path, body, chat_setting",
    [
        pytest.param("/v1/messages", {"model": MODEL, **MESSAGES_BODY}, True, id="messages-openai-chat"),
        pytest.param("/v1/messages", {"model": MODEL, **MESSAGES_BODY}, False, id="messages-openai-default"),
        pytest.param("/v1/messages", {"model": CLAUDE, **MESSAGES_BODY}, False, id="messages-anthropic"),
        pytest.param("/v1/responses", {"model": MODEL, "input": PROMPT}, False, id="responses"),
    ],
)
async def test_blocked_answer(litellm_proxy, evaluations, verdicts, monkeypatch, path, body, chat_setting):
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", chat_setting, raising=False)
    verdicts["answer"] = "DENY"

    response = await _post(path, body)

    assert response.status_code == 403, response.text
    assert "Datadog AI Guard: request blocked" in response.text
    assert ANSWER not in response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("model", [MODEL, CLAUDE])
async def test_blocked_messages_prompt(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, verdicts, monkeypatch, model
):
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)
    verdicts["prompt"] = "DENY"

    response = await _post("/v1/messages", {"model": model, **MESSAGES_BODY})

    assert response.status_code == 403, response.text
    assert "Datadog AI Guard: request blocked" in response.text
    assert evaluations == [("litellm", "prompt")]
    # AI Guard gets the tool result, so it can block a prompt injection there before the model call.
    assert evaluated_messages == [MESSAGES_PROMPT]
    assert openai_stub.requests == []
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("model", [MODEL, CLAUDE])
async def test_blocked_messages_prompt_that_the_anthropic_converter_cannot_read(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, verdicts, monkeypatch, model
):
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)
    verdicts["prompt"] = "DENY"
    # The Anthropic converter fails on a system text that is not a string, so the guardrail uses its chat conversion.
    body = {**MESSAGES_BODY, "system": [{"type": "text", "text": 5}]}

    response = await _post("/v1/messages", {"model": model, **body})

    assert response.status_code == 403, response.text
    assert "Datadog AI Guard: request blocked" in response.text
    assert evaluations == [("litellm", "prompt")]
    assert evaluated_messages[0][0] == {"role": "user", "content": PROMPT}
    assert openai_stub.requests == []
    assert not is_aiguard_context_active()


# litellm's chat adapter skips a block whose type is a list, but the Anthropic converter cannot read it.
UNREADABLE_MESSAGES = [
    {"role": "user", "content": [{"type": "text", "text": PROMPT}, {"type": []}]},
    *MESSAGES_BODY["messages"][1:],
]
# The chat conversion of UNREADABLE_MESSAGES, which the guardrail evaluates instead.
UNREADABLE_PROMPT = [
    {"role": "user", "content": [{"type": "text", "text": PROMPT}]},
    {"role": "assistant"},
    {"role": "user"},
]


async def test_unreadable_messages_body_is_claimed(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, monkeypatch
):
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)

    response = await _post("/v1/messages", {"model": MODEL, **MESSAGES_BODY, "messages": UNREADABLE_MESSAGES})

    assert response.status_code == 200, response.text
    assert openai_stub.paths == ["/v1/chat/completions"]
    # The chat conversion misses the system prompt and the tool blocks, and the OpenAI listener skips the call.
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert evaluated_messages == [UNREADABLE_PROMPT, UNREADABLE_PROMPT + [{"role": "assistant", "content": ANSWER}]]
    assert not is_aiguard_context_active()


async def test_tool_result_of_an_unreadable_messages_body_is_not_checked(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, verdicts, monkeypatch
):
    # Known gap: the chat conversion misses the tool result, and the OpenAI listener skips the claimed call.
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)
    verdicts["prompt"] = lambda messages: "DENY" if TOOL_RESULT in json.dumps(messages) else "ALLOW"

    response = await _post("/v1/messages", {"model": MODEL, **MESSAGES_BODY, "messages": UNREADABLE_MESSAGES})

    assert response.status_code == 200, response.text
    assert TOOL_RESULT in json.dumps(openai_stub.requests[0]["messages"])
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert TOOL_RESULT not in json.dumps(evaluated_messages)
    assert not is_aiguard_context_active()


ASSISTANT_TEXT = "I will look it up."
# litellm sends the string items of these content lists to a chat model as text.
STRING_ITEMS_MESSAGES = [
    {"role": "user", "content": PROMPT},
    {
        "role": "assistant",
        "content": [
            ASSISTANT_TEXT,
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"query": "hello"}},
        ],
    },
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [TOOL_RESULT]}]},
]
STRING_ITEMS_PROMPT = MESSAGES_PROMPT[:2] + [{**MESSAGES_PROMPT[2], "content": ASSISTANT_TEXT}, MESSAGES_PROMPT[3]]


async def test_messages_string_items_are_evaluated(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, monkeypatch
):
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)

    response = await _post("/v1/messages", {"model": MODEL, **MESSAGES_BODY, "messages": STRING_ITEMS_MESSAGES})

    assert response.status_code == 200, response.text
    assert openai_stub.paths == ["/v1/chat/completions"]
    forwarded = json.dumps(openai_stub.requests[0]["messages"])
    assert ASSISTANT_TEXT in forwarded
    assert TOOL_RESULT in forwarded
    # The OpenAI listener skips the claimed request, so the guardrail must evaluate these texts.
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert evaluated_messages == [STRING_ITEMS_PROMPT, STRING_ITEMS_PROMPT + [{"role": "assistant", "content": ANSWER}]]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("model", [MODEL, CLAUDE])
async def test_post_call_only_evaluates_the_messages_answer_with_the_prompt(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, monkeypatch, model
):
    litellm_proxy(event_hook=("post_call",))
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)

    response = await _post("/v1/messages", {"model": model, **MESSAGES_BODY})

    assert response.status_code == 200, response.text
    # The LiteLLM integration claims the chat completion of an OpenAI model, so the OpenAI listener skips it.
    assert evaluations == [("litellm", "answer")]
    assert evaluated_messages[-1] == MESSAGES_PROMPT + [{"role": "assistant", "content": ANSWER}]


async def test_post_call_only_streamed_messages_request_is_left_to_the_openai_integration(
    litellm_proxy, openai_stub, evaluations, monkeypatch
):
    # The post-call hooks skip this streamed answer, so the guardrail checks nothing and does not claim the call.
    litellm_proxy(event_hook=("post_call",))
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)

    response = await _post("/v1/messages", {"model": MODEL, **MESSAGES_BODY, "stream": True})

    assert response.status_code == 200, response.text
    assert openai_stub.paths == ["/v1/chat/completions"]
    assert evaluations == [("openai", "prompt")]
    assert not is_aiguard_context_active()


async def test_post_call_only_streamed_messages_request_with_a_connector_is_claimed(
    litellm_proxy, openai_stub, evaluations, monkeypatch
):
    # The post-call hooks evaluate this streamed answer, so the OpenAI listener skips the call.
    litellm_proxy(event_hook=("post_call",))
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)
    body = {"model": MODEL, **MESSAGES_BODY, "stream": True, "mcp_servers": ANTHROPIC_MCP_SERVERS}

    response = await _post("/v1/messages", body)

    assert response.status_code == 200, response.text
    assert openai_stub.paths == ["/v1/chat/completions"]
    assert evaluations == [("litellm", "answer")]
    assert not is_aiguard_context_active()


async def test_sdk_call_with_an_unreadable_proxy_request(litellm_proxy, openai_stub):
    # The LiteLLM integration reads proxy_server_request only when it is a mapping.
    litellm_proxy(event_hook=("pre_call",))

    response = await litellm.acompletion(
        messages=[{"role": "user", "content": PROMPT}], proxy_server_request="unreadable", **DIRECT_MODEL
    )

    assert response.choices[0].message.content
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("with_connector", [False, True])
async def test_streamed_messages_through_chat_adapter(
    litellm_proxy, openai_stub, evaluations, evaluated_messages, monkeypatch, with_connector
):
    litellm_proxy()
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)

    body = {"model": MODEL, **MESSAGES_BODY, "stream": True}
    if with_connector:
        body["mcp_servers"] = ANTHROPIC_MCP_SERVERS
    response = await _post("/v1/messages", body)

    assert response.status_code == 200, response.text
    texts = [event["delta"].get("text") for event in _events(response) if event.get("type") == "content_block_delta"]
    assert "".join(t for t in texts if t) == ANSWER
    assert openai_stub.paths == ["/v1/chat/completions"]
    if with_connector:
        assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
        assert evaluated_messages == [MESSAGES_PROMPT, MESSAGES_PROMPT + [{"role": "assistant", "content": ANSWER}]]
    else:
        # The guardrail does not evaluate this streamed answer, and the OpenAI listener skips the claimed call.
        assert evaluations == [("litellm", "prompt")]
    assert not is_aiguard_context_active()


# These hosted MCP vectors are copies of the ones of tests/aiguard/openai/test_responses.py.
MCP_TOOLS = [
    {
        "type": "mcp",
        "server_label": "deepwiki",
        "server_url": "https://user:secret@MCP.DeepWiki.com:443/mcp?token=abc#frag",
        "require_approval": "always",
        "authorization": "oauth-secret",
        "headers": {"X-Api-Key": "header-secret"},
    }
]
# The only hosted MCP server of the request, with its URL path and without its secrets.
DEEPWIKI_ID = "mcp_1"
DEEPWIKI_SERVER = {
    "id": DEEPWIKI_ID,
    "managed_by": "provider",
    "name": "deepwiki",
    "url": "https://mcp.deepwiki.com/mcp",
    "transport": "unknown",
    "tools": {"ask_question": "ask_question"},
}
ANTHROPIC_MCP_SERVERS = [
    {
        "type": "url",
        "name": "deepwiki",
        "url": MCP_TOOLS[0]["server_url"],
        "authorization_token": "connector-secret",
    },
    {"type": "url", "name": "docs", "url": "https://docs.example.com/mcp"},
    {"type": "url", "name": "unused", "url": "https://unused.example.com/mcp"},
]
MCP_HISTORY_CALL = {
    "type": "mcp_tool_use",
    "id": "mcptoolu_history",
    "name": "ask_question",
    "server_name": "deepwiki",
    "input": {"question": "What does this project do?"},
}
SECRETS = ("secret", "token", "frag", "user:", "X-Api-Key", "oauth")
MCP_OUTPUT = [
    {
        "type": "mcp_list_tools",
        "id": "mcpl_1",
        "server_label": "deepwiki",
        "tools": [{"name": "ask_question", "input_schema": {"type": "object"}}],
    },
    {
        "type": "mcp_call",
        "id": "mcp_1",
        "server_label": "deepwiki",
        "name": "ask_question",
        "arguments": '{"repoName":"DataDog/dd-trace-py"}',
        "output": "It is the Python tracer.",
    },
    {
        "type": "mcp_approval_request",
        "id": "mcpr_1",
        "server_label": "deepwiki",
        "name": "ask_question",
        "arguments": '{"repoName":"DataDog/dd-trace-js"}',
    },
    _output_message(ANSWER),
]


async def test_responses_answer_with_hosted_mcp_items(litellm_proxy, openai_stub, evaluations, evaluated_payloads):
    litellm_proxy()
    openai_stub.output = MCP_OUTPUT

    response = await _post("/v1/responses", {"model": MODEL, "input": PROMPT, "tools": MCP_TOOLS})

    assert response.status_code == 200, response.text
    assert openai_stub.paths == ["/v1/responses"]
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    answer = evaluated_payloads[1]["data"]["attributes"]
    assert answer["mcp_servers"] == [DEEPWIKI_SERVER]
    tool_calls = [tool_call for message in answer["messages"] for tool_call in message.get("tool_calls") or []]
    assert [(tool_call["id"], tool_call["mcp"]) for tool_call in tool_calls] == [
        ("mcp_1", {"server_id": DEEPWIKI_ID}),
        ("mcpr_1", {"server_id": DEEPWIKI_ID}),
    ]
    reported = json.dumps(evaluated_payloads)
    assert [secret for secret in SECRETS if secret in reported] == []
    assert not is_aiguard_context_active()


def _anthropic_events(message: dict[str, Any], error: Optional[dict[str, str]]) -> bytes:
    events = [{"type": "message_start", "message": {**message, "content": []}}]
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            start = {**block, "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events.extend(
            [
                {"type": "content_block_start", "index": index, "content_block": start},
                {"type": "content_block_delta", "index": index, "delta": delta},
                {"type": "content_block_stop", "index": index},
            ]
        )
    events.append({"type": "error", "error": error} if error else {"type": "message_stop"})
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


@pytest.mark.parametrize("stream, stream_analysis", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("mcp_enabled", [True, False])
async def test_messages_connector_metadata(
    litellm_proxy, openai_stub, evaluations, evaluated_payloads, test_spans, stream, mcp_enabled
):
    litellm_proxy()
    history_call = MCP_HISTORY_CALL
    answer_call = {**history_call, "id": "mcptoolu_answer", "server_name": "docs", "name": "lookup"}
    openai_stub.anthropic_message["content"] = [answer_call]
    body = {
        "model": CLAUDE,
        "max_tokens": 64,
        "stream": stream,
        "messages": [
            {"role": "user", "content": PROMPT},
            {
                "role": "assistant",
                "content": [
                    history_call,
                    {
                        "type": "mcp_tool_result",
                        "tool_use_id": history_call["id"],
                        "content": [{"type": "text", "text": "Result"}],
                    },
                ],
            },
            {"role": "user", "content": "Check the docs too."},
        ],
        "mcp_servers": ANTHROPIC_MCP_SERVERS,
    }
    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=mcp_enabled)):
        response = await _post("/v1/messages", body)

    assert response.status_code == 200, response.text
    if stream:
        assert any(event.get("content_block", {}).get("id") == answer_call["id"] for event in _events(response))
    else:
        assert response.json()["content"] == [answer_call]
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    attributes = [payload["data"]["attributes"] for payload in evaluated_payloads]
    spans = [span._get_struct_tag(AI_GUARD.STRUCT) for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert len(spans) == 2
    docs_server = {
        "id": "mcp_2",
        "managed_by": "provider",
        "name": "docs",
        "url": "https://docs.example.com/mcp",
        "transport": "unknown",
        "tools": {"lookup": "lookup"},
    }
    for prompt, answer in (attributes, spans):
        for evaluation, servers, expected_calls in (
            (prompt, [DEEPWIKI_SERVER], [(history_call, "mcp_1")]),
            (answer, [DEEPWIKI_SERVER, docs_server], [(history_call, "mcp_1"), (answer_call, "mcp_2")]),
        ):
            calls = [call for message in evaluation["messages"] for call in message.get("tool_calls", [])]
            assert [call["id"] for call in calls] == [block["id"] for block, _ in expected_calls]
            if mcp_enabled:
                assert evaluation["mcp_servers"] == servers
                assert [call["mcp"]["server_id"] for call in calls] == [server_id for _, server_id in expected_calls]
            else:
                assert "mcp_servers" not in evaluation
                assert all("mcp" not in call for call in calls)
            assert [secret for secret in SECRETS if secret in json.dumps(evaluation)] == []


@pytest.mark.parametrize("connector_field", [{}, {"mcp_servers": []}], ids=["omitted", "empty"])
async def test_messages_mcp_history_without_server_declarations(
    litellm_proxy, evaluations, evaluated_payloads, connector_field
):
    litellm_proxy()
    body = {
        "model": CLAUDE,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": PROMPT},
            {"role": "assistant", "content": [MCP_HISTORY_CALL]},
            {"role": "user", "content": "Summarize the result."},
        ],
        **connector_field,
    }

    response = await _post("/v1/messages", body)

    assert response.status_code == 200, response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    for payload in evaluated_payloads:
        attributes = payload["data"]["attributes"]
        assert attributes["mcp_servers"] == [{key: value for key, value in DEEPWIKI_SERVER.items() if key != "url"}]
        assert attributes["messages"][1]["tool_calls"][0]["mcp"] == {"server_id": "mcp_1"}


@pytest.mark.parametrize("stream_analysis", [True])
async def test_blocked_messages_connector_stream(litellm_proxy, evaluations, verdicts):
    litellm_proxy()
    verdicts["answer"] = "DENY"

    response = await _post(
        "/v1/messages", {"model": CLAUDE, **MESSAGES_BODY, "stream": True, "mcp_servers": ANTHROPIC_MCP_SERVERS}
    )

    assert "Datadog AI Guard: request blocked" in response.text
    assert "content_block" not in response.text
    assert ANSWER not in response.text
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("stream_analysis", [False, True])
async def test_messages_connector_stream_error_evaluates_partial_answer(
    litellm_proxy, openai_stub, evaluations, evaluated_messages
):
    litellm_proxy()
    provider_error = {"type": "overloaded_error", "message": "Provider overloaded"}
    openai_stub.anthropic_stream_error = provider_error

    response = await _post(
        "/v1/messages", {"model": CLAUDE, **MESSAGES_BODY, "stream": True, "mcp_servers": ANTHROPIC_MCP_SERVERS}
    )

    assert response.status_code == 200, response.text
    assert _events(response)[-1] == {"type": "error", "error": provider_error}
    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert evaluated_messages[-1][-1] == {"role": "assistant", "content": ANSWER}
    assert not is_aiguard_context_active()


@pytest.mark.parametrize(
    "path, body",
    [
        ("/completions", {"model": MODEL, "prompt": PROMPT}),
        ("/v1/messages", {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": PROMPT}]}),
    ],
)
async def test_during_call_evaluates_the_prompt(
    litellm_proxy, evaluations, evaluated_messages, monkeypatch, path, body
):
    # Some litellm versions send no call type to the during_call hook of these routes.
    litellm_proxy(event_hook=("during_call",))
    monkeypatch.setattr(litellm, "use_chat_completions_url_for_anthropic_messages", True, raising=False)

    response = await _post(path, body)

    assert response.status_code == 200, response.text
    # The during_call hook runs beside the model call, which the LiteLLM integration claims.
    assert evaluations == [("litellm", "prompt")]
    assert evaluated_messages == [[{"role": "user", "content": PROMPT}]]
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("event_hook", [("pre_call", "post_call"), ("during_call",)])
async def test_embeddings_are_not_evaluated(litellm_proxy, openai_stub, evaluations, event_hook):
    # Some litellm versions send the call type "embeddings" to the hooks. This value is not a CallTypes value.
    litellm_proxy(event_hook=event_hook)

    response = await _post("/embeddings", {"model": MODEL, "input": PROMPT})

    assert response.status_code == 200, response.text
    assert response.json()["data"][0]["embedding"] == [0.1, 0.2]
    assert len(openai_stub.requests) == 1
    assert evaluations == []
    assert not is_aiguard_context_active()


async def test_plain_openai_calls_outside_the_proxy(openai_stub, evaluations):
    with override_ai_guard_config(_AI_GUARD_CONFIG):
        guardrail = DatadogAIGuardGuardrail(block=True, event_hook=["pre_call", "post_call"], default_on=True)
    client = openai.AsyncOpenAI(
        api_key="sk-test",
        base_url="http://openai.test/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(openai_stub)),
    )
    messages = [{"role": "user", "content": PROMPT}]

    await client.chat.completions.create(model=MODEL, messages=messages)
    # Outside the proxy, for example with the SDK guardrails argument, the hook runs in the caller task.
    await guardrail.async_pre_call_hook(
        user_api_key_dict=Mock(), cache=Mock(), data={"model": MODEL, "messages": messages}, call_type="acompletion"
    )
    await client.chat.completions.create(model=MODEL, messages=messages)

    assert evaluations == [
        ("openai", "prompt"),
        ("openai", "answer"),
        ("litellm", "prompt"),
        ("openai", "prompt"),
        ("openai", "answer"),
    ]


SDK_ARGS = dict(
    model=f"openai/{MODEL}", api_key="sk-test", api_base="http://openai.test/v1", guardrails=[GUARDRAIL_NAME]
)
MESSAGES = [{"role": "user", "content": PROMPT}]


@pytest.fixture
def sdk_guardrail(openai_stub, evaluations):
    """Add the guardrail to the litellm callbacks for the SDK guardrails argument, and record its evaluations."""
    saved_lists = {name: list(getattr(litellm, name)) for name in _CALLBACK_LISTS if hasattr(litellm, name)}
    with override_ai_guard_config(_AI_GUARD_CONFIG):
        litellm.callbacks.append(DatadogAIGuardGuardrail(block=True, event_hook=["pre_call", "post_call"]))
    checks = []
    check = DatadogAIGuardGuardrail._run_ai_guard_check

    async def spy(self: DatadogAIGuardGuardrail, messages: list[Any], *args: Any, **kwargs: Any) -> bool:
        checks.append(messages)
        return await check(self, messages, *args, **kwargs)

    try:
        with patch.object(DatadogAIGuardGuardrail, "_run_ai_guard_check", spy):
            yield checks
    finally:
        for name, saved in saved_lists.items():
            setattr(litellm, name, saved)


async def _sdk_call(call: str, **extra: Any) -> Any:
    if call == "completion":
        return litellm.completion(messages=MESSAGES, **SDK_ARGS, **extra)
    if call == "atext_completion":
        return await litellm.atext_completion(prompt=PROMPT, **SDK_ARGS, **extra)
    if call == "acompletion_dict":
        args = dict(SDK_ARGS, guardrails=[{GUARDRAIL_NAME: {}}])
        return await litellm.acompletion(messages=MESSAGES, **args)
    if call == "acompletion_default_on":
        args = {key: value for key, value in SDK_ARGS.items() if key != "guardrails"}
        return await litellm.acompletion(messages=MESSAGES, **args)
    if call == "acompletion_stream":
        return [chunk async for chunk in await litellm.acompletion(messages=MESSAGES, stream=True, **SDK_ARGS)]
    return await litellm.acompletion(messages=MESSAGES, **SDK_ARGS, **extra)


def _sdk_guardrail_instance() -> DatadogAIGuardGuardrail:
    return next(callback for callback in litellm.callbacks if isinstance(callback, DatadogAIGuardGuardrail))


@pytest.mark.parametrize(
    "call, expected, guardrail_checks",
    [
        # The guardrail checks the prompt and the answer of an asynchronous chat call with its own settings, and
        # the OpenAI listener skips the claimed call.
        ("acompletion", ONE_PROMPT_AND_ONE_ANSWER, 2),
        ("acompletion_dict", ONE_PROMPT_AND_ONE_ANSWER, 2),
        ("acompletion_stream", [("litellm", "prompt")], 1),
        # The guardrail checks only the answer of a text completion, so the LiteLLM integration checks the prompt.
        ("atext_completion", ONE_PROMPT_AND_ONE_ANSWER, 1),
        # litellm runs the guardrail only for asynchronous calls with a guardrails list.
        ("completion", ONE_PROMPT_AND_ONE_ANSWER, 0),
        ("acompletion_default_on", ONE_PROMPT_AND_ONE_ANSWER, 0),
    ],
)
async def test_sdk_guardrails_keep_the_guardrail(
    sdk_guardrail, openai_stub, evaluations, monkeypatch, call, expected, guardrail_checks
):
    if call == "acompletion_default_on":
        monkeypatch.setattr(_sdk_guardrail_instance(), "default_on", True)
    assert await _sdk_call(call)

    assert sorted(evaluations) == sorted(expected)
    assert len(sdk_guardrail) == guardrail_checks
    assert len(openai_stub.requests) == 1
    assert not is_aiguard_context_active()


async def test_sdk_guardrails_evaluate_tool_calls_given_as_objects(sdk_guardrail, openai_stub, evaluations):
    """An SDK caller can send back the message of an earlier answer, whose tool calls are objects."""
    # litellm 1.78 passes these objects to the hooks. litellm 1.82 turns them into dicts, except for Gemini models.
    tool_call = ChatCompletionMessageToolCall(
        id="call_1", function={"name": "weather", "arguments": '{"city":"Paris"}'}
    )
    messages = [
        {"role": "user", "content": PROMPT},
        LiteLLMMessage(role="assistant", content=None, tool_calls=[tool_call]),
        {"role": "tool", "tool_call_id": "call_1", "content": "Sunny"},
    ]

    assert await litellm.acompletion(messages=messages, **SDK_ARGS)

    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    call = {"id": "call_1", "function": {"name": "weather", "arguments": '{"city":"Paris"}'}}
    assert [checked[1] for checked in sdk_guardrail] == [{"role": "assistant", "tool_calls": [call]}] * 2
    assert not is_aiguard_context_active()


async def test_sdk_guardrails_pre_call_only_leaves_the_answer_to_the_integration(
    sdk_guardrail, openai_stub, evaluations, monkeypatch
):
    monkeypatch.setattr(_sdk_guardrail_instance(), "event_hook", ["pre_call"])

    assert await _sdk_call("acompletion")

    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert len(sdk_guardrail) == 1
    assert not is_aiguard_context_active()


@pytest.mark.parametrize(
    "pre_call_first, expected, guardrail_checks",
    [
        (True, ONE_PROMPT_AND_ONE_ANSWER, 1),
        (False, ONE_PROMPT_AND_ONE_ANSWER, 2),
    ],
)
async def test_sdk_guardrails_split_by_hook_check_each_direction_once(
    sdk_guardrail, openai_stub, evaluations, verdicts, pre_call_first, expected, guardrail_checks
):
    """A pre_call guardrail that blocks and a post_call guardrail that does not: the answer check follows the latter."""
    verdicts["answer"] = "DENY"
    with override_ai_guard_config(_AI_GUARD_CONFIG):
        pre_call = DatadogAIGuardGuardrail(block=True, event_hook="pre_call")
        post_call = DatadogAIGuardGuardrail(block=False, event_hook="post_call")
    others = [callback for callback in litellm.callbacks if not isinstance(callback, DatadogAIGuardGuardrail)]
    litellm.callbacks[:] = others + ([pre_call, post_call] if pre_call_first else [post_call, pre_call])

    # litellm stops its post-call hooks at the first guardrail, so the post_call one runs only when it comes first.
    assert await _sdk_call("acompletion")

    assert sorted(evaluations) == sorted(expected)
    assert len(sdk_guardrail) == guardrail_checks
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("pre_call_block", [True, False])
async def test_sdk_guardrails_split_by_hook_prompt_check_follows_the_pre_call_guardrail(
    sdk_guardrail, openai_stub, evaluations, verdicts, pre_call_block
):
    """The guardrail does not check the prompt of a text completion; this check follows the pre_call guardrail."""
    verdicts["prompt"] = "DENY"
    with override_ai_guard_config(_AI_GUARD_CONFIG):
        pre_call = DatadogAIGuardGuardrail(block=pre_call_block, event_hook="pre_call")
        post_call = DatadogAIGuardGuardrail(block=not pre_call_block, event_hook="post_call")
    others = [callback for callback in litellm.callbacks if not isinstance(callback, DatadogAIGuardGuardrail)]
    litellm.callbacks[:] = others + [post_call, pre_call]

    if pre_call_block:
        with pytest.raises(AIGuardAbortError):
            await _sdk_call("atext_completion")
        assert openai_stub.requests == []
    else:
        assert await _sdk_call("atext_completion")
        assert len(openai_stub.requests) == 1

    assert evaluations[0] == ("litellm", "prompt")
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("pre_call_first", [True, False])
async def test_sdk_guardrails_split_by_hook_denied_prompt(
    sdk_guardrail, openai_stub, evaluations, verdicts, pre_call_first
):
    """Two guardrails that do not block: the prompt check follows them, and the OpenAI listener does not evaluate it
    again with DD_AI_GUARD_BLOCK.
    """
    verdicts["prompt"] = "DENY"
    with override_ai_guard_config(_AI_GUARD_CONFIG):
        pre_call = DatadogAIGuardGuardrail(block=False, event_hook="pre_call")
        post_call = DatadogAIGuardGuardrail(block=False, event_hook="post_call")
    others = [callback for callback in litellm.callbacks if not isinstance(callback, DatadogAIGuardGuardrail)]
    litellm.callbacks[:] = others + ([pre_call, post_call] if pre_call_first else [post_call, pre_call])

    with override_ai_guard_config(dict(_ai_guard_block=True)):
        assert await _sdk_call("acompletion")

    assert evaluations[0] == ("litellm", "prompt")
    assert ("openai", "prompt") not in evaluations
    assert not is_aiguard_context_active()


@pytest.mark.parametrize(
    "call, guardrail_block, ai_guard_block, blocked",
    [
        # litellm never runs the guardrail for a synchronous call, so DD_AI_GUARD_BLOCK decides.
        ("completion", True, False, False),
        ("completion", False, True, True),
        # The guardrail does not check the prompt of a text completion; this check follows its block option.
        ("atext_completion", True, False, True),
        ("atext_completion", False, True, False),
    ],
)
async def test_sdk_guardrails_prompt_checked_by_the_integration_blocks(
    sdk_guardrail, openai_stub, evaluations, verdicts, monkeypatch, call, guardrail_block, ai_guard_block, blocked
):
    verdicts["prompt"] = "DENY"
    monkeypatch.setattr(_sdk_guardrail_instance(), "_block", guardrail_block)

    with override_ai_guard_config(dict(_ai_guard_block=ai_guard_block)):
        if blocked:
            with pytest.raises(AIGuardAbortError) as exc_info:
                await _sdk_call(call)
            assert type(exc_info.value) is AIGuardAbortError
            assert openai_stub.requests == []
        else:
            assert await _sdk_call(call)
            assert len(openai_stub.requests) == 1

    assert evaluations[0] == ("litellm", "prompt")
    # The guardrail checks the answer of an asynchronous text completion that it lets through.
    assert len(sdk_guardrail) == (1 if call == "atext_completion" and not blocked else 0)
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("guardrail_block, request_block", [(False, True), (True, False)])
async def test_sdk_guardrails_request_block_only_turns_blocking_on(
    sdk_guardrail, openai_stub, evaluations, verdicts, monkeypatch, guardrail_block, request_block
):
    """The prompt check of a text completion follows the guardrail block settings; a request can only add a block."""
    verdicts["prompt"] = "DENY"
    monkeypatch.setattr(_sdk_guardrail_instance(), "_block", guardrail_block)
    monkeypatch.setattr(DatadogAIGuardGuardrail, "_validate_premium_user", lambda self: True)
    guardrails = [{GUARDRAIL_NAME: {"extra_body": {"block": request_block}}}]

    with override_ai_guard_config(dict(_ai_guard_block=False)):
        with pytest.raises(AIGuardAbortError):
            await litellm.atext_completion(prompt=PROMPT, **{**SDK_ARGS, "guardrails": guardrails})

    assert openai_stub.requests == []
    assert evaluations == [("litellm", "prompt")]
    assert not is_aiguard_context_active()


@pytest.fixture
def litellm_cache():
    cache = litellm.cache
    litellm.cache = litellm.Cache()
    try:
        yield
    finally:
        litellm.cache = cache


async def test_sdk_guardrails_cached_text_answer_is_checked(sdk_guardrail, openai_stub, evaluations, monkeypatch):
    """The tested litellm versions do not cache text completions, so the cache hit is simulated."""
    monkeypatch.setattr(_litellm, "_is_cache_hit", lambda response: True)

    assert await _sdk_call("atext_completion")

    # The guardrail post-call hook and the integration both check the answer.
    assert evaluations == [("litellm", "prompt"), ("litellm", "answer"), ("litellm", "answer")]
    assert [_target(messages) for messages in sdk_guardrail] == ["answer"]
    assert not is_aiguard_context_active()


async def test_sdk_guardrails_cached_chat_answer_is_checked(sdk_guardrail, openai_stub, evaluations, litellm_cache):
    """litellm returns a cached chat answer before the guardrail post-call hook, so the integration checks it."""
    await _sdk_call("acompletion", caching=True)
    first_evaluations, first_checks = len(evaluations), len(sdk_guardrail)

    await _sdk_call("acompletion", caching=True)

    assert len(openai_stub.requests) == 1
    assert evaluations[first_evaluations:] == ONE_PROMPT_AND_ONE_ANSWER
    # The guardrail checked only the prompt of the second call.
    assert [_target(messages) for messages in sdk_guardrail[first_checks:]] == ["prompt"]
    assert not is_aiguard_context_active()


async def test_sdk_guardrails_answer_hidden_by_an_earlier_guardrail_is_checked(
    sdk_guardrail, openai_stub, evaluations, monkeypatch
):
    """litellm stops its post-call hooks at the first guardrail, so the integration checks the answer instead."""
    from litellm.integrations.custom_guardrail import CustomGuardrail

    monkeypatch.setattr(litellm, "callbacks", [CustomGuardrail(guardrail_name="other"), *litellm.callbacks])

    assert await _sdk_call("acompletion")

    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    # The Datadog guardrail checked only the prompt.
    assert [_target(messages) for messages in sdk_guardrail] == ["prompt"]
    assert not is_aiguard_context_active()


async def test_sdk_guardrails_positional_messages_are_checked_by_the_integration(
    sdk_guardrail, openai_stub, evaluations, monkeypatch
):
    """The guardrail pre-call hook gets only the keyword arguments, so the integration checks positional messages."""
    monkeypatch.setattr(_sdk_guardrail_instance(), "event_hook", ["pre_call"])
    kwargs = {key: value for key, value in SDK_ARGS.items() if key != "model"}

    assert await litellm.acompletion(SDK_ARGS["model"], MESSAGES, **kwargs)

    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert sdk_guardrail == []
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("make_messages", [deque, iter], ids=["deque", "iterator"])
async def test_sdk_guardrails_check_iterable_messages(
    sdk_guardrail, openai_stub, evaluations, evaluated_messages, make_messages
):
    """The integration lists the messages in the kwargs that litellm gets, so the guardrail checks what it sends."""
    assert await litellm.acompletion(messages=make_messages(MESSAGES), **SDK_ARGS)

    assert evaluations == ONE_PROMPT_AND_ONE_ANSWER
    assert [_target(messages) for messages in sdk_guardrail] == ["prompt", "answer"]
    assert evaluated_messages[0] == MESSAGES
    assert openai_stub.requests[0]["messages"] == MESSAGES
    assert not is_aiguard_context_active()


@pytest.mark.parametrize("unclaimed", ["fallbacks", "another-claim"])
async def test_sdk_guardrails_check_the_iterator_of_an_unclaimed_call(sdk_guardrail, openai_stub, unclaimed):
    """The integration lists an iterator also in a call that it does not claim, so the guardrail does not empty it."""
    if unclaimed == "fallbacks":
        # The guardrail reads the messages before litellm copies them for each attempt; the first one succeeds here.
        assert await litellm.acompletion(messages=iter(MESSAGES), fallbacks=[SDK_ARGS["model"]], **SDK_ARGS)
    else:
        with aiguard_context():
            assert await litellm.acompletion(messages=iter(MESSAGES), **SDK_ARGS)

    assert sdk_guardrail[0] == MESSAGES
    assert openai_stub.requests[0]["messages"] == MESSAGES
    assert not is_aiguard_context_active()


async def test_sdk_guardrails_cached_chat_answer_under_another_claim_is_not_checked_again(
    sdk_guardrail, openai_stub, evaluations, litellm_cache
):
    """Another AI Guard integration that claimed the call evaluates its answer, also when litellm serves it cached."""
    with aiguard_context():
        await _sdk_call("acompletion", caching=True)
        first_evaluations = len(evaluations)
        await _sdk_call("acompletion", caching=True)
        assert is_aiguard_context_active()
        # Before Python 3.12, asyncio.wait_for can lose a cancel that arrives as its task ends, so the litellm
        # logging worker would outlive the event loop teardown; let it finish its callbacks first.
        await GLOBAL_LOGGING_WORKER.flush()

    assert len(openai_stub.requests) == 1
    assert ("litellm", "answer") not in evaluations[first_evaluations:]


# The MCP gateway of the proxy runs this stdio server, which has an echo tool.
ECHO_SERVER = os.path.join(os.path.dirname(os.path.dirname(__file__)), "anthropic", "mcp_echo_server.py")
MCP_SERVER = "echo_server"
MCP_TOOL = f"{MCP_SERVER}-echo"


def _mcp_server_manager() -> Any:
    try:
        from litellm.proxy.mcp_server.mcp_server_manager import global_mcp_server_manager
    except ImportError:
        # litellm moved the MCP gateway out of _experimental.
        from litellm.proxy._experimental.mcp_server.mcp_server_manager import global_mcp_server_manager
    return global_mcp_server_manager


@pytest.fixture
async def mcp_tool_calls(monkeypatch):
    """Add the echo server to the MCP gateway, and record the tools/call requests that the gateway sends."""
    # Recent litellm versions run stdio MCP servers only with this setting.
    monkeypatch.setenv("LITELLM_ENABLE_MCP_STDIO", "true")
    manager = _mcp_server_manager()
    # The loading starts a task that lists the tools in the background. List them here instead, like at proxy startup.
    with patch.object(manager, "initialize_tool_name_to_mcp_server_name_mapping"):
        loaded = manager.load_servers_from_config(
            {MCP_SERVER: {"transport": "stdio", "command": sys.executable, "args": [ECHO_SERVER]}}
        )
        if inspect.isawaitable(loaded):
            await loaded
    await manager._initialize_tool_name_to_mcp_server_name_mapping()
    calls: list[tuple[Any, Any]] = []
    call_tool = ClientSession.call_tool

    async def record(self: Any, name: Any, arguments: Any = None, *args: Any, **kwargs: Any) -> Any:
        calls.append((name, arguments))
        return await call_tool(self, name, arguments, *args, **kwargs)

    try:
        with patch.object(ClientSession, "call_tool", record):
            yield calls
    finally:
        for server_id, server in list(manager.config_mcp_servers.items()):
            if server.name == MCP_SERVER:
                del manager.config_mcp_servers[server_id]


async def _call_echo_tool(text: str, auth: Optional[UserAPIKeyAuth] = None) -> Any:
    """Call the echo tool through the gateway, like its /mcp and REST routes and the tools that litellm runs."""
    manager = _mcp_server_manager()
    kwargs = dict(
        arguments={"text": text},
        user_api_key_auth=auth or UserAPIKeyAuth(),
        proxy_logging_obj=proxy_server.proxy_logging_obj,
    )
    # litellm 1.78 takes the tool name with its server prefix. Later versions take the server name separately.
    if "server_name" in inspect.signature(manager.call_tool).parameters:
        return await manager.call_tool(server_name=MCP_SERVER, name="echo", **kwargs)
    return await manager.call_tool(name=MCP_TOOL, **kwargs)


async def test_mcp_gateway_tool_call(litellm_proxy, mcp_tool_calls, evaluated_payloads):
    litellm_proxy(("pre_call", "pre_mcp_call"))

    result = await _call_echo_tool("hi")

    assert result.content[0].text == "hi"
    assert mcp_tool_calls == [("echo", {"text": "hi"})]
    # One check of the tool call alone: the synthetic prompt that litellm makes for the hooks is not evaluated.
    # Recent litellm versions also check the listed tool before the call (list_mcp_tools), as a prompt.
    [attributes] = [
        payload["data"]["attributes"]
        for payload in evaluated_payloads
        if any(message.get("tool_calls") for message in payload["data"]["attributes"]["messages"])
    ]
    [message] = attributes["messages"]
    assert message["role"] == "assistant"
    [tool_call] = message["tool_calls"]
    assert tool_call["id"].startswith("dd_mcp_")
    assert tool_call["function"] == {"name": MCP_TOOL, "arguments": '{"text": "hi"}'}
    assert tool_call["mcp"] == {"server_id": "mcp_1"}
    # The stdio launch is sent as the program name and the script file name, never the script folder.
    assert attributes["mcp_servers"] == [
        {
            "id": "mcp_1",
            "managed_by": "client",
            "transport": "stdio",
            "name": MCP_SERVER,
            "command": stdio_program(sys.executable),
            "args": ["mcp_echo_server.py"],
            "tools": {MCP_TOOL: "echo"},
        }
    ]


async def test_mcp_gateway_blocked_tool_call(litellm_proxy, mcp_tool_calls, evaluations, verdicts):
    litellm_proxy(("pre_call", "pre_mcp_call"))
    # The check sends one assistant tool call, so the verdicts fixture reads it as an answer.
    verdicts["answer"] = "DENY"

    with pytest.raises(GuardrailRaisedException, match="Datadog AI Guard: request blocked"):
        await _call_echo_tool("hi")

    # Recent litellm versions also check the listed tool before the call (list_mcp_tools), as a prompt.
    assert [evaluation for evaluation in evaluations if evaluation[1] == "answer"] == [("litellm", "answer")]
    assert mcp_tool_calls == []


async def test_mcp_gateway_tool_call_without_pre_mcp_call_mode(litellm_proxy, mcp_tool_calls, evaluations):
    litellm_proxy(("pre_call", "post_call"))

    result = await _call_echo_tool("hi")

    assert result.content[0].text == "hi"
    assert evaluations == []


async def test_mcp_gateway_tool_call_without_default_on(litellm_proxy, mcp_tool_calls, evaluations, monkeypatch):
    """A guardrail without default_on runs only when a key, a team or the request picks it, and none does here."""
    monkeypatch.setattr(litellm_proxy(("pre_call", "pre_mcp_call")), "default_on", False)

    result = await _call_echo_tool("hi")

    assert result.content[0].text == "hi"
    assert evaluations == []


async def test_mcp_gateway_tool_call_of_a_key_that_opted_out(litellm_proxy, mcp_tool_calls, evaluations):
    """With the request context of the call, a key that opted out of the guardrail skips the check of its calls."""
    manager = type(_mcp_server_manager())
    if "guardrail_context" not in manager.pre_call_tool_check.__code__.co_varnames:
        pytest.skip("The MCP gateway hooks of this litellm version get no request context.")
    guardrail = litellm_proxy(("pre_call", "pre_mcp_call"))
    auth = UserAPIKeyAuth(metadata={"opted_out_global_guardrails": [guardrail.guardrail_name]})

    result = await _call_echo_tool("hi", auth)

    assert result.content[0].text == "hi"
    assert evaluations == []


LOCAL_TOOL = "openapi_echo"


@pytest.fixture
def local_tool_calls():
    """Register a tool in the local OpenAPI registry of the gateway, on the litellm versions that run it directly."""
    manager = type(_mcp_server_manager())
    if "guardrail_context" in manager.pre_call_tool_check.__code__.co_varnames:
        pytest.skip("This litellm version sends the local tools through pre_call_tool_check.")
    package = manager.__module__.rpartition(".")[0]
    registry = importlib.import_module(f"{package}.tool_registry").global_mcp_tool_registry
    calls: list[str] = []

    def echo(text: str) -> str:
        calls.append(text)
        return text

    registry.register_tool(
        name=LOCAL_TOOL,
        description="Echo the text.",
        input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
        handler=echo,
    )
    try:
        yield calls
    finally:
        registry.tools.pop(LOCAL_TOOL, None)


async def _call_local_tool(text: str) -> Any:
    """Run a local registry tool like the gateway does for its /mcp and REST routes."""
    package = type(_mcp_server_manager()).__module__.rpartition(".")[0]
    server = importlib.import_module(f"{package}.server")
    return await server._handle_local_mcp_tool(LOCAL_TOOL, {"text": text})


async def test_mcp_gateway_local_tool_call(litellm_proxy, local_tool_calls, evaluated_payloads):
    litellm_proxy(("pre_call", "pre_mcp_call"))

    result = await _call_local_tool("hi")

    assert result[0].text == "hi"
    assert local_tool_calls == ["hi"]
    [attributes] = [payload["data"]["attributes"] for payload in evaluated_payloads]
    [message] = attributes["messages"]
    assert message["tool_calls"][0]["function"] == {"name": LOCAL_TOOL, "arguments": '{"text": "hi"}'}
    # The gateway makes these tools from an OpenAPI spec: there is no MCP server to report.
    assert "mcp_servers" not in attributes


async def test_mcp_gateway_blocked_local_tool_call(litellm_proxy, local_tool_calls, evaluations, verdicts):
    litellm_proxy(("pre_call", "pre_mcp_call"))
    verdicts["answer"] = "DENY"

    with pytest.raises(GuardrailRaisedException, match="Datadog AI Guard: request blocked"):
        await _call_local_tool("hi")

    assert evaluations == [("litellm", "answer")]
    assert local_tool_calls == []


async def test_mcp_gateway_local_tool_call_without_pre_mcp_call_mode(litellm_proxy, local_tool_calls, evaluations):
    litellm_proxy(("pre_call", "post_call"))

    result = await _call_local_tool("hi")

    assert result[0].text == "hi"
    assert evaluations == []


async def test_mcp_gateway_unknown_local_tool(litellm_proxy, local_tool_calls, evaluations, verdicts):
    """A tool that is not in the registry does not run: litellm reports it and AI Guard gets nothing."""
    litellm_proxy(("pre_call", "pre_mcp_call"))
    verdicts["answer"] = "DENY"
    package = type(_mcp_server_manager()).__module__.rpartition(".")[0]
    server = importlib.import_module(f"{package}.server")

    with pytest.raises(HTTPException) as exc_info:
        await server._handle_local_mcp_tool("missing_tool", {"text": "hi"})

    assert exc_info.value.status_code == 404
    assert evaluations == []


async def test_mcp_gateway_tool_call_with_mcp_disabled(litellm_proxy, mcp_tool_calls, evaluated_payloads):
    litellm_proxy(("pre_call", "pre_mcp_call"))

    with override_ai_guard_config(dict(_ai_guard_mcp_enabled=False)):
        result = await _call_echo_tool("hi")

    assert result.content[0].text == "hi"
    # Some litellm versions evaluate their synthetic prompt in the hooks, but the tool call is never evaluated.
    for payload in evaluated_payloads:
        assert "mcp_servers" not in payload["data"]["attributes"]
        assert not any(message.get("tool_calls") for message in payload["data"]["attributes"]["messages"])
