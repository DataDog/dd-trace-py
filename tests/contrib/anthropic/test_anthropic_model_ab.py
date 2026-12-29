"""Model A/B on the anthropic SDK: an experiment swaps the model of a messages.create call.

The wire request is captured with a recording httpx transport, so the whole SDK path runs and the model
asserted on is the one that would have reached Anthropic's API.
"""

import json
from typing import Any
from typing import Optional
from unittest import mock

import pytest

from ddtrace.contrib.internal.anthropic._constants import TAG_MODEL
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._model_ab.providers import anthropic as anthropic_rules
from ddtrace.llmobs._utils import get_llmobs_model_name
from tests.llmobs._model_ab_utils import CONNECTION_FAILED
from tests.llmobs._model_ab_utils import ML_APP
from tests.llmobs._model_ab_utils import CapturedRequests
from tests.llmobs._model_ab_utils import ProviderError
from tests.llmobs._model_ab_utils import assert_model_ab_fields
from tests.llmobs._model_ab_utils import body_model
from tests.llmobs._model_ab_utils import create_model_ab_flag
from tests.llmobs._model_ab_utils import recording_transport
from tests.llmobs.test_model_ab import EXPERIMENT_ID
from tests.llmobs.test_model_ab import FLAG_KEY
from tests.llmobs.test_model_ab import deliver
from tests.llmobs.test_model_ab import model_ab_enabled  # noqa: F401
from tests.llmobs.test_model_ab import require_openfeature_sdk  # noqa: F401
from tests.llmobs.test_model_ab import reset_feature_flag_state  # noqa: F401
from tests.utils import override_global_config


ORIGINAL = "claude-3-5-haiku-latest"
REPLACEMENT = "claude-sonnet-4-5"
ANTHROPIC_API = "https://api.anthropic.com"

BASE_FIELDS = {LLMOBS_STRUCT.AB_BASE_MODEL: ORIGINAL}
EXPERIMENT_FIELDS = {**BASE_FIELDS, LLMOBS_STRUCT.AB_EXPERIMENT_ID: EXPERIMENT_ID}


# ---------------------------------------------------------------------------
# A fake Anthropic API
# ---------------------------------------------------------------------------


class AnthropicRequests(CapturedRequests):
    """Answers /v1/messages like Anthropic does, echoing back the model that was asked for."""

    def respond(self, httpx_mod, request):
        url, body = self.requests[-1]
        model = body_model(url, body)
        error = self.fail_models.get(model)
        if error is not None:
            if error.status == CONNECTION_FAILED:
                raise httpx_mod.ConnectError("connection refused", request=request)
            return httpx_mod.Response(error.status, json=error.payload, request=request)
        if body.get("stream"):
            return httpx_mod.Response(
                200, headers={"content-type": "text/event-stream"}, content=_sse(model), request=request
            )
        return httpx_mod.Response(200, json=_message(model), request=request)


def _message(model: Optional[str]) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "Hello!"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 8, "output_tokens": 2},
    }


def _sse(model: Optional[str]) -> bytes:
    start = {**_message(model), "content": [], "stop_reason": None, "usage": {"input_tokens": 8, "output_tokens": 1}}
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello!"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        },
        {"type": "message_stop"},
    ]
    return "".join("event: %s\ndata: %s\n\n" % (event["type"], json.dumps(event)) for event in events).encode()


def anthropic_error(status: int, error_type: str, error_code: Optional[str] = None) -> ProviderError:
    error: dict[str, Any] = {"type": error_type, "message": "rejected"}
    if error_code is not None:
        error["details"] = {"error_code": error_code}
    return ProviderError(status, {"type": "error", "error": error})


def _httpx():
    """The httpx module the installed anthropic validates ``http_client`` against."""
    from anthropic import _base_client

    # anthropic>=1 uses httpx2; older releases use httpx.
    return getattr(_base_client, "httpx2", None) or _base_client.httpx


def client(anthropic, captured, base_url=ANTHROPIC_API):
    httpx_mod = _httpx()
    return anthropic.Anthropic(
        api_key="<not-a-real-key>",
        base_url=base_url,
        max_retries=0,
        http_client=httpx_mod.Client(transport=recording_transport(httpx_mod, captured)),
    )


def async_client(anthropic, captured, base_url=ANTHROPIC_API):
    httpx_mod = _httpx()
    return anthropic.AsyncAnthropic(
        api_key="<not-a-real-key>",
        base_url=base_url,
        max_retries=0,
        http_client=httpx_mod.AsyncClient(transport=recording_transport(httpx_mod, captured)),
    )


MESSAGES = [{"role": "user", "content": "Hello"}]


def create(anthropic, captured, stream=False, model=ORIGINAL, **kwargs):
    resp = client(anthropic, captured, **kwargs).messages.create(
        model=model, max_tokens=16, messages=MESSAGES, stream=stream
    )
    return list(resp) if stream else resp


async def acreate(anthropic, captured, stream=False, model=ORIGINAL, **kwargs):
    resp = await async_client(anthropic, captured, **kwargs).messages.create(
        model=model, max_tokens=16, messages=MESSAGES, stream=stream
    )
    return [event async for event in resp] if stream else resp


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ab_llmobs(request, anthropic, tracer):
    """LLMObs with the anthropic contrib patched; model A/B is on when the test asks for model_ab_enabled."""
    if "model_ab_enabled" in request.fixturenames:
        # Flags start with LLMObs, so the feature must be on before it is enabled.
        request.getfixturevalue("model_ab_enabled")
    with override_global_config({"_llmobs_ml_app": ML_APP, "env": "staging", "_dd_api_key": "<not-a-real-key>"}):
        LLMObs.enable(_tracer=tracer, agentless_enabled=False, integrations_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        LLMObs._instance._llmobs_span_writer = mock.MagicMock()
        yield LLMObs
    LLMObs.disable()


@pytest.fixture
def captured():
    return AnthropicRequests()


def swap_flag(replacement=REPLACEMENT, **kwargs):
    return create_model_ab_flag(FLAG_KEY, ORIGINAL, {"variant": replacement}, **kwargs)


@pytest.fixture
def experiment(model_ab_enabled, ab_llmobs):  # noqa: F811
    # Delivered once LLMObs has started the Feature Flags provider, as an application would receive it.
    deliver(swap_flag(allocation_key="experiment-" + EXPERIMENT_ID))


def one_llm_span(test_spans):
    spans = [span for trace in test_spans.pop_traces() for span in trace if span.name.startswith("anthropic")]
    assert len(spans) == 1, "expected exactly one anthropic span, got %s" % [span.name for span in spans]
    return spans[0]


def assert_model_sent(span, model):
    """The APM tag and the LLMObs model name both name the model that reached the wire."""
    assert span.get_tag(TAG_MODEL) == model
    assert get_llmobs_model_name(span) == model


# ---------------------------------------------------------------------------
# Swapping on every send path
# ---------------------------------------------------------------------------

STREAM = pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])


@STREAM
def test_treatment_swaps_the_model(anthropic, captured, experiment, ab_llmobs, test_spans, stream):
    create(anthropic, captured, stream=stream)

    assert captured.models == [REPLACEMENT]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    assert_model_sent(span, REPLACEMENT)


@STREAM
async def test_async_treatment_swaps_the_model(anthropic, captured, experiment, ab_llmobs, test_spans, stream):
    await acreate(anthropic, captured, stream=stream)

    assert captured.models == [REPLACEMENT]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    assert_model_sent(span, REPLACEMENT)


def test_beta_messages_are_swapped_too(anthropic, captured, experiment, ab_llmobs, test_spans):
    if not hasattr(anthropic.Anthropic, "beta"):
        pytest.skip("this anthropic release has no beta messages")
    client(anthropic, captured).beta.messages.create(model=ORIGINAL, max_tokens=16, messages=MESSAGES)

    assert captured.models == [REPLACEMENT]
    assert_model_ab_fields(one_llm_span(test_spans), EXPERIMENT_FIELDS)


def test_control_sends_the_original(anthropic, captured, model_ab_enabled, ab_llmobs, test_spans):  # noqa: F811
    deliver(create_model_ab_flag(FLAG_KEY, ORIGINAL, {"control": None}, allocation_key="experiment-" + EXPERIMENT_ID))
    create(anthropic, captured)

    assert captured.models == [ORIGINAL]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    assert_model_sent(span, ORIGINAL)


# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------

MODEL_ATTRIBUTABLE = [
    pytest.param(anthropic_error(404, "not_found_error"), id="404-not-found"),
    pytest.param(anthropic_error(400, "invalid_request_error"), id="400-invalid-request"),
    pytest.param(anthropic_error(403, "permission_error"), id="403-permission"),
    pytest.param(anthropic_error(429, "rate_limit_error"), id="429-rate-limit"),
    pytest.param(anthropic_error(500, "api_error"), id="500"),
    pytest.param(anthropic_error(529, "overloaded_error"), id="529-overloaded"),
]

NOT_MODEL_ATTRIBUTABLE = [
    pytest.param(anthropic_error(401, "authentication_error"), id="401-auth"),
    pytest.param(anthropic_error(402, "billing_error"), id="402-billing"),
    pytest.param(anthropic_error(429, "rate_limit_error", "enforced_spend_limit_reached"), id="429-spend-limit"),
    pytest.param(anthropic_error(400, "invalid_request_error", "organization_on_hold"), id="400-org-on-hold"),
    pytest.param(ProviderError(CONNECTION_FAILED, {}), id="connection-failed"),
]


@STREAM
@pytest.mark.parametrize("error", MODEL_ATTRIBUTABLE)
def test_model_attributable_error_falls_back_once(anthropic, experiment, ab_llmobs, test_spans, stream, error):
    captured = AnthropicRequests(fail_models={REPLACEMENT: error})
    create(anthropic, captured, stream=stream)

    assert captured.models == [REPLACEMENT, ORIGINAL]
    span = one_llm_span(test_spans)
    reason = error.payload["error"]["type"]
    assert_model_ab_fields(span, {**EXPERIMENT_FIELDS, LLMOBS_STRUCT.AB_ERROR: reason})
    assert_model_sent(span, ORIGINAL)


@STREAM
async def test_async_model_attributable_error_falls_back_once(anthropic, experiment, ab_llmobs, test_spans, stream):
    captured = AnthropicRequests(fail_models={REPLACEMENT: anthropic_error(404, "not_found_error")})
    await acreate(anthropic, captured, stream=stream)

    assert captured.models == [REPLACEMENT, ORIGINAL]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, {**EXPERIMENT_FIELDS, LLMOBS_STRUCT.AB_ERROR: "not_found_error"})
    assert_model_sent(span, ORIGINAL)


@pytest.mark.parametrize("error", NOT_MODEL_ATTRIBUTABLE)
def test_other_errors_do_not_fall_back(anthropic, experiment, ab_llmobs, test_spans, error):
    captured = AnthropicRequests(fail_models={REPLACEMENT: error})
    with pytest.raises((anthropic.APIStatusError, anthropic.APIConnectionError)):
        create(anthropic, captured)

    assert captured.models == [REPLACEMENT]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    assert span.get_tag(TAG_MODEL) == REPLACEMENT


def test_a_failing_fallback_propagates(anthropic, experiment, ab_llmobs, test_spans):
    not_found = anthropic_error(404, "not_found_error")
    captured = AnthropicRequests(fail_models={REPLACEMENT: not_found, ORIGINAL: not_found})
    with pytest.raises(anthropic.NotFoundError):
        create(anthropic, captured)

    assert captured.models == [REPLACEMENT, ORIGINAL]


class _BodyOnlyError(Exception):
    """An error shaped like an older anthropic release's: the error type and code only in the body."""

    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        super().__init__("rejected")
        self.status_code = status_code
        self.body = payload


@pytest.mark.parametrize(
    "error,attributable",
    [(param.values[0], True) for param in MODEL_ATTRIBUTABLE]
    + [(param.values[0], False) for param in NOT_MODEL_ATTRIBUTABLE if param.values[0].status != CONNECTION_FAILED],
)
def test_classifier_reads_the_body_of_older_sdk_errors(error, attributable):
    exc = _BodyOnlyError(error.status, error.payload)
    assert anthropic_rules.is_model_attributable_error(exc) is attributable
    assert anthropic_rules.error_reason(exc) == error.payload["error"]["type"]


# ---------------------------------------------------------------------------
# Never swapped
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    ["https://my-proxy.example/anthropic", "http://localhost:4000", "https://api.anthropic.com.example"],
    ids=["proxy", "local", "lookalike-host"],
)
def test_other_hosts_are_not_swapped(anthropic, captured, experiment, ab_llmobs, test_spans, base_url):
    create(anthropic, captured, base_url=base_url)

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_stream_helper_is_not_swapped(anthropic, captured, experiment, ab_llmobs, test_spans):
    with client(anthropic, captured).messages.stream(model=ORIGINAL, max_tokens=16, messages=MESSAGES) as stream:
        stream.get_final_message()

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_model_in_extra_body_is_not_swapped(anthropic, captured, experiment, ab_llmobs, test_spans):
    client(anthropic, captured).messages.create(
        model=ORIGINAL, max_tokens=16, messages=MESSAGES, extra_body={"model": ORIGINAL}
    )

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_no_experiment_leaves_the_request_alone(anthropic, captured, model_ab_enabled, ab_llmobs, test_spans):  # noqa: F811
    create(anthropic, captured)

    assert captured.models == [ORIGINAL]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, BASE_FIELDS)
    assert_model_sent(span, ORIGINAL)


def test_disabled_feature_does_not_evaluate_flags(anthropic, captured, ab_llmobs, test_spans):
    deliver(swap_flag())
    with override_global_config({"_llmobs_model_ab_enabled": False}):
        with mock.patch("ddtrace.llmobs._model_ab.resolve.resolve_assignment") as resolve:
            create(anthropic, captured)

    resolve.assert_not_called()
    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})
