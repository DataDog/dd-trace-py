"""Model A/B on google-genai: the flag swaps the model of a Gemini generate call, on the wire and on the LLM span.

The google-genai SDK puts the model in the URL path (models/<id>:generateContent), so the wire model is read from
there. Requests are answered by a recording transport, so the whole SDK path runs without network.
"""

import asyncio
import json
from typing import Any
from typing import Optional
from unittest import mock
from urllib.parse import urlparse

import pytest

from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._model_ab.providers import google
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from tests.llmobs._model_ab_utils import CONNECTION_FAILED
from tests.llmobs._model_ab_utils import ML_APP
from tests.llmobs._model_ab_utils import CapturedRequests
from tests.llmobs._model_ab_utils import ProviderError
from tests.llmobs._model_ab_utils import assert_model_ab_fields
from tests.llmobs._model_ab_utils import create_model_ab_flag
from tests.llmobs._model_ab_utils import recording_transport
from tests.llmobs.test_model_ab import EXPERIMENT_ID
from tests.llmobs.test_model_ab import FLAG_KEY
from tests.llmobs.test_model_ab import VARIANT
from tests.llmobs.test_model_ab import deliver
from tests.llmobs.test_model_ab import model_ab_enabled  # noqa: F401
from tests.llmobs.test_model_ab import reset_feature_flag_state  # noqa: F401
from tests.utils import override_global_config


pytest.importorskip("openfeature")

ORIGINAL = "gemini-2.0-flash"
REPLACEMENT = "gemini-2.5-flash"
PATHS = ["generate", "agenerate", "stream", "astream"]
BASE_FIELDS = {LLMOBS_STRUCT.AB_BASE_MODEL: ORIGINAL}
EXPERIMENT_FIELDS = {**BASE_FIELDS, LLMOBS_STRUCT.AB_EXPERIMENT_ID: EXPERIMENT_ID}


def gemini_error(code: int, status: str, reason: Optional[str] = None) -> ProviderError:
    error: dict[str, Any] = {"code": code, "message": "rejected", "status": status}
    if reason is not None:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return ProviderError(code, {"error": error})


class GeminiRequests(CapturedRequests):
    """Captures Gemini requests, whose model is the last path segment (models/<id>:generateContent)."""

    @property
    def models(self) -> list[Optional[str]]:
        return [_path_model(url) for url, _ in self.requests]

    def respond(self, httpx_mod, request):
        url, _ = self.requests[-1]
        model = _path_model(url)
        error = self.fail_models.get(model)
        if error is not None:
            if error.status == CONNECTION_FAILED:
                raise httpx_mod.ConnectError("connection refused", request=request)
            return httpx_mod.Response(error.status, json=error.payload, request=request)
        payload = {
            "candidates": [{"content": {"parts": [{"text": "Hello!"}], "role": "model"}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 2, "totalTokenCount": 10},
            "modelVersion": model,
        }
        if ":streamGenerateContent" in url:
            return httpx_mod.Response(200, content=b"data: %s\r\n\r\n" % json.dumps(payload).encode(), request=request)
        return httpx_mod.Response(200, json=payload, request=request)


def genai_httpx():
    """The httpx module the installed google-genai sends through (google-genai>=3 may use the httpx2 fork)."""
    from google.genai import _api_client

    return getattr(_api_client, "httpx", None) or _api_client.httpx2


def _path_model(url: str) -> str:
    return urlparse(url).path.rsplit("/", 1)[-1].split(":", 1)[0]


@pytest.fixture
def genai():
    from ddtrace.contrib.internal.google_genai.patch import patch
    from ddtrace.contrib.internal.google_genai.patch import unpatch

    patch()
    from google import genai

    yield genai
    unpatch()


@pytest.fixture
def llmobs(genai, tracer):
    LLMObs.disable()
    with override_global_config({"_llmobs_ml_app": ML_APP, "env": "staging", "_dd_api_key": "<not-a-real-key>"}):
        LLMObs.enable(_tracer=tracer, integrations_enabled=False, agentless_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        LLMObs._instance._llmobs_span_writer = mock.MagicMock()
        yield LLMObs
    LLMObs.disable()


@pytest.fixture
def captured():
    return GeminiRequests()


@pytest.fixture
def experiment(model_ab_enabled):  # noqa: F811
    deliver(swap_flag(allocation_key="experiment-" + EXPERIMENT_ID))


def swap_flag(original=ORIGINAL, replacement=REPLACEMENT, **kwargs):
    return create_model_ab_flag(FLAG_KEY, original, {VARIANT: replacement}, **kwargs)


def client(genai, captured, vertexai=False, **http_options):
    from google.oauth2.credentials import Credentials

    options = genai.types.HttpOptions(
        client_args={"transport": recording_transport(genai_httpx(), captured)},
        async_client_args={"transport": recording_transport(genai_httpx(), captured)},
        # The SDK's own retries off, so the test sees exactly the requests our layer issues.
        retry_options=genai.types.HttpRetryOptions(attempts=1),
        **http_options,
    )
    if vertexai:
        return genai.Client(
            vertexai=True,
            project="p",
            location="us-central1",
            credentials=Credentials(token="<not-a-real-token>"),
            http_options=options,
        )
    return genai.Client(api_key="<not-a-real-key>", http_options=options)


def run(genai_client, path, model=ORIGINAL, **kwargs):
    models = genai_client.models
    if path == "generate":
        return models.generate_content(model=model, contents="Hello", **kwargs)
    if path == "stream":
        return list(models.generate_content_stream(model=model, contents="Hello", **kwargs))
    if path == "agenerate":
        return asyncio.run(genai_client.aio.models.generate_content(model=model, contents="Hello", **kwargs))

    async def _astream():
        stream = await genai_client.aio.models.generate_content_stream(model=model, contents="Hello", **kwargs)
        return [chunk async for chunk in stream]

    return asyncio.run(_astream())


def one_llm_span(test_spans):
    [span] = [span for trace in test_spans.pop_traces() for span in trace if span.name == "google_genai.request"]
    return span


def assert_model_sent(span, model):
    """The APM tag and the LLM span both name the model the last request asked for."""
    assert span.get_tag("google_genai.request.model") == model
    assert _get_llmobs_data_metastruct(span)[LLMOBS_STRUCT.META][LLMOBS_STRUCT.MODEL_NAME] == model


@pytest.mark.parametrize("vertexai", [False, True], ids=["gemini_api", "vertex_ai"])
@pytest.mark.parametrize("path", PATHS)
def test_swaps_the_model(path, vertexai, genai, experiment, llmobs, test_spans, captured):
    run(client(genai, captured, vertexai=vertexai), path)

    assert captured.models == [REPLACEMENT]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    assert_model_sent(span, REPLACEMENT)


@pytest.mark.parametrize("path", PATHS)
def test_control_arm_sends_the_original(path, genai, model_ab_enabled, llmobs, test_spans, captured):  # noqa: F811
    deliver(swap_flag(replacement=None, allocation_key="experiment-" + EXPERIMENT_ID))

    run(client(genai, captured), path)

    assert captured.models == [ORIGINAL]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)
    assert_model_sent(span, ORIGINAL)


def test_flag_is_keyed_on_the_model_string_verbatim(genai, model_ab_enabled, llmobs, test_spans, captured):  # noqa: F811
    # LangChain's GoogleGenerativeAI passes models/<id>; the flag targets exactly what the application passes.
    deliver(swap_flag(original="models/" + ORIGINAL, allocation_key="experiment-" + EXPERIMENT_ID))

    run(client(genai, captured), "generate", model="models/" + ORIGINAL)

    assert captured.models == [REPLACEMENT]
    assert_model_ab_fields(
        one_llm_span(test_spans),
        {LLMOBS_STRUCT.AB_BASE_MODEL: "models/" + ORIGINAL, LLMOBS_STRUCT.AB_EXPERIMENT_ID: EXPERIMENT_ID},
    )


@pytest.mark.parametrize("path", PATHS)
def test_falls_back_to_the_original_model(path, genai, experiment, llmobs, test_spans):
    captured = GeminiRequests(fail_models={REPLACEMENT: gemini_error(404, "NOT_FOUND")})

    run(client(genai, captured), path)

    assert captured.models == [REPLACEMENT, ORIGINAL]
    span = one_llm_span(test_spans)
    assert_model_ab_fields(span, {**EXPERIMENT_FIELDS, LLMOBS_STRUCT.AB_ERROR: "NOT_FOUND"})
    assert_model_sent(span, ORIGINAL)


@pytest.mark.parametrize(
    "error",
    [
        gemini_error(400, "INVALID_ARGUMENT"),
        gemini_error(403, "PERMISSION_DENIED"),
        gemini_error(429, "RESOURCE_EXHAUSTED"),
        gemini_error(500, "INTERNAL"),
        gemini_error(503, "UNAVAILABLE"),
    ],
    ids=lambda error: str(error.status),
)
def test_model_attributable_errors_fall_back(error, genai, experiment, llmobs, test_spans):
    captured = GeminiRequests(fail_models={REPLACEMENT: error})

    run(client(genai, captured), "generate")

    assert captured.models == [REPLACEMENT, ORIGINAL]
    assert_model_ab_fields(
        one_llm_span(test_spans), {**EXPERIMENT_FIELDS, LLMOBS_STRUCT.AB_ERROR: error.payload["error"]["status"]}
    )


@pytest.mark.parametrize(
    "error",
    [
        gemini_error(401, "UNAUTHENTICATED"),
        gemini_error(400, "FAILED_PRECONDITION"),
        gemini_error(400, "INVALID_ARGUMENT", reason="API_KEY_INVALID"),
        ProviderError(CONNECTION_FAILED, {}),
    ],
    ids=["unauthenticated", "failed_precondition", "api_key_invalid", "connection_failed"],
)
@pytest.mark.parametrize("path", ["generate", "astream"])
def test_errors_not_caused_by_the_model_propagate(path, error, genai, experiment, llmobs, test_spans):
    captured = GeminiRequests(fail_models={REPLACEMENT: error})

    with pytest.raises(Exception):
        run(client(genai, captured), path)

    assert captured.models == [REPLACEMENT]
    assert_model_ab_fields(one_llm_span(test_spans), EXPERIMENT_FIELDS)


def test_error_from_the_original_model_after_fallback_propagates(genai, experiment, llmobs, test_spans):
    captured = GeminiRequests(
        fail_models={REPLACEMENT: gemini_error(404, "NOT_FOUND"), ORIGINAL: gemini_error(503, "UNAVAILABLE")}
    )

    with pytest.raises(genai.errors.ServerError):
        run(client(genai, captured), "generate")

    assert captured.models == [REPLACEMENT, ORIGINAL]


def _get_weather(city: str) -> str:
    """A Python tool: the SDK calls it itself between requests (automatic function calling)."""
    return "sunny"


class _McpSession:
    """Stands in for an mcp ClientSession, whose tools the async SDK calls itself: not callable, not a declaration."""


@pytest.mark.parametrize(
    "client_options,request_config",
    [
        ({"base_url": "https://proxy.example.com/"}, None),
        ({}, {"http_options": {"base_url": "https://proxy.example.com/"}}),
        ({}, {"cached_content": "cachedContents/abc"}),
        ({}, {"tools": [_get_weather]}),
        ({}, {"tools": [_McpSession()]}),
    ],
    ids=["proxy_client", "proxy_per_request", "cached_content", "automatic_function_calling", "mcp_session"],
)
@pytest.mark.parametrize("path", ["generate", "astream"])
def test_ineligible_calls_never_swap(path, client_options, request_config, genai, experiment, llmobs, test_spans):
    captured = GeminiRequests()
    kwargs = {"config": request_config} if request_config else {}

    run(client(genai, captured, **client_options), path, **kwargs)

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_declared_tools_still_swap(genai, experiment, llmobs, test_spans, captured):
    config = {"tools": [{"function_declarations": [{"name": "get_weather", "description": "The weather in a city"}]}]}

    run(client(genai, captured), "generate", config=config)

    assert captured.models == [REPLACEMENT]


def test_tools_with_automatic_function_calling_disabled_still_swap(genai, experiment, llmobs, test_spans, captured):
    config = {"tools": [_get_weather], "automatic_function_calling": {"disable": True}}

    run(client(genai, captured), "generate", config=config)

    assert captured.models == [REPLACEMENT]


def test_per_request_official_host_overrides_a_proxy_client(genai, experiment, llmobs, test_spans, captured):
    genai_client = client(genai, captured, base_url="https://proxy.example.com/")

    run(genai_client, "generate", config={"http_options": {"base_url": "https://generativelanguage.googleapis.com/"}})

    assert captured.models == [REPLACEMENT]


def test_tuned_model_never_swaps(genai, model_ab_enabled, llmobs, test_spans, captured):  # noqa: F811
    deliver(swap_flag(original="tunedModels/123"))

    run(client(genai, captured), "generate", model="tunedModels/123")

    assert captured.models == ["123"]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_embeddings_are_never_swapped(genai, experiment, llmobs, test_spans, captured):
    # Hold the client: google-genai 1.x closes its HTTP client when the Client object is collected.
    genai_client = client(genai, captured)
    try:
        genai_client.models.embed_content(model=ORIGINAL, contents="Hello")
    except Exception:
        pass  # the canned answer is not an embedding response; only the request matters here

    assert captured.models == [ORIGINAL]


def test_no_experiment_sends_the_original(genai, model_ab_enabled, llmobs, test_spans, captured):  # noqa: F811
    run(client(genai, captured), "generate")

    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), BASE_FIELDS)


@pytest.mark.parametrize("path", PATHS)
def test_disabled_feature_does_nothing(path, genai, llmobs, test_spans, captured):
    deliver(swap_flag())
    with override_global_config({"_llmobs_model_ab_enabled": False}):
        with mock.patch("ddtrace.llmobs._model_ab.resolve.resolve_assignment") as resolve:
            run(client(genai, captured), path)

    resolve.assert_not_called()
    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


@pytest.mark.parametrize(
    "base_url,official",
    [
        ("https://generativelanguage.googleapis.com/", True),
        ("https://aiplatform.googleapis.com/", True),
        ("https://us-central1-aiplatform.googleapis.com/", True),
        ("https://aiplatform.eu.rep.googleapis.com/", True),
        ("https://proxy.example.com/", False),
        ("https://generativelanguage.googleapis.com.example.com/", False),
        ("https://aiplatform.googleapis.com.evil/", False),
        ("http://127.0.0.1:9126/vcr/genai", False),
    ],
)
def test_official_hosts(base_url, official):
    assert google.is_official_base_url(base_url) is official
