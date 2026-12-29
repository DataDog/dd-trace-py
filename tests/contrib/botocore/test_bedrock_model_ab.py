"""Model A/B on Amazon Bedrock: the flag swaps the modelId of a bedrock-runtime Converse or ConverseStream call.

A real boto3 client sends each request. A before-call handler records the request botocore built for the wire
(the modelId is in its URL path) and answers it, so the ddtrace patch, botocore's serialization and its error
parsing all run, and nothing reaches the network.
"""

import io
import json
from unittest import mock
from urllib.parse import unquote

from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.exceptions import EndpointConnectionError
from botocore.exceptions import EventStreamError
from botocore.response import StreamingBody
import pytest

from ddtrace.contrib.internal.botocore.services._bedrock_models import parse_model_id
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._model_ab.providers import bedrock as bedrock_rules
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from tests.llmobs._model_ab_utils import ML_APP
from tests.llmobs._model_ab_utils import assert_model_ab_fields
from tests.llmobs._model_ab_utils import create_model_ab_flag
from tests.llmobs._processors import install_mock_llmobs_writer
from tests.llmobs.test_model_ab import EXPERIMENT_ID
from tests.llmobs.test_model_ab import FLAG_KEY
from tests.llmobs.test_model_ab import deliver
from tests.llmobs.test_model_ab import model_ab_enabled  # noqa: F401
from tests.llmobs.test_model_ab import reset_feature_flag_state  # noqa: F401
from tests.llmobs.test_model_ab import swap_flag
from tests.utils import override_global_config


# Model A/B evaluates flags through openfeature-sdk; without it nothing is ever swapped.
pytest.importorskip("openfeature")


ORIGINAL = "anthropic.claude-3-haiku-20240307-v1:0"
REPLACEMENT = "us.amazon.nova-lite-v1:0"
OPERATIONS = ["converse", "converse_stream"]
MESSAGES = [{"role": "user", "content": [{"text": "Hello"}]}]
_METADATA = {"HTTPStatusCode": 200, "HTTPHeaders": {}}


class FakeBedrock:
    """A before-call handler: records the modelId botocore put on the wire and answers for that model."""

    def __init__(self, fail_models=None, fail_mid_stream=False):
        self.models = []
        # {model_id: (error code, HTTP status) or an exception to raise instead of answering}
        self.fail_models = fail_models or {}
        self.fail_mid_stream = fail_mid_stream

    def __call__(self, model, params, **kwargs):
        # The request path is /model/<url-encoded modelId>/<operation>.
        model_id = unquote(params["url_path"].split("/")[2])
        self.models.append(model_id)
        error = self.fail_models.get(model_id)
        if isinstance(error, Exception):
            raise error
        if error is not None:
            code, status = error
            parsed = {
                "Error": {"Code": code, "Message": "rejected"},
                "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": {}},
            }
            return AWSResponse(params["url"], status, {}, None), parsed
        return AWSResponse(params["url"], 200, {}, None), self._answer(model.name)

    def _answer(self, operation):
        if operation == "Converse":
            return {
                "output": {"message": {"role": "assistant", "content": [{"text": "Hello!"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 8, "outputTokens": 2, "totalTokens": 10},
                "metrics": {"latencyMs": 1},
                "ResponseMetadata": _METADATA,
            }
        if operation == "ConverseStream":
            return {"stream": self._stream(), "ResponseMetadata": _METADATA}
        body = json.dumps({"content": [{"type": "text", "text": "Hello!"}], "stop_reason": "end_turn"}).encode()
        return {
            "body": StreamingBody(io.BytesIO(body), len(body)),
            "contentType": "application/json",
            "ResponseMetadata": _METADATA,
        }

    def _stream(self):
        yield {"messageStart": {"role": "assistant"}}
        if self.fail_mid_stream:
            raise EventStreamError({"Error": {"Code": "modelStreamErrorException", "Message": "x"}}, "ConverseStream")
        yield {"contentBlockDelta": {"delta": {"text": "Hello!"}, "contentBlockIndex": 0}}
        yield {"contentBlockStop": {"contentBlockIndex": 0}}
        yield {"messageStop": {"stopReason": "end_turn"}}
        yield {"metadata": {"usage": {"inputTokens": 8, "outputTokens": 2, "totalTokens": 10}, "metrics": {}}}


@pytest.fixture
def llmobs_on(tracer, model_ab_enabled):  # noqa: F811
    LLMObs.disable()
    # Feature Flags are scoped by environment: without DD_ENV no call is eligible.
    with override_global_config({"_llmobs_ml_app": ML_APP, "env": "staging", "_dd_api_key": "<not-a-real-key>"}):
        LLMObs.enable(_tracer=tracer, integrations_enabled=False, agentless_enabled=False)
        install_mock_llmobs_writer(tracer)
        yield
    LLMObs.disable()


@pytest.fixture
def fake():
    return FakeBedrock()


@pytest.fixture
def make_client(boto3, llmobs_on, fake):
    def make(fake_bedrock=fake, **kwargs):
        # The SDK's own retries are off, so a test sees exactly the requests our layer issues.
        client = boto3.client(
            "bedrock-runtime", region_name="us-east-1", config=Config(retries={"max_attempts": 1}), **kwargs
        )
        client.meta.events.register("before-call.bedrock-runtime", fake_bedrock)
        return client

    return make


@pytest.fixture
def experiment(model_ab_enabled):  # noqa: F811
    deliver(swap_flag(ORIGINAL, REPLACEMENT, allocation_key="experiment-" + EXPERIMENT_ID))


def call(client, operation, model=ORIGINAL):
    response = getattr(client, operation)(modelId=model, messages=MESSAGES)
    if operation == "converse_stream":
        return list(response["stream"])
    return response


def one_llm_span(test_spans):
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len(spans) == 1, [span.name for span in spans]
    return spans[0]


def assert_span_model(span, model):
    """The span records the model that was sent, in both the APM tags and the LLMObs span."""
    provider, name = parse_model_id(model)
    assert span.get_tag("bedrock.request.model") == name
    assert span.get_tag("bedrock.request.model_provider") == provider
    assert _get_llmobs_data_metastruct(span)["meta"]["model_name"] == model


EXPERIMENT_FIELDS = {LLMOBS_STRUCT.AB_BASE_MODEL: ORIGINAL, LLMOBS_STRUCT.AB_EXPERIMENT_ID: EXPERIMENT_ID}


@pytest.mark.parametrize("operation", OPERATIONS)
def test_treatment_sends_the_variant(operation, experiment, make_client, fake, test_spans):
    call(make_client(), operation)

    assert fake.models == [REPLACEMENT]
    span = one_llm_span(test_spans)
    assert_span_model(span, REPLACEMENT)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_control_sends_the_original(operation, model_ab_enabled, make_client, fake, test_spans):  # noqa: F811
    deliver(create_model_ab_flag(FLAG_KEY, ORIGINAL, {"control": None}, allocation_key="experiment-" + EXPERIMENT_ID))

    call(make_client(), operation)

    assert fake.models == [ORIGINAL]
    span = one_llm_span(test_spans)
    assert_span_model(span, ORIGINAL)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "code,status",
    [
        ("ValidationException", 400),
        ("ResourceNotFoundException", 404),
        ("AccessDeniedException", 403),
        ("ThrottlingException", 429),
        ("ServiceQuotaExceededException", 400),
        ("ModelNotReadyException", 429),
        ("InternalServerException", 500),
        ("ServiceUnavailableException", 503),
    ],
)
def test_model_attributable_error_falls_back_once(operation, code, status, experiment, make_client, test_spans):
    fake = FakeBedrock(fail_models={REPLACEMENT: (code, status)})

    call(make_client(fake), operation)

    assert fake.models == [REPLACEMENT, ORIGINAL]
    span = one_llm_span(test_spans)
    assert_span_model(span, ORIGINAL)
    assert_model_ab_fields(span, {**EXPERIMENT_FIELDS, LLMOBS_STRUCT.AB_ERROR: code})


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "code",
    [
        "UnrecognizedClientException",
        "InvalidSignatureException",
        "ExpiredTokenException",
        "IncompleteSignature",
        "MissingAuthenticationTokenException",
        "InvalidClientTokenId",
    ],
)
def test_auth_error_does_not_fall_back(operation, code, experiment, make_client, test_spans):
    fake = FakeBedrock(fail_models={REPLACEMENT: (code, 403)})

    with pytest.raises(ClientError) as raised:
        call(make_client(fake), operation)

    assert raised.value.response["Error"]["Code"] == code
    assert fake.models == [REPLACEMENT]
    span = one_llm_span(test_spans)
    assert_span_model(span, REPLACEMENT)
    assert_model_ab_fields(span, EXPERIMENT_FIELDS)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_connection_error_does_not_fall_back(operation, experiment, make_client):
    fake = FakeBedrock(fail_models={REPLACEMENT: EndpointConnectionError(endpoint_url="https://bedrock")})

    with pytest.raises(EndpointConnectionError):
        call(make_client(fake), operation)

    assert fake.models == [REPLACEMENT]


def test_original_failing_too_propagates_its_error(experiment, make_client):
    fake = FakeBedrock(
        fail_models={REPLACEMENT: ("ValidationException", 400), ORIGINAL: ("ResourceNotFoundException", 404)}
    )

    with pytest.raises(ClientError) as raised:
        call(make_client(fake), "converse")

    assert raised.value.response["Error"]["Code"] == "ResourceNotFoundException"
    assert fake.models == [REPLACEMENT, ORIGINAL]


def test_error_inside_the_stream_is_not_retried(experiment, make_client):
    fake = FakeBedrock(fail_mid_stream=True)

    with pytest.raises(EventStreamError):
        call(make_client(fake), "converse_stream")

    assert fake.models == [REPLACEMENT]


@pytest.mark.parametrize(
    "endpoint_url",
    [
        "http://localhost:4000",
        "https://vpce-0123-abcd.bedrock-runtime.us-east-1.vpce.amazonaws.com",
        "https://bedrock-gateway.example.com",
    ],
)
@pytest.mark.parametrize("operation", OPERATIONS)
def test_custom_endpoint_never_swaps(operation, endpoint_url, experiment, make_client, fake, test_spans):
    call(make_client(endpoint_url=endpoint_url), operation)

    assert fake.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_invoke_model_never_swaps(experiment, make_client, fake, test_spans):
    body = json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 10, "messages": MESSAGES})
    # The span finishes once the response body is read.
    make_client().invoke_model(modelId=ORIGINAL, body=body)["body"].read()

    assert fake.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


@pytest.mark.parametrize("operation", OPERATIONS)
def test_no_experiment_leaves_the_request_alone(operation, make_client, fake, test_spans):
    call(make_client(), operation)

    assert fake.models == [ORIGINAL]
    span = one_llm_span(test_spans)
    assert_span_model(span, ORIGINAL)
    # The call is eligible, so its base model is still recorded.
    assert_model_ab_fields(span, {LLMOBS_STRUCT.AB_BASE_MODEL: ORIGINAL})


@pytest.mark.parametrize("operation", OPERATIONS)
def test_disabled_feature_does_not_evaluate_flags(operation, experiment, make_client, fake, test_spans):
    with override_global_config({"_llmobs_model_ab_enabled": False}):
        with mock.patch("ddtrace.llmobs._model_ab.resolve.resolve_assignment") as resolve:
            call(make_client(), operation)

    resolve.assert_not_called()
    assert fake.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


@pytest.mark.parametrize(
    "base_url,official",
    [
        ("https://bedrock-runtime.us-east-1.amazonaws.com", True),
        ("https://bedrock-runtime-fips.us-gov-west-1.amazonaws.com", True),
        ("https://bedrock-runtime.cn-north-1.amazonaws.com.cn", True),
        ("bedrock-runtime.eu-west-3.amazonaws.com", True),
        ("https://bedrock.us-east-1.amazonaws.com", False),
        ("https://vpce-1.bedrock-runtime.us-east-1.vpce.amazonaws.com", False),
        ("https://bedrock-runtime.us-east-1.amazonaws.com.evil.com", False),
        ("http://localhost:4000", False),
    ],
)
def test_official_endpoint(base_url, official):
    assert bedrock_rules.is_official_base_url(base_url) is official
