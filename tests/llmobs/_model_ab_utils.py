"""Shared harness for the model A/B tests.

Three pieces, matching the three things a model A/B test needs to say:

- a flag configuration, delivered through the real Feature Flags ingestion path;
- a piece of instrumented code making an LLM call, through a real provider SDK;
- the request that SDK really put on the wire, plus the tags left on the span.

Each adapter takes its httpx module from the SDK it drives. openai>=3.0 vendors httpx as httpx2 and
both can be installed side by side, so picking one by import order hands the client a transport the
SDK rejects outright.

The outbound request is captured with a recording httpx transport rather than a cassette. Nothing
inside ``ddtrace`` is replaced, so the whole SDK path still runs - validation, serialization,
headers, the retry wrapper and stream parsing - and ``request.content`` is the bytes that would have
gone to the provider. Cassettes cannot serve this: the in-process VCR fixtures match on path only,
so an overridden model silently replays the original model's recording, and the recorded response
would still name the original model.
"""

from dataclasses import dataclass
import json
from typing import Any
from typing import Callable
from typing import Optional
from urllib.parse import urlparse

import pytest

from ddtrace.llmobs._model_ab import MODEL_AB_TAGS
from ddtrace.llmobs._utils import get_llmobs_tags


ML_APP = "test-model-ab-app"
ORIGINAL = "gpt-3.5-turbo"
REPLACEMENT = "gpt-4o-mini"


# ---------------------------------------------------------------------------
# Capturing what the SDK really sent
# ---------------------------------------------------------------------------


def body_model(url: str, body: dict[str, Any]) -> Optional[str]:
    """Read the model from the request body (OpenAI, Anthropic, OpenAI-compatible endpoints)."""
    return body.get("model")


def path_model(url: str, body: dict[str, Any]) -> Optional[str]:
    """Read the model from the request path (Azure deployments, Bedrock model ids).

    Azure is the reason this exists: the same SDK puts the deployment name in the URL instead of the
    body, and the deployment name is not necessarily the model name.
    """
    parts = [p for p in urlparse(url).path.split("/") if p]
    for marker in ("deployments", "model"):
        if marker in parts:
            index = parts.index(marker) + 1
            return parts[index] if index < len(parts) else None
    return None


class CapturedRequests:
    """Records outbound provider requests and answers them with a canned response."""

    def __init__(self, fail_models: Optional[dict[str, "ProviderError"]] = None) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        # Models the fake provider rejects, so retry behaviour can be exercised.
        self.fail_models = fail_models or {}

    @property
    def models(self) -> list[Optional[str]]:
        """The model each request asked for, in order, read from wherever that provider puts it."""
        return [body_model(url, body) or path_model(url, body) for url, body in self.requests]

    def record(self, request) -> None:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((str(request.url), body))

    def respond(self, httpx_mod, request):
        url, body = self.requests[-1]
        model = body_model(url, body) or path_model(url, body)
        error = self.fail_models.get(model)
        if error is not None:
            if error.status == CONNECTION_FAILED:
                raise httpx_mod.ConnectError("connection refused", request=request)
            return httpx_mod.Response(error.status, json=error.payload, request=request)
        return _canned_response(httpx_mod, request, url, body, model)


# ProviderError.status meaning the request gets no response at all.
CONNECTION_FAILED = 0


@dataclass(frozen=True)
class ProviderError:
    """A failure the fake provider returns for a given model."""

    status: int
    payload: dict[str, Any]

    @staticmethod
    def model_not_found(model: str) -> "ProviderError":
        return ProviderError(
            404,
            {"error": {"message": "The model `%s` does not exist" % model, "code": "model_not_found"}},
        )

    @staticmethod
    def no_access(model: str) -> "ProviderError":
        return ProviderError(
            403,
            {"error": {"message": "You do not have access to model `%s`" % model, "code": "access_denied"}},
        )

    @staticmethod
    def unsupported_parameter(parameter: str) -> "ProviderError":
        return ProviderError(
            400,
            {
                "error": {
                    "message": "Unsupported value: '%s' is not supported with this model" % parameter,
                    "code": "unsupported_value",
                    "param": parameter,
                }
            },
        )

    @staticmethod
    def rate_limited() -> "ProviderError":
        return ProviderError(429, {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}})

    @staticmethod
    def server_error() -> "ProviderError":
        return ProviderError(500, {"error": {"message": "The server had an error", "code": "server_error"}})

    @staticmethod
    def overloaded() -> "ProviderError":
        return ProviderError(
            503,
            {"error": {"message": "Model temporarily overloaded", "code": "server_is_overloaded"}},
        )

    @staticmethod
    def unknown_rejection() -> "ProviderError":
        """A code OpenAI could add tomorrow, which the fallback cannot know about."""
        return ProviderError(400, {"error": {"message": "This model is deprecated", "code": "deprecated_model"}})

    @staticmethod
    def invalid_api_key() -> "ProviderError":
        return ProviderError(401, {"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}})

    @staticmethod
    def account_limit(code: Optional[str], error_type: str = "requests") -> "ProviderError":
        return ProviderError(429, {"error": {"message": "Account limit reached", "type": error_type, "code": code}})

    @staticmethod
    def connection_failed() -> "ProviderError":
        return ProviderError(CONNECTION_FAILED, {})


def _canned_response(httpx_mod, request, url: str, body: dict[str, Any], model: Optional[str]):
    """Answer a provider request, echoing back the model that was asked for.

    Echoing matters: the integrations read ``model_name`` off the response, so a response naming a
    different model would make the span disagree with the request for reasons unrelated to A/B.
    """
    path = httpx_mod.URL(url).path
    if body.get("stream"):
        return httpx_mod.Response(200, content=_sse(path, model), request=request)
    if "/responses" in path:
        payload = {
            "id": "resp-test",
            "object": "response",
            "created_at": 0,
            "model": model,
            "status": "completed",
            "output": [
                {
                    "id": "msg-test",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "Hello!", "annotations": []}],
                }
            ],
            "usage": {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10},
        }
    elif "/chat/completions" in path:
        payload = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Hello!"}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        }
    else:
        payload = {
            "id": "cmpl-test",
            "object": "text_completion",
            "created": 0,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop", "text": "Hello!"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        }
    return httpx_mod.Response(200, json=payload, request=request)


def _sse(path: str, model: Optional[str]) -> bytes:
    if "/chat/completions" in path:
        chunks: list[dict[str, Any]] = [
            {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello!"}, "finish_reason": None}],
            },
            {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
    else:
        chunks = [
            {
                "id": "cmpl-test",
                "object": "text_completion",
                "created": 0,
                "model": model,
                "choices": [{"index": 0, "text": "Hello!", "finish_reason": "stop"}],
            }
        ]
    lines = ["data: %s\n\n" % json.dumps(chunk) for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def openai_httpx():
    """The httpx module the installed openai validates ``http_client`` against."""
    from openai import _base_client

    return _base_client.httpx


def recording_transport(httpx_mod, captured: "CapturedRequests"):
    """A transport, built against ``httpx_mod``, that records requests and answers them."""

    class _RecordingTransport(httpx_mod.BaseTransport, httpx_mod.AsyncBaseTransport):
        def handle_request(self, request):
            request.read()
            captured.record(request)
            return captured.respond(httpx_mod, request)

        async def handle_async_request(self, request):
            await request.aread()
            captured.record(request)
            return captured.respond(httpx_mod, request)

    return _RecordingTransport()


# ---------------------------------------------------------------------------
# Per-provider adapters
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Integration:
    """How to drive one provider SDK, and where that provider puts the model on the wire.

    Adding a provider is one entry here. Note this does not multiply by framework: LangChain and the
    other orchestration libraries issue no HTTP of their own, they delegate to a provider SDK, so a
    LangChain call over OpenAI is an OpenAI wire request already covered by this entry.
    """

    name: str
    original: str
    replacement: str
    extract_model: Callable[[str, dict[str, Any]], Optional[str]]
    call: Callable[..., Any]
    acall: Optional[Callable[..., Any]] = None


# The SDK's own retries are off by default, so a test sees exactly the requests our layer issues.
# Tests about how the two retry layers compose pass the SDK's default (2) explicitly.
def _openai_client(captured: CapturedRequests, max_retries: int = 0, **kwargs):
    import openai

    httpx_mod = openai_httpx()
    return openai.OpenAI(
        api_key="<not-a-real-key>",
        http_client=httpx_mod.Client(transport=recording_transport(httpx_mod, captured)),
        max_retries=max_retries,
        **kwargs,
    )


def _openai_async_client(captured: CapturedRequests, max_retries: int = 0, **kwargs):
    import openai

    httpx_mod = openai_httpx()
    return openai.AsyncOpenAI(
        api_key="<not-a-real-key>",
        http_client=httpx_mod.AsyncClient(transport=recording_transport(httpx_mod, captured)),
        max_retries=max_retries,
        **kwargs,
    )


def openai_chat(captured, model, max_retries=0, **kwargs):
    client = _openai_client(captured, max_retries=max_retries)
    return client.chat.completions.create(model=model, messages=[{"role": "user", "content": "Hello"}], **kwargs)


async def openai_chat_async(captured, model, max_retries=0, **kwargs):
    client = _openai_async_client(captured, max_retries=max_retries)
    return await client.chat.completions.create(model=model, messages=[{"role": "user", "content": "Hello"}], **kwargs)


def openai_raw_response_stream(captured, model, **kwargs):
    """The raw-response streaming shape, which takes a shortcut around the tracing path."""
    client = _openai_client(captured)
    return client.chat.completions.with_raw_response.create(
        model=model, messages=[{"role": "user", "content": "Hello"}], stream=True, **kwargs
    )


OPENAI = Integration(
    name="openai",
    original=ORIGINAL,
    replacement=REPLACEMENT,
    extract_model=body_model,
    call=openai_chat,
    acall=openai_chat_async,
)

INTEGRATIONS = [OPENAI]


# ---------------------------------------------------------------------------
# Assertions
# ---------------------------------------------------------------------------


def assert_model_ab_tags(span, expected: dict[str, Any]) -> None:
    """Assert exactly which model A/B tags are on ``span``.

    ``expected={}`` asserts that none are present. Every ``_dd.ab_`` tag counts, not only the ones the
    product module declares, so a tag that was dropped from the contract cannot quietly come back.
    """
    unknown = set(expected) - set(MODEL_AB_TAGS)
    assert not unknown, "not model A/B tags: %s" % sorted(unknown)
    tags = get_llmobs_tags(span) or {}
    actual = {key: value for key, value in tags.items() if key.startswith("_dd.ab_")}
    assert actual == expected


def assert_wire_and_tags(captured: CapturedRequests, span, case: "ModelABCase") -> None:
    """Assert the models sent and that the span records only the model the application asked for.

    Which arm a call ran in is not tagged, so the wire is the only proof an assignment was applied.
    """
    from ddtrace.llmobs._model_ab.apply import TAG_BASE_MODEL

    assert tuple(captured.models) == tuple(case.expect_models_sent)
    assert_model_ab_tags(span, {TAG_BASE_MODEL: case.requested_model})


# ---------------------------------------------------------------------------
# The case table
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelABCase:
    """One model A/B scenario: a flag setup, a call, and what should reach the provider."""

    id: str
    flag: Optional[dict[str, Any]] = None
    # A condition the real evaluator cannot produce, injected instead:
    # "no-allocation" | "raises" | "provider-not-ready"
    flag_error: Optional[str] = None
    requested_model: str = ORIGINAL
    expect_models_sent: tuple[Optional[str], ...] = (ORIGINAL,)
    expect_eval_calls: Optional[int] = None

    def __post_init__(self) -> None:
        if self.flag is not None and self.flag_error is not None:
            raise ValueError("case %r sets both flag and flag_error" % self.id)


def parametrize_cases(cases: list[ModelABCase]):
    return pytest.mark.parametrize("case", cases, ids=lambda case: case.id)


def create_model_ab_flag(
    flag_key,
    original_model,
    variants,
    *,
    weights=None,
    enabled=True,
    allocation_key="allocation-model-ab",
    salt="model-ab-salt",
    total_shards=10000,
    subject_type="@trace_id",
):
    """Create a model A/B flag: one allocation targeting a single original model.

    This is the shape the one-click model change feature reads. Pass the flag key through the
    product's own ``flag_key_for_ml_app`` rather than building it here, so tests exercise the real
    sanitisation instead of a copy of it.

    Args:
        flag_key: the flag key, e.g. ``__llmobs__.model.my-app``.
        original_model: the model the allocation targets, matched exactly.
        variants: ``{variation_key: replacement_model}``; a value of ``None`` is the control
            variant, which keeps the original model.
        weights: optional ``{variation_key: percentage}`` summing to 100. Without it the first
            variant takes 100% of the allocation and assignment is deterministic.
        enabled: whether the flag itself is enabled.
        subject_type: the Subject Type the companion subject flag names for this experiment, which
            picks the targeting key; ``None`` delivers no subject flag.

    Returns:
        The model flag and, unless ``subject_type`` is None, its subject flag: pass them to
        ``create_config(*flags)``.
    """
    if weights is not None:
        if set(weights) != set(variants):
            raise ValueError("weights must cover exactly the given variants")
        if sum(weights.values()) != 100:
            raise ValueError("weights must sum to 100")

    variations = {
        key: {"key": key, "value": {} if model is None else {"model": model}} for key, model in variants.items()
    }

    # ONE_OF is exact string equality, which is the semantic the feature needs: a pinned snapshot
    # like gpt-4o-2024-08-06 is a different model to the user than gpt-4o. A regex operator would
    # work too, but only as long as every caller remembered to anchor and escape it.
    conditions = [{"attribute": "model", "operator": "ONE_OF", "value": [original_model]}]

    splits = []
    start = 0
    for key in variants:
        if weights is None:
            shards = []
        else:
            end = start + weights[key] * total_shards // 100
            shards = [{"salt": salt, "totalShards": total_shards, "ranges": [{"start": start, "end": end}]}]
            start = end
        splits.append({"variationKey": key, "shards": shards})

    model_flag = {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "JSON",
        "variations": variations,
        "allocations": [
            {
                "key": allocation_key,
                "rules": [{"conditions": conditions}],
                "splits": splits,
                "doLog": True,
            }
        ],
    }
    if subject_type is None:
        return [model_flag]
    return [model_flag, create_subject_flag(flag_key, original_model, subject_type)]


def create_subject_flag(model_flag_key, original_model, subject_type, variation_type="STRING"):
    """The companion flag naming an experiment's subject type: unsharded, targeted at the same model, no exposure."""
    return {
        "key": model_flag_key.replace("__llmobs__.model.", "__llmobs__.subject.", 1),
        "enabled": True,
        "variationType": variation_type,
        "variations": {"subject": {"key": "subject", "value": subject_type}},
        "allocations": [
            {
                "key": "allocation-subject",
                "rules": [{"conditions": [{"attribute": "model", "operator": "ONE_OF", "value": [original_model]}]}],
                "splits": [{"variationKey": "subject", "shards": []}],
                "doLog": False,
            }
        ],
    }
