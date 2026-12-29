"""Model A/B on LangChain for models whose provider SDK is not installed in the LLMObs test environment.

ChatAnthropic applies a per-call model kwarg to the request body, so when the anthropic integration is off the
LangChain span is the LLM span and the swap happens in LangChain. Bedrock and Gemini models take no per-call
model override, so LangChain never swaps them; their own integrations do.

The default setup traces the provider's integration too. Its span is then the LLM span and the swap happens
there, once, for every supported provider; the last section of this module covers that.
"""

import asyncio
from dataclasses import dataclass
import importlib
import json
from typing import Any
from typing import Callable
from unittest import mock

import boto3
from botocore.config import Config
import pytest

import ddtrace
from ddtrace._monkey import _PATCHED_MODULES
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.anthropic.patch import unpatch as unpatch_anthropic
from ddtrace.ext import SpanTypes
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._contrib.langchain import _on_request_send
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from tests.contrib.botocore.test_bedrock_model_ab import FakeBedrock
from tests.contrib.google_genai.test_google_genai_model_ab import GeminiRequests
from tests.contrib.google_genai.test_google_genai_model_ab import gemini_error
from tests.contrib.google_genai.test_google_genai_model_ab import genai_httpx
from tests.llmobs._model_ab_utils import ML_APP
from tests.llmobs._model_ab_utils import CapturedRequests
from tests.llmobs._model_ab_utils import ProviderError
from tests.llmobs._model_ab_utils import assert_model_ab_fields
from tests.llmobs._model_ab_utils import create_model_ab_flag
from tests.llmobs._model_ab_utils import openai_httpx
from tests.llmobs._model_ab_utils import path_model
from tests.llmobs._model_ab_utils import recording_transport
from tests.llmobs.test_model_ab import EXPERIMENT_ID
from tests.llmobs.test_model_ab import FLAG_KEY
from tests.llmobs.test_model_ab import deliver
from tests.llmobs.test_model_ab import remote_config_flag_source
from tests.llmobs.test_model_ab import reset_feature_flag_state  # noqa: F401
from tests.llmobs.test_model_ab import swap_flag
from tests.utils import override_global_config


# Model A/B evaluates flags through the OpenFeature SDK; without it nothing is ever swapped.
pytest.importorskip("openfeature")
langchain_anthropic = pytest.importorskip("langchain_anthropic")

ORIGINAL = "claude-sonnet-4-5"
REPLACEMENT = "claude-haiku-4-5"
PATHS = ["invoke", "ainvoke", "stream", "astream"]
MODEL_TAG = "langchain.request.model"


@pytest.fixture
def llmobs(tracer, test_spans, langchain_core):
    """LLMObs with model A/B on and only LangChain traced, so the LangChain span is the LLM span."""
    LLMObs.disable()
    with override_global_config(
        {
            "_dd_api_key": "<not-a-real-key>",
            "_llmobs_ml_app": ML_APP,
            "env": "staging",
            "_llmobs_model_ab_enabled": True,
        }
    ):
        with remote_config_flag_source():
            LLMObs.enable(_tracer=tracer, integrations_enabled=False, agentless_enabled=False)
            LLMObs._instance._llmobs_span_writer.stop()
            LLMObs._instance._llmobs_span_writer = mock.MagicMock()
            yield LLMObs
    LLMObs.disable()


@pytest.fixture
def experiment(llmobs):
    deliver(swap_flag(original=ORIGINAL, replacement=REPLACEMENT, allocation_key="experiment-" + EXPERIMENT_ID))


class AnthropicRequests(CapturedRequests):
    """Answers requests the way Anthropic's Messages API does, echoing the model asked for."""

    def respond(self, httpx_mod, request):
        url, body = self.requests[-1]
        if body.get("model") in self.fail_models:
            return super().respond(httpx_mod, request)
        model = body.get("model")
        if body.get("stream"):
            return httpx_mod.Response(
                200, content=_sse(model), headers={"content-type": "text/event-stream"}, request=request
            )
        return httpx_mod.Response(200, json=_message(model, "Hello!", output_tokens=2), request=request)


def _message(model, text, output_tokens):
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": "end_turn" if text else None,
        "stop_sequence": None,
        "usage": {"input_tokens": 8, "output_tokens": output_tokens},
    }


def _sse(model):
    events = [
        {"type": "message_start", "message": _message(model, "", output_tokens=1)},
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


def anthropic_error(status, error_type, error_code=None):
    error = {"type": error_type, "message": "rejected"}
    if error_code is not None:
        error["details"] = {"error_code": error_code}
    return ProviderError(status, {"type": "error", "error": error})


@pytest.fixture
def captured():
    return AnthropicRequests()


def anthropic_httpx():
    """The httpx module the installed anthropic validates ``http_client`` against."""
    from anthropic import _base_client

    return getattr(_base_client, "httpx", None) or _base_client.httpx2


def chat_anthropic(captured, model=ORIGINAL, **kwargs):
    httpx = anthropic_httpx()
    return langchain_anthropic.ChatAnthropic(
        model=model,
        api_key="<not-a-real-key>",
        max_retries=0,
        http_client=httpx.Client(transport=recording_transport(httpx, captured)),
        http_async_client=httpx.AsyncClient(transport=recording_transport(httpx, captured)),
        **kwargs,
    )


def run(model, path, prompt="Hello"):
    if path == "invoke":
        return model.invoke(prompt)
    if path == "stream":
        return list(model.stream(prompt))
    if path == "ainvoke":
        return asyncio.run(model.ainvoke(prompt))

    async def _astream():
        return [chunk async for chunk in model.astream(prompt)]

    return asyncio.run(_astream())


def langchain_span(test_spans):
    [span] = [span for span in test_spans.pop() if span.name == "langchain.request"]
    return span


EXPERIMENT_FIELDS = {"ab_base_model": ORIGINAL, "ab_experiment_id": EXPERIMENT_ID}


@pytest.mark.parametrize("path", PATHS)
def test_chat_anthropic_swaps_the_model(path, experiment, test_spans, captured):
    model = chat_anthropic(captured)

    run(model, path)

    assert captured.models == [REPLACEMENT]
    span = langchain_span(test_spans)
    assert span.get_tag(MODEL_TAG) == REPLACEMENT
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    # The swap applies to this call only: the instance is shared, and other threads may be using it.
    assert model.model == ORIGINAL


def test_control_arm_sends_the_original_model(llmobs, test_spans, captured):
    deliver(create_model_ab_flag(FLAG_KEY, ORIGINAL, {"control": None}, allocation_key="experiment-" + EXPERIMENT_ID))

    run(chat_anthropic(captured), "invoke")

    assert captured.models == [ORIGINAL]
    span = langchain_span(test_spans)
    assert span.get_tag(MODEL_TAG) == ORIGINAL
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)


@pytest.mark.parametrize("path", PATHS)
def test_model_not_found_falls_back_to_the_original_model(path, experiment, test_spans):
    captured = AnthropicRequests(fail_models={REPLACEMENT: anthropic_error(404, "not_found_error")})

    run(chat_anthropic(captured), path)

    assert captured.models == [REPLACEMENT, ORIGINAL]
    span = langchain_span(test_spans)
    assert span.get_tag(MODEL_TAG) == ORIGINAL
    assert_model_ab_fields(span, {**EXPERIMENT_FIELDS, "ab_error": "not_found_error"})


@pytest.mark.parametrize(
    "error",
    [
        anthropic_error(401, "authentication_error"),
        anthropic_error(402, "billing_error"),
        anthropic_error(429, "rate_limit_error", "enforced_spend_limit_reached"),
        ProviderError.connection_failed(),
    ],
    ids=["auth", "billing", "spend_limit", "connection"],
)
@pytest.mark.parametrize("path", PATHS)
def test_error_unrelated_to_the_model_propagates(path, error, experiment, test_spans):
    captured = AnthropicRequests(fail_models={REPLACEMENT: error})

    with pytest.raises(Exception):
        run(chat_anthropic(captured), path)

    assert captured.models == [REPLACEMENT]


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"base_url": "https://llm-proxy.example.com/anthropic"}, id="not_anthropic_host"),
        pytest.param({"model_kwargs": {"extra_body": {"model": ORIGINAL}}}, id="model_in_extra_body"),
    ],
)
def test_ineligible_calls_are_not_swapped(kwargs, experiment, test_spans, captured):
    run(chat_anthropic(captured, **kwargs), "invoke")

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(langchain_span(test_spans), {})


def test_no_experiment_records_only_the_base_model(llmobs, test_spans, captured):
    run(chat_anthropic(captured), "invoke")

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(langchain_span(test_spans), {"ab_base_model": ORIGINAL})


def test_model_ab_disabled_leaves_the_call_alone(experiment, test_spans, captured):
    with override_global_config({"_llmobs_model_ab_enabled": False}):
        run(chat_anthropic(captured), "invoke")

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(langchain_span(test_spans), {})


def test_anthropic_span_swaps_once_when_both_are_traced(experiment, test_spans, captured):
    """With the anthropic integration on, its span is the LLM span and swaps; LangChain's span is a workflow."""
    ddtrace.patch(anthropic=True)
    try:
        run(chat_anthropic(captured), "invoke")
    finally:
        unpatch_anthropic()
        _PATCHED_MODULES.discard("anthropic")

    assert captured.models == [REPLACEMENT]
    spans = test_spans.pop()
    [anthropic_span] = [span for span in spans if span.name == "anthropic.request"]
    assert_model_ab_fields(anthropic_span, EXPERIMENT_FIELDS)
    [workflow] = [span for span in spans if span.name == "langchain.request"]
    assert_model_ab_fields(workflow, {})


def _bedrock_converse():
    langchain_aws = pytest.importorskip("langchain_aws")
    return langchain_aws.ChatBedrockConverse(
        model="anthropic.claude-3-haiku-20240307-v1:0",
        region_name="us-east-1",
        aws_access_key_id="<not-a-real-key>",
        aws_secret_access_key="<not-a-real-key>",
    )


def _bedrock():
    langchain_aws = pytest.importorskip("langchain_aws")
    return langchain_aws.ChatBedrock(
        model_id="anthropic.claude-3-haiku-20240307-v1:0",
        region_name="us-east-1",
        aws_access_key_id="<not-a-real-key>",
        aws_secret_access_key="<not-a-real-key>",
    )


def _gemini():
    langchain_google_genai = pytest.importorskip("langchain_google_genai")
    return langchain_google_genai.ChatGoogleGenerativeAI(model="gemini-2.5-flash", google_api_key="<not-a-real-key>")


@pytest.mark.parametrize(
    "make_model,swapped",
    [
        pytest.param(lambda: chat_anthropic(AnthropicRequests()), True, id="chat_anthropic"),
        pytest.param(_bedrock_converse, False, id="bedrock_converse"),
        pytest.param(_bedrock, False, id="bedrock"),
        pytest.param(_gemini, False, id="gemini"),
    ],
)
def test_only_models_taking_a_per_call_model_take_part(make_model, swapped, llmobs, tracer):
    model = make_model()
    with tracer.trace("langchain.request", span_type=SpanTypes.LLM) as span:
        event = LlmRequestSendEvent(
            component="langchain",
            request_kwargs={},
            span=span,
            instance=model,
            operation_id="chat",
            is_async=False,
            stream=False,
        )
        _on_request_send(event)

    assert (event.invoke is not None) is swapped


# ---------------------------------------------------------------------------
# The default setup: the provider's integration is traced too, so its span is the LLM span and swaps
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Provider:
    """One LangChain chat model over one provider SDK, and how to fake that provider's API."""

    id: str
    # The ddtrace integration that traces the provider SDK, and whose span is the LLM span.
    integration: str
    original: str
    replacement: str
    # (fail_models) -> a fake provider that records what was sent.
    fake: Callable[..., Any]
    # (fake, model) -> the LangChain chat model, sending through the fake.
    model: Callable[[Any, str], Any]
    # A model-attributable error for the replacement, and the reason recorded for it.
    not_found: Any
    ab_error: str
    # An error that has nothing to do with the model.
    unrelated: Any
    # (fake) -> the model each request was routed to.
    sent: Callable[[Any], list] = lambda fake: list(fake.models)


def _openai_clients(fake):
    httpx = openai_httpx()
    return dict(
        api_key="<not-a-real-key>",
        max_retries=0,
        http_client=httpx.Client(transport=recording_transport(httpx, fake)),
        http_async_client=httpx.AsyncClient(transport=recording_transport(httpx, fake)),
    )


def _chat_openai(fake, model):
    return pytest.importorskip("langchain_openai").ChatOpenAI(model=model, **_openai_clients(fake))


def _azure_chat_openai(fake, model):
    # No azure_deployment: the body's model names the deployment, and the SDK routes to it.
    return pytest.importorskip("langchain_openai").AzureChatOpenAI(
        azure_endpoint="https://test-resource.openai.azure.com/",
        api_version="2024-10-21",
        model=model,
        **_openai_clients(fake),
    )


BEDROCK_ORIGINAL = "anthropic.claude-3-haiku-20240307-v1:0"
BEDROCK_REPLACEMENT = "us.amazon.nova-lite-v1:0"


# Credentials, so neither boto3 nor langchain_aws looks for them on the network.
_AWS = dict(region_name="us-east-1", aws_access_key_id="<not-a-real-key>", aws_secret_access_key="<not-a-real-key>")


def _bedrock_client(fake):
    # botocore's own retries are off, so the test sees exactly the requests model A/B issues.
    client = boto3.client("bedrock-runtime", config=Config(retries={"max_attempts": 1}), **_AWS)
    client.meta.events.register("before-call.bedrock-runtime", fake)
    return client


def _chat_bedrock_converse(fake, model):
    return pytest.importorskip("langchain_aws").ChatBedrockConverse(model=model, client=_bedrock_client(fake), **_AWS)


def _chat_bedrock(fake, model, **kwargs):
    return pytest.importorskip("langchain_aws").ChatBedrock(
        model_id=model, client=_bedrock_client(fake), **_AWS, **kwargs
    )


def _chat_google_genai(fake, model):
    return pytest.importorskip("langchain_google_genai").ChatGoogleGenerativeAI(
        model=model,
        api_key="<not-a-real-key>",
        # One attempt: the SDK's own retries off.
        max_retries=1,
        client_args={"transport": recording_transport(genai_httpx(), fake)},
    )


PROVIDERS = [
    Provider(
        id="chat_openai",
        integration="openai",
        original="gpt-3.5-turbo",
        replacement="gpt-4o-mini",
        fake=CapturedRequests,
        model=_chat_openai,
        not_found=ProviderError.model_not_found("gpt-4o-mini"),
        ab_error="model_not_found",
        unrelated=ProviderError.invalid_api_key(),
    ),
    Provider(
        id="azure_chat_openai",
        integration="openai",
        original="gpt-35-deployment",
        replacement="gpt-4o-mini-deployment",
        fake=CapturedRequests,
        model=_azure_chat_openai,
        not_found=ProviderError(404, {"error": {"code": "DeploymentNotFound", "message": "no such deployment"}}),
        ab_error="DeploymentNotFound",
        unrelated=ProviderError.invalid_api_key(),
        # Azure routes on the deployment in the URL, which the SDK takes from the body's model.
        sent=lambda fake: [path_model(url, body) for url, body in fake.requests],
    ),
    Provider(
        id="chat_anthropic",
        integration="anthropic",
        original=ORIGINAL,
        replacement=REPLACEMENT,
        fake=AnthropicRequests,
        model=lambda fake, model: chat_anthropic(fake, model=model),
        not_found=anthropic_error(404, "not_found_error"),
        ab_error="not_found_error",
        unrelated=anthropic_error(401, "authentication_error"),
    ),
    Provider(
        id="chat_bedrock_converse",
        integration="botocore",
        original=BEDROCK_ORIGINAL,
        replacement=BEDROCK_REPLACEMENT,
        fake=FakeBedrock,
        model=_chat_bedrock_converse,
        not_found=("ResourceNotFoundException", 404),
        ab_error="ResourceNotFoundException",
        unrelated=("UnrecognizedClientException", 403),
    ),
    Provider(
        id="chat_bedrock_converse_api",
        integration="botocore",
        original=BEDROCK_ORIGINAL,
        replacement=BEDROCK_REPLACEMENT,
        fake=FakeBedrock,
        model=lambda fake, model: _chat_bedrock(fake, model, beta_use_converse_api=True),
        not_found=("ResourceNotFoundException", 404),
        ab_error="ResourceNotFoundException",
        unrelated=("UnrecognizedClientException", 403),
    ),
    Provider(
        id="chat_google_genai",
        integration="google_genai",
        original="gemini-2.0-flash",
        replacement="gemini-2.5-flash",
        fake=GeminiRequests,
        model=_chat_google_genai,
        not_found=gemini_error(404, "NOT_FOUND"),
        ab_error="NOT_FOUND",
        unrelated=gemini_error(401, "UNAUTHENTICATED"),
    ),
]


@pytest.fixture(params=PROVIDERS, ids=lambda provider: provider.id)
def provider(request, llmobs):
    """The default setup: LLMObs on, and both LangChain and the provider's integration traced."""
    spec = request.param
    ddtrace.patch(**{spec.integration: True})
    yield spec
    importlib.import_module("ddtrace.contrib.internal.%s.patch" % spec.integration).unpatch()
    _PATCHED_MODULES.discard(spec.integration)


def _experiment(provider):
    deliver(
        swap_flag(
            original=provider.original,
            replacement=provider.replacement,
            allocation_key="experiment-" + EXPERIMENT_ID,
        )
    )


def _ab_fields(span):
    dd = _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.DD, {})
    return {key: value for key, value in dd.items() if key.startswith("ab_")}


def _model_ab_span(spans):
    """The one span that took part in model A/B, checked to be the provider's, not LangChain's."""
    taking_part = [span for span in spans if _ab_fields(span)]
    assert [span.name for span in taking_part] != ["langchain.request"]
    [span] = taking_part
    return span


def _model_sent(span):
    return _get_llmobs_data_metastruct(span)[LLMOBS_STRUCT.META][LLMOBS_STRUCT.MODEL_NAME]


@pytest.mark.parametrize("path", PATHS)
def test_default_setup_swaps_once_on_the_provider_span(path, provider, test_spans):
    _experiment(provider)
    fake = provider.fake()
    model = provider.model(fake, provider.original)

    run(model, path)

    assert provider.sent(fake) == [provider.replacement]
    span = _model_ab_span(test_spans.pop())
    assert _ab_fields(span) == {"ab_base_model": provider.original, "ab_experiment_id": EXPERIMENT_ID}
    assert _model_sent(span) == provider.replacement


@pytest.mark.parametrize("path", PATHS)
def test_default_setup_falls_back_through_langchain(path, provider, test_spans):
    _experiment(provider)
    fake = provider.fake(fail_models={provider.replacement: provider.not_found})

    run(provider.model(fake, provider.original), path)

    assert provider.sent(fake) == [provider.replacement, provider.original]
    span = _model_ab_span(test_spans.pop())
    assert _ab_fields(span) == {
        "ab_base_model": provider.original,
        "ab_experiment_id": EXPERIMENT_ID,
        "ab_error": provider.ab_error,
    }
    assert _model_sent(span) == provider.original


def test_default_setup_error_unrelated_to_the_model_propagates(provider, test_spans):
    _experiment(provider)
    fake = provider.fake(fail_models={provider.replacement: provider.unrelated})

    with pytest.raises(Exception):
        run(provider.model(fake, provider.original), "invoke")

    assert provider.sent(fake) == [provider.replacement]


def test_default_setup_control_arm_sends_the_original(provider, test_spans):
    deliver(
        create_model_ab_flag(
            FLAG_KEY, provider.original, {"control": None}, allocation_key="experiment-" + EXPERIMENT_ID
        )
    )
    fake = provider.fake()

    run(provider.model(fake, provider.original), "invoke")

    assert provider.sent(fake) == [provider.original]
    span = _model_ab_span(test_spans.pop())
    assert _ab_fields(span) == {"ab_base_model": provider.original, "ab_experiment_id": EXPERIMENT_ID}


def test_default_setup_with_model_ab_disabled_is_untouched(provider, test_spans):
    _experiment(provider)
    fake = provider.fake()

    with override_global_config({"_llmobs_model_ab_enabled": False}):
        run(provider.model(fake, provider.original), "invoke")

    assert provider.sent(fake) == [provider.original]
    assert not any(_ab_fields(span) for span in test_spans.pop())


class FakeBedrockInvokeModel(FakeBedrock):
    """Also answers InvokeModelWithResponseStream, with Anthropic's streaming events in Bedrock's chunk envelope."""

    def _answer(self, operation):
        if operation != "InvokeModelWithResponseStream":
            return super()._answer(operation)
        events = [
            {"type": "message_start", "message": {"role": "assistant", "usage": {"input_tokens": 8}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello!"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop", "amazon-bedrock-invocationMetrics": {"inputTokenCount": 8, "outputTokenCount": 2}},
        ]
        return {
            "body": ({"chunk": {"bytes": json.dumps(event).encode()}} for event in events),
            "contentType": "application/json",
            "ResponseMetadata": {"HTTPStatusCode": 200, "HTTPHeaders": {}},
        }


@pytest.fixture
def botocore_traced(llmobs):
    ddtrace.patch(botocore=True)
    yield
    importlib.import_module("ddtrace.contrib.internal.botocore.patch").unpatch()
    _PATCHED_MODULES.discard("botocore")


@pytest.mark.parametrize("path", PATHS)
def test_chat_bedrock_invoke_model_is_never_swapped(path, botocore_traced, test_spans):
    """ChatBedrock without the Converse API sends InvokeModel, whose request body is the provider's own format."""
    deliver(
        swap_flag(
            original=BEDROCK_ORIGINAL, replacement=BEDROCK_REPLACEMENT, allocation_key="experiment-" + EXPERIMENT_ID
        )
    )
    fake = FakeBedrockInvokeModel()

    run(_chat_bedrock(fake, BEDROCK_ORIGINAL), path)

    assert fake.models == [BEDROCK_ORIGINAL]
    assert not any(_ab_fields(span) for span in test_spans.pop())
