import json
from unittest import mock
from unittest.mock import patch as mock_patch

import pytest

from ddtrace.contrib.internal.bedrock_inference_profiles import _clear_inference_profile_cache
from ddtrace.contrib.internal.botocore.services.bedrock import _extract_streamed_response_metadata
from ddtrace.contrib.internal.botocore.services.bedrock import get_cache_write_tokens_by_ttl
from ddtrace.llmobs import LLMObs as llmobs_service
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_input_messages
from ddtrace.llmobs._utils import get_llmobs_output_messages
from ddtrace.llmobs._utils import get_llmobs_span_kind
from tests.contrib.botocore.bedrock_utils import _MODELS
from tests.contrib.botocore.bedrock_utils import _REQUEST_BODIES
from tests.contrib.botocore.bedrock_utils import BOTO_VERSION
from tests.contrib.botocore.bedrock_utils import FETCH_CONCEPT_TOOL_DEFINITION
from tests.contrib.botocore.bedrock_utils import bedrock_converse_args_with_system_and_tool
from tests.contrib.botocore.bedrock_utils import create_bedrock_converse_request
from tests.contrib.botocore.bedrock_utils import get_mock_anthropic_invoke_response
from tests.contrib.botocore.bedrock_utils import get_mock_invoke_response
from tests.contrib.botocore.bedrock_utils import get_mock_response_data
from tests.contrib.botocore.bedrock_utils import get_request_vcr
from tests.llmobs._utils import assert_llmobs_span_data
from tests.utils import override_config
from tests.utils import override_global_config


BEDROCK_TAGS = {"service": "aws.bedrock-runtime", "ml_app": "<ml-app-name>", "integration": "bedrock"}


def _converse_1h_ttl_cache_request(word):
    """Converse request that writes a 1-hour prompt cache entry, as recorded in the 1h TTL cassettes."""
    return {
        "modelId": "us.anthropic.claude-sonnet-4-6",
        "messages": [{"role": "user", "content": [{"text": "What is a service"}]}],
        "inferenceConfig": {"temperature": 0.7, "maxTokens": 1000, "stopSequences": []},
        "system": [
            {"text": "Software architecture guidelines: " + word * 1024},
            {"cachePoint": {"type": "default", "ttl": "1h"}},
        ],
    }


class TestLLMObsBedrock:
    @classmethod
    def _assert_llm_span(
        cls,
        span,
        n_output,
        model_id=None,
        input_message=False,
        output_message=False,
        output_role=None,
        metadata=None,
        metrics=None,
    ):
        expected_input = [{"content": mock.ANY, "role": "user"}] if input_message else [{"content": mock.ANY}]
        expected_output_message = {"content": mock.ANY}
        if output_role:
            expected_output_message["role"] = output_role
        expected_output = [dict(expected_output_message) for _ in range(n_output)] if output_message else []

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(span),
            span_kind="llm",
            model_name=model_id or "",
            model_provider="amazon_bedrock",
            input_messages=expected_input,
            output_messages=expected_output,
            # Pass metadata only when explicitly provided so the matcher skips the
            # subset check (mirrors the prior ``mock.ANY`` whole-value escape hatch).
            metadata=metadata if metadata is not None else None,
            metrics=metrics if metrics is not None else None,
            tags=BEDROCK_TAGS,
        )

    @classmethod
    def _test_llmobs_invoke(cls, provider, bedrock_client, test_spans, cassette_name=None, n_output=1):
        if cassette_name is None:
            cassette_name = "%s_invoke.yaml" % provider
        body = _REQUEST_BODIES[provider]
        expected_metadata = None

        if provider == "cohere":
            body = {
                "prompt": "\n\nHuman: %s\n\nAssistant: Can you explain what a LLM chain is?",
                "temperature": 0.9,
                "p": 1.0,
                "k": 0,
                "max_tokens": 10,
                "stop_sequences": [],
                "stream": False,
                "num_generations": n_output,
            }
            expected_metadata = {"temperature": 0.9, "max_tokens": 10}

        with get_request_vcr().use_cassette(cassette_name):
            body, model = json.dumps(body), _MODELS[provider]
            if provider == "anthropic_message":
                # we do this to reuse a cassette which tests
                # cross-region inference
                model = "us." + model
            response = bedrock_client.invoke_model(body=body, modelId=model)
            json.loads(response.get("body").read())
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        cls._assert_llm_span(
            spans[0],
            n_output,
            model_id=model,
            input_message="message" in provider,
            output_message=True,
            # Anthropic Messages responses carry content blocks, so the role is
            # captured the same way the Anthropic SDK and Converse integrations do.
            output_role="assistant" if provider == "anthropic_message" else None,
            metadata=expected_metadata,
        )

    @classmethod
    def _test_llmobs_invoke_stream(
        cls, provider, bedrock_client, test_spans, cassette_name=None, n_output=1, expected_metrics=None
    ):
        if cassette_name is None:
            cassette_name = "%s_invoke_stream.yaml" % provider
        body = _REQUEST_BODIES[provider]
        expected_metadata = None

        if provider == "cohere":
            body = {
                "prompt": "\n\nHuman: %s\n\nAssistant: Can you explain what a LLM chain is?",
                "temperature": 0.9,
                "p": 1.0,
                "k": 0,
                "max_tokens": 10,
                "stop_sequences": [],
                "stream": True,
                "num_generations": n_output,
            }
            expected_metadata = {"temperature": 0.9, "max_tokens": 10}

        with get_request_vcr().use_cassette(cassette_name):
            body, model = json.dumps(body), _MODELS[provider]
            response = bedrock_client.invoke_model_with_response_stream(body=body, modelId=model)
            for _ in response.get("body"):
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        cls._assert_llm_span(
            spans[0],
            n_output,
            model_id=model,
            input_message="message" in provider,
            output_message=True,
            metadata=expected_metadata,
            metrics=expected_metrics,
        )

    def test_llmobs_ai21_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke("ai21", bedrock_client, test_spans)

    def test_llmobs_amazon_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke("amazon", bedrock_client, test_spans)

    def test_llmobs_anthropic_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke("anthropic", bedrock_client, test_spans)

    def test_llmobs_anthropic_message(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke("anthropic_message", bedrock_client, test_spans)

    def test_llmobs_cohere_single_output_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke("cohere", bedrock_client, test_spans, cassette_name="cohere_invoke_single_output.yaml")

    def test_llmobs_cohere_multi_output_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke(
            "cohere",
            bedrock_client,
            test_spans,
            cassette_name="cohere_invoke_multi_output.yaml",
            n_output=2,
        )

    def test_llmobs_meta_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke("meta", bedrock_client, test_spans)

    def test_llmobs_cohere_rerank_invoke(self, bedrock_client, bedrock_llmobs, test_spans):
        cassette_name = "cohere_rerank_invoke.yaml"
        model = "cohere.rerank-v3-5:0"
        prompt_data = "What is the capital of the United States?"
        documents = [
            "Carson City is the capital city of the American state of Nevada.",
            "The Commonwealth of the Northern Mariana Islands's capital is Saipan.",
        ]
        body = json.dumps({"query": prompt_data, "documents": documents, "api_version": 2, "top_n": 3})
        with get_request_vcr().use_cassette(cassette_name):
            response = bedrock_client.invoke_model(body=body, modelId=model)
            json.loads(response.get("body").read())
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        self._assert_llm_span(spans[0], 1, model_id=model)

    def test_llmobs_amazon_invoke_stream(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke_stream(
            "amazon",
            bedrock_client,
            test_spans,
            expected_metrics={"input_tokens": 18, "output_tokens": 51, "total_tokens": 69},
        )

    def test_llmobs_amazon_nova_invoke_stream_token_usage(self, bedrock_client, bedrock_llmobs, test_spans):
        # Nova streams report 0 tokens in amazon-bedrock-invocationMetrics; the real counts are in metadata.usage
        body = {
            "schemaVersion": "messages-v1",
            "messages": [{"role": "user", "content": [{"text": "Say hello world."}]}],
            "inferenceConfig": {"maxTokens": 20, "temperature": 0},
        }
        with get_request_vcr().use_cassette("amazon_nova_invoke_stream.yaml"):
            response = bedrock_client.invoke_model_with_response_stream(
                body=json.dumps(body), modelId="us.amazon.nova-micro-v1:0"
            )
            for _ in response.get("body"):
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        metrics = _get_llmobs_data_metastruct(spans[0])["metrics"]
        assert metrics["input_tokens"] == 4
        assert metrics["output_tokens"] == 20
        assert metrics["total_tokens"] == 24

    @pytest.mark.parametrize("stream_metadata", [None, "unexpected", {"usage": None}])
    def test_llmobs_invoke_stream_non_dict_metadata_keeps_invocation_metrics(self, stream_metadata):
        request = {"model_provider": "amazon"}
        streamed_body = [
            {
                "amazon-bedrock-invocationMetrics": {"inputTokenCount": 3, "outputTokenCount": 5},
                "metadata": stream_metadata,
            }
        ]
        result = _extract_streamed_response_metadata(request, streamed_body)
        assert result["usage.prompt_tokens"] == 3
        assert result["usage.completion_tokens"] == 5
        assert request["usage"] == {"input_tokens": 3, "output_tokens": 5}

    @pytest.mark.parametrize("invocation_metrics", [None, "unexpected", ["unexpected"]])
    def test_llmobs_invoke_stream_non_dict_invocation_metrics(self, invocation_metrics):
        request = {"model_provider": "custom"}
        streamed_body = [{"amazon-bedrock-invocationMetrics": invocation_metrics}]
        result = _extract_streamed_response_metadata(request, streamed_body)
        assert result == {"response.duration": None, "usage.prompt_tokens": None, "usage.completion_tokens": None}

    def test_llmobs_anthropic_invoke_stream(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke_stream(
            "anthropic",
            bedrock_client,
            test_spans,
            expected_metrics={"input_tokens": 25, "output_tokens": 4, "total_tokens": 29},
        )

    def test_llmobs_anthropic_message_invoke_stream(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke_stream(
            "anthropic_message",
            bedrock_client,
            test_spans,
            expected_metrics={"input_tokens": 21, "output_tokens": 22, "total_tokens": 43},
        )

    _ANTHROPIC_CACHE_MODEL = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    # Haiku 4.5 only caches a prefix of at least 4096 tokens.
    _ANTHROPIC_CACHE_SYSTEM_PROMPT = " ".join(
        "Guideline %d: services must log structured events and expose health checks." % i for i in range(450)
    )
    _ANTHROPIC_CACHE_USAGE = {
        "input_tokens": 12,
        "cache_creation_input_tokens": 1500,
        "cache_read_input_tokens": 2048,
        "cache_creation": {"ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 1000},
        "output_tokens": 40,
    }

    @classmethod
    def _anthropic_cache_request_body(cls, ttl, question):
        cache_control = {"type": "ephemeral"}
        if ttl:
            cache_control["ttl"] = ttl
        return json.dumps(
            {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 60,
                "system": [
                    {
                        "type": "text",
                        "text": "[%s] %s" % (ttl or "5m", cls._ANTHROPIC_CACHE_SYSTEM_PROMPT),
                        "cache_control": cache_control,
                    }
                ],
                "messages": [{"role": "user", "content": [{"type": "text", "text": question}]}],
            }
        )

    def test_llmobs_anthropic_message_invoke_prompt_caching(self, bedrock_client, bedrock_llmobs, test_spans):
        # The token-count headers have no cache counts; they are only in the Anthropic response body.
        with get_request_vcr().use_cassette("anthropic_message_invoke_prompt_caching.yaml"):
            for question in ("What is a service? One sentence.", "What is a health check? One sentence."):
                response = bedrock_client.invoke_model(
                    body=self._anthropic_cache_request_body(None, question), modelId=self._ANTHROPIC_CACHE_MODEL
                )
                json.loads(response.get("body").read())
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 7219,
            "output_tokens": 26,
            "total_tokens": 7245,
            "cache_write_input_tokens": 7205,
            "cache_read_input_tokens": 0,
            "ephemeral_1h_input_tokens": 0,
            "ephemeral_5m_input_tokens": 7205,
        }
        assert _get_llmobs_data_metastruct(spans[1])["metrics"] == {
            "input_tokens": 7220,
            "output_tokens": 35,
            "total_tokens": 7255,
            "cache_write_input_tokens": 0,
            "cache_read_input_tokens": 7205,
            "ephemeral_1h_input_tokens": 0,
            "ephemeral_5m_input_tokens": 0,
        }

    def test_llmobs_anthropic_message_invoke_stream_prompt_caching(self, bedrock_client, bedrock_llmobs, test_spans):
        with get_request_vcr().use_cassette("anthropic_message_invoke_stream_prompt_caching.yaml"):
            for question in ("What is structured logging? One sentence.", "What is an event? One sentence."):
                response = bedrock_client.invoke_model_with_response_stream(
                    body=self._anthropic_cache_request_body("1h", question), modelId=self._ANTHROPIC_CACHE_MODEL
                )
                for _ in response.get("body"):
                    pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 7219,
            "output_tokens": 44,
            "total_tokens": 7263,
            "cache_write_input_tokens": 7205,
            "cache_read_input_tokens": 0,
            "ephemeral_1h_input_tokens": 7205,
            "ephemeral_5m_input_tokens": 0,
        }
        assert _get_llmobs_data_metastruct(spans[1])["metrics"] == {
            "input_tokens": 7219,
            "output_tokens": 29,
            "total_tokens": 7248,
            "cache_write_input_tokens": 0,
            "cache_read_input_tokens": 7205,
            "ephemeral_1h_input_tokens": 0,
            "ephemeral_5m_input_tokens": 0,
        }

    def test_llmobs_anthropic_message_invoke_prompt_caching_no_ttl_breakdown(
        self, bedrock_client, bedrock_llmobs, test_spans, mock_invoke_model_http
    ):
        # Responses without usage.cache_creation only support the 5 minute TTL.
        usage = {
            "input_tokens": 11,
            "cache_creation_input_tokens": 1028,
            "cache_read_input_tokens": 0,
            "output_tokens": 9,
        }
        mock_response = get_mock_anthropic_invoke_response(
            usage=usage, input_token_header="11", output_token_header="9"
        )
        with mock_patch.object(bedrock_client, "_make_request") as mock_invoke_model_call:
            mock_invoke_model_call.return_value = mock_invoke_model_http, mock_response
            response = bedrock_client.invoke_model(
                body=self._anthropic_cache_request_body(None, "Hi"), modelId=self._ANTHROPIC_CACHE_MODEL
            )
            json.loads(response.get("body").read())
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 1039,
            "output_tokens": 9,
            "total_tokens": 1048,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 1028,
            "ephemeral_1h_input_tokens": 0,
            "ephemeral_5m_input_tokens": 1028,
        }

    def test_llmobs_anthropic_invoke_stream_message_delta_replaces_message_start_usage(self):
        request = {"model_provider": "anthropic"}
        streamed_body = [
            {"type": "message_start", "message": {"usage": dict(self._ANTHROPIC_CACHE_USAGE, output_tokens=1)}},
            # Newer responses repeat the input and cache counts in message_delta without the TTL breakdown.
            {
                "type": "message_delta",
                "usage": {"input_tokens": 12, "cache_creation_input_tokens": 1500, "output_tokens": 40},
            },
            {
                "type": "message_stop",
                "amazon-bedrock-invocationMetrics": {"inputTokenCount": 12, "outputTokenCount": 40},
            },
        ]
        _extract_streamed_response_metadata(request, streamed_body)
        assert request["usage"] == {
            "input_tokens": 12,
            "output_tokens": 40,
            "cache_read_input_tokens": 2048,
            "cache_write_input_tokens": 1500,
            "ephemeral_1h_input_tokens": 1000,
            "ephemeral_5m_input_tokens": 500,
        }

    def _invoke_with_mock_response(self, bedrock_client, mock_invoke_model_http, mock_response, model_id, body):
        with mock_patch.object(bedrock_client, "_make_request") as mock_invoke_model_call:
            mock_invoke_model_call.return_value = mock_invoke_model_http, mock_response
            response = bedrock_client.invoke_model(body=body, modelId=model_id)
            return json.loads(response.get("body").read())

    def test_llmobs_anthropic_invoke_unresolved_inference_profile_prompt_caching(
        self, bedrock_client, bedrock_llmobs, test_spans, mock_invoke_model_http
    ):
        # Without resolution the profile ARN maps to provider "custom"; the Anthropic body still has the counts.
        _clear_inference_profile_cache()
        mock_response = get_mock_anthropic_invoke_response(
            usage=self._ANTHROPIC_CACHE_USAGE, input_token_header="12", output_token_header="40"
        )
        self._invoke_with_mock_response(
            bedrock_client,
            mock_invoke_model_http,
            mock_response,
            "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/1arbu5hu2sjr",
            self._anthropic_cache_request_body(None, "Hi"),
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 3560,
            "output_tokens": 40,
            "total_tokens": 3600,
            "cache_read_input_tokens": 2048,
            "cache_write_input_tokens": 1500,
            "ephemeral_1h_input_tokens": 1000,
            "ephemeral_5m_input_tokens": 500,
        }

    def test_llmobs_invoke_cache_token_headers(
        self, bedrock_client, bedrock_llmobs, test_spans, mock_invoke_model_http
    ):
        # Bedrock reports cache totals in headers for every provider, even when the body has no usage.
        mock_response = get_mock_invoke_response(
            {"generation": "A service is a unit of software.", "stop_reason": "stop"},
            input_token_header="10",
            output_token_header="8",
            extra_headers={
                "x-amzn-bedrock-cache-read-input-token-count": "2048",
                "x-amzn-bedrock-cache-write-input-token-count": "0",
            },
        )
        self._invoke_with_mock_response(
            bedrock_client,
            mock_invoke_model_http,
            mock_response,
            "meta.llama3-1-8b-instruct-v1:0",
            json.dumps({"prompt": "What is a service?", "max_gen_len": 60}),
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 2058,
            "output_tokens": 8,
            "total_tokens": 2066,
            "cache_read_input_tokens": 2048,
            "cache_write_input_tokens": 0,
        }

    def test_llmobs_anthropic_invoke_invalid_token_count(
        self, bedrock_client, bedrock_llmobs, test_spans, mock_invoke_model_http
    ):
        # A malformed count is dropped; it must not break the caller's read of the body.
        usage = {"input_tokens": "n/a", "output_tokens": 9}
        mock_response = get_mock_anthropic_invoke_response(
            usage=usage, input_token_header="11", output_token_header="9"
        )
        body = self._invoke_with_mock_response(
            bedrock_client,
            mock_invoke_model_http,
            mock_response,
            self._ANTHROPIC_CACHE_MODEL,
            self._anthropic_cache_request_body(None, "Hi"),
        )
        assert body["usage"] == usage
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert spans[0].error == 0
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 11,
            "output_tokens": 9,
            "total_tokens": 20,
        }

    def test_llmobs_anthropic_invoke_stream_unresolved_inference_profile_usage(self):
        request = {"model_provider": "custom", "model_name": "1arbu5hu2sjr"}
        streamed_body = [
            {"type": "message_start", "message": {"usage": dict(self._ANTHROPIC_CACHE_USAGE, output_tokens=1)}},
            {"type": "message_delta", "usage": {"output_tokens": 40}},
            {
                "type": "message_stop",
                "amazon-bedrock-invocationMetrics": {
                    "inputTokenCount": 12,
                    "outputTokenCount": 40,
                    "cacheReadInputTokenCount": 2048,
                    "cacheWriteInputTokenCount": 1500,
                },
            },
        ]
        _extract_streamed_response_metadata(request, streamed_body)
        assert request["usage"] == {
            "input_tokens": 12,
            "output_tokens": 40,
            "cache_read_input_tokens": 2048,
            "cache_write_input_tokens": 1500,
            "ephemeral_1h_input_tokens": 1000,
            "ephemeral_5m_input_tokens": 500,
        }

    def test_llmobs_invoke_stream_invocation_metrics_cache_tokens(self):
        # Non-Anthropic streams have no TTL split; the invocation metrics still carry the cache totals.
        request = {"model_provider": "meta", "model_name": "llama3-1-8b-instruct-v1:0"}
        streamed_body = [
            {"generation": "A service", "stop_reason": None},
            {
                "generation": ".",
                "stop_reason": "stop",
                "amazon-bedrock-invocationMetrics": {
                    "inputTokenCount": 10,
                    "outputTokenCount": 8,
                    "cacheReadInputTokenCount": 2048,
                    "cacheWriteInputTokenCount": 0,
                },
            },
        ]
        _extract_streamed_response_metadata(request, streamed_body)
        assert request["usage"] == {
            "input_tokens": 10,
            "output_tokens": 8,
            "cache_read_input_tokens": 2048,
            "cache_write_input_tokens": 0,
        }

    def test_llmobs_cohere_single_output_invoke_stream(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke_stream(
            "cohere",
            bedrock_client,
            test_spans,
            cassette_name="cohere_invoke_stream_single_output.yaml",
            expected_metrics={"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
        )

    def test_llmobs_cohere_multi_output_invoke_stream(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke_stream(
            "cohere",
            bedrock_client,
            test_spans,
            cassette_name="cohere_invoke_stream_multi_output.yaml",
            n_output=2,
            expected_metrics={"input_tokens": 40, "output_tokens": 20, "total_tokens": 60},
        )

    def test_llmobs_meta_invoke_stream(self, bedrock_client, bedrock_llmobs, test_spans):
        self._test_llmobs_invoke_stream(
            "meta",
            bedrock_client,
            test_spans,
            expected_metrics={"input_tokens": 10, "output_tokens": 60, "total_tokens": 70},
        )

    def test_llmobs_only_patches_bedrock(self, tracer, bedrock_llmobs, test_spans):
        llmobs_service.disable()

        with override_global_config(
            {"_dd_api_key": "<not-a-real-api_key>", "_llmobs_ml_app": "<ml-app-name>", "service": "tests.llmobs"}
        ):
            llmobs_service.enable(integrations_enabled=True)
            # ensure we don't get spans for non-bedrock services
            from botocore.exceptions import ClientError
            import botocore.session

            session = botocore.session.get_session()
            sqs_client = session.create_client("sqs", region_name="us-east-1")
            try:
                sqs_client.list_queues()
            except ClientError:
                pass
            # Filter out urllib3 spans - we only care that SQS/botocore spans aren't generated
            traces = test_spans.pop_traces()
            non_urllib3_traces = [[s for s in t if s.name != "urllib3.request"] for t in traces]
            non_urllib3_traces = [t for t in non_urllib3_traces if t]  # Remove empty traces
            assert non_urllib3_traces == []

        llmobs_service.disable()

    def test_llmobs_error(self, bedrock_client, bedrock_llmobs, test_spans, request_vcr):
        import botocore

        with pytest.raises(botocore.exceptions.ClientError):
            with request_vcr.use_cassette("meta_invoke_error.yaml"):
                body, model = json.dumps(_REQUEST_BODIES["meta"]), _MODELS["meta"]
                response = bedrock_client.invoke_model(body=body, modelId=model)
                json.loads(response.get("body").read())
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name=model,
            model_provider="amazon_bedrock",
            input_messages=[{"content": mock.ANY}],
            output_messages=[{"content": ""}],
            error={
                "type": spans[0].get_tag("error.type"),
                "message": spans[0].get_tag("error.message"),
                "stack": spans[0].get_tag("error.stack"),
            },
            tags=BEDROCK_TAGS,
        )

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        request_params = create_bedrock_converse_request(**bedrock_converse_args_with_system_and_tool)
        with request_vcr.use_cassette("bedrock_converse.yaml"):
            response = bedrock_client.converse(**request_params)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="anthropic.claude-3-sonnet-20240229-v1:0",
            model_provider="amazon_bedrock",
            input_messages=[
                {"role": "system", "content": request_params.get("system")[0]["text"]},
                {"role": "user", "content": request_params.get("messages")[0].get("content")[0].get("text")},
            ],
            output_messages=[
                {
                    "role": "assistant",
                    "content": response["output"]["message"]["content"][0]["text"],
                    "tool_calls": [
                        {
                            "arguments": {"concept": "distributed tracing"},
                            "name": "fetch_concept",
                            "tool_id": mock.ANY,
                            "type": "toolUse",
                        }
                    ],
                }
            ],
            metadata={
                "stop_reason": "tool_use",
                "temperature": request_params.get("inferenceConfig", {}).get("temperature"),
                "max_tokens": request_params.get("inferenceConfig", {}).get("maxTokens"),
            },
            metrics={
                "input_tokens": response["usage"]["inputTokens"],
                "output_tokens": response["usage"]["outputTokens"],
                "total_tokens": response["usage"]["totalTokens"],
            },
            tool_definitions=[FETCH_CONCEPT_TOOL_DEFINITION],
            tags=BEDROCK_TAGS,
        )

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_resolves_application_inference_profile(
        self, bedrock_client, request_vcr, bedrock_llmobs, test_spans
    ):
        """With resolution enabled, an application-inference-profile ARN modelId is reported as its
        underlying foundation model, and the internal GetInferenceProfile call produces no span.
        """
        profile_arn = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/1arbu5hu2sjr"
        _clear_inference_profile_cache()
        with override_config("botocore", {"bedrock_resolve_inference_profile": True}):
            with request_vcr.use_cassette("bedrock_converse_inference_profile.yaml"):
                response = bedrock_client.converse(
                    modelId=profile_arn,
                    messages=[{"role": "user", "content": [{"text": "Explain distributed tracing in one sentence."}]}],
                    inferenceConfig={"maxTokens": 100, "temperature": 0.0},
                )
        _clear_inference_profile_cache()

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1  # the internal bedrock:GetInferenceProfile call is untraced
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="anthropic.claude-haiku-4-5-20251001-v1:0",
            model_provider="amazon_bedrock",
            input_messages=[{"role": "user", "content": "Explain distributed tracing in one sentence."}],
            output_messages=[{"role": "assistant", "content": response["output"]["message"]["content"][0]["text"]}],
            metrics={
                "input_tokens": response["usage"]["inputTokens"],
                "output_tokens": response["usage"]["outputTokens"],
                "total_tokens": response["usage"]["totalTokens"],
            },
            tags=BEDROCK_TAGS,
        )

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_error(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        """Test error handling for the Bedrock Converse API."""
        import botocore

        user_content = "Explain the concept of distributed tracing in a simple way"
        request_params = create_bedrock_converse_request(user_message=user_content)

        with pytest.raises(botocore.exceptions.ClientError):
            with request_vcr.use_cassette("bedrock_converse_error.yaml"):
                bedrock_client.converse(**request_params)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="anthropic.claude-3-sonnet-20240229-v1:0",
            model_provider="amazon_bedrock",
            input_messages=[{"role": "user", "content": "Explain the concept of distributed tracing in a simple way"}],
            output_messages=[{"content": ""}],
            metadata={
                "temperature": request_params.get("inferenceConfig", {}).get("temperature", 0.0),
                "max_tokens": request_params.get("inferenceConfig", {}).get("maxTokens", 0),
            },
            error={
                "type": spans[0].get_tag("error.type"),
                "message": spans[0].get_tag("error.message"),
                "stack": spans[0].get_tag("error.stack"),
            },
            tags=BEDROCK_TAGS,
        )

    def test_llmobs_invoke_stream_aborted_keeps_partial_response(self, bedrock_client, bedrock_llmobs, test_spans):
        """A stream abandoned part-way still carries the text received before the abort.

        Throwing into the traced stream's generator is what a consumer-side cancellation looks
        like from the handler's point of view. Before the fix the exception path tagged the span
        with no response at all, so an interrupted request lost its output entirely.
        """
        body = json.dumps(_REQUEST_BODIES["anthropic_message"])
        model = _MODELS["anthropic_message"]
        partial = ""
        with get_request_vcr().use_cassette("anthropic_message_invoke_stream.yaml"):
            response = bedrock_client.invoke_model_with_response_stream(body=body, modelId=model)
            stream = iter(response.get("body"))
            for _ in range(3):
                chunk = json.loads(next(stream)["chunk"]["bytes"])
                if chunk.get("type") == "content_block_delta":
                    partial += chunk["delta"].get("text", "")
            with pytest.raises(ValueError):
                stream.throw(ValueError("client went away"))

        assert partial
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span = spans[0]
        assert span.error == 1
        assert span.get_tag("error.type") == "builtins.ValueError"
        assert get_llmobs_span_kind(span) == "llm"
        assert get_llmobs_input_messages(span) is not None
        assert get_llmobs_output_messages(span) == [{"content": partial, "role": ""}]

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_stream_aborted_keeps_partial_response(
        self, bedrock_client, request_vcr, bedrock_llmobs, test_spans
    ):
        """An aborted converse stream keeps its partial output *and* is marked as an error.

        The partial output already survived — the converse handler feeds the accumulated
        stream processor through on the error path — but the span was finished clean, so an
        interrupted request was indistinguishable from a successful one.
        """
        request_params = create_bedrock_converse_request(**bedrock_converse_args_with_system_and_tool)
        partial = ""
        with request_vcr.use_cassette("bedrock_converse_stream.yaml"):
            response = bedrock_client.converse_stream(**request_params)
            stream = iter(response["stream"])
            for _ in range(5):
                chunk = next(stream)
                delta = chunk.get("contentBlockDelta", {}).get("delta", {})
                partial += delta.get("text", "")
            with pytest.raises(ValueError):
                stream.throw(ValueError("client went away"))

        assert partial
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span = spans[0]
        assert span.error == 1
        assert span.get_tag("error.type") == "builtins.ValueError"
        assert get_llmobs_span_kind(span) == "llm"
        assert get_llmobs_output_messages(span)[0]["content"] == partial

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_stream(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        output_msg = ""
        request_params = create_bedrock_converse_request(**bedrock_converse_args_with_system_and_tool)
        with request_vcr.use_cassette("bedrock_converse_stream.yaml"):
            response = bedrock_client.converse_stream(**request_params)
            for chunk in response["stream"]:
                if "contentBlockDelta" in chunk and "delta" in chunk["contentBlockDelta"]:
                    if "text" in chunk["contentBlockDelta"]["delta"]:
                        output_msg += chunk["contentBlockDelta"]["delta"]["text"]

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="anthropic.claude-3-sonnet-20240229-v1:0",
            model_provider="amazon_bedrock",
            input_messages=[
                {"role": "system", "content": request_params.get("system")[0]["text"]},
                {"role": "user", "content": request_params.get("messages")[0].get("content")[0].get("text")},
            ],
            output_messages=[
                {
                    "role": "assistant",
                    "content": output_msg,
                    "tool_calls": [
                        {
                            "arguments": {"concept": "distributed tracing"},
                            "name": "fetch_concept",
                            "tool_id": mock.ANY,
                            "type": "toolUse",
                        }
                    ],
                }
            ],
            metadata={
                "temperature": request_params.get("inferenceConfig", {}).get("temperature"),
                "max_tokens": request_params.get("inferenceConfig", {}).get("maxTokens"),
            },
            metrics={
                "input_tokens": 259,
                "output_tokens": 64,
                "total_tokens": 323,
            },
            tool_definitions=[FETCH_CONCEPT_TOOL_DEFINITION],
            tags=BEDROCK_TAGS,
        )

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_stream_does_not_modify_tool_use(
        self, bedrock_client, request_vcr, bedrock_llmobs, test_spans
    ):
        """
        Verify that LLM Obs does not write into the toolUse dicts of the streamed chunks.

        Consumers such as LlamaIndex keep the toolUse dict from contentBlockStart and append each
        delta's input to it, so any write by the stream processor duplicates the tool input.
        """
        tool_use = None
        request_params = create_bedrock_converse_request(**bedrock_converse_args_with_system_and_tool)
        with request_vcr.use_cassette("bedrock_converse_stream.yaml"):
            response = bedrock_client.converse_stream(**request_params)
            for chunk in response["stream"]:
                start = chunk.get("contentBlockStart", {}).get("start", {})
                if "toolUse" in start:
                    tool_use = start["toolUse"]
                delta = chunk.get("contentBlockDelta", {}).get("delta", {})
                if tool_use is not None and "toolUse" in delta:
                    tool_use["input"] = tool_use.get("input", "") + delta["toolUse"]["input"]

        assert tool_use is not None
        assert json.loads(tool_use["input"]) == {"concept": "distributed tracing"}
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        tool_calls = get_llmobs_output_messages(spans[0])[0]["tool_calls"]
        assert [tool_call["arguments"] for tool_call in tool_calls] == [{"concept": "distributed tracing"}]

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_modified_stream(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        """
        Verify that LLM Obs tracing works even if stream chunks are modified mid-stream.
        """
        output_msg = ""
        request_params = create_bedrock_converse_request(**bedrock_converse_args_with_system_and_tool)
        with request_vcr.use_cassette("bedrock_converse_stream.yaml"):
            response = bedrock_client.converse_stream(**request_params)
            for chunk in response["stream"]:
                if "contentBlockDelta" in chunk and "delta" in chunk["contentBlockDelta"]:
                    if "text" in chunk["contentBlockDelta"]["delta"]:
                        output_msg += chunk["contentBlockDelta"]["delta"]["text"]
                # delete keys from streamed chunk
                [chunk.pop(key) for key in list(chunk.keys())]

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="anthropic.claude-3-sonnet-20240229-v1:0",
            model_provider="amazon_bedrock",
            input_messages=[
                {"role": "system", "content": request_params.get("system")[0]["text"]},
                {"role": "user", "content": request_params.get("messages")[0].get("content")[0].get("text")},
            ],
            output_messages=[
                {
                    "role": "assistant",
                    "content": output_msg,
                    "tool_calls": [
                        {
                            "arguments": {"concept": "distributed tracing"},
                            "name": "fetch_concept",
                            "tool_id": mock.ANY,
                            "type": "toolUse",
                        }
                    ],
                }
            ],
            metadata={
                "temperature": request_params.get("inferenceConfig", {}).get("temperature"),
                "max_tokens": request_params.get("inferenceConfig", {}).get("maxTokens"),
            },
            metrics={
                "input_tokens": 259,
                "output_tokens": 64,
                "total_tokens": 323,
            },
            tool_definitions=[FETCH_CONCEPT_TOOL_DEFINITION],
            tags=BEDROCK_TAGS,
        )

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_prompt_caching(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        """Test that prompt caching metrics are properly captured for both cache creation and cache read."""
        large_system_prompt = "Software architecture guidelines: " + "bye " * 1024
        large_system_content = [
            {"text": large_system_prompt},
            {"cachePoint": {"type": "default"}},
        ]
        with request_vcr.use_cassette("bedrock_converse_prompt_caching.yaml"):
            _, _ = (
                bedrock_client.converse(
                    **create_bedrock_converse_request(
                        system=large_system_content,
                        user_message="What is a service",
                        modelId="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                    )
                ),
                bedrock_client.converse(
                    **create_bedrock_converse_request(
                        system=large_system_content,
                        user_message="What is a ml app",
                        modelId="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                    )
                ),
            )
            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 2
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                model_provider="amazon_bedrock",
                input_messages=[
                    {"role": "system", "content": large_system_prompt},
                    {"role": "system", "content": "[Unsupported content type: cachePoint]"},
                    {"role": "user", "content": "What is a service"},
                ],
                output_messages=[{"role": "assistant", "content": mock.ANY}],
                metadata={
                    "max_tokens": 1000,
                    "stop_reason": "end_turn",
                    "temperature": 0.7,
                },
                metrics={
                    "input_tokens": 1039,
                    "output_tokens": 264,
                    "total_tokens": 1303,
                    "cache_write_input_tokens": 1028,
                    "cache_read_input_tokens": 0,
                },
                tags=BEDROCK_TAGS,
            )
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[1]),
                span_kind="llm",
                model_name="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                model_provider="amazon_bedrock",
                input_messages=[
                    {"role": "system", "content": large_system_prompt},
                    {"role": "system", "content": "[Unsupported content type: cachePoint]"},
                    {"role": "user", "content": "What is a ml app"},
                ],
                output_messages=[{"role": "assistant", "content": mock.ANY}],
                metadata={
                    "max_tokens": 1000,
                    "stop_reason": "end_turn",
                    "temperature": 0.7,
                },
                metrics={
                    "input_tokens": 1040,
                    "output_tokens": 185,
                    "total_tokens": 1225,
                    "cache_write_input_tokens": 0,
                    "cache_read_input_tokens": 1028,
                },
                tags=BEDROCK_TAGS,
            )

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_stream_prompt_caching(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        """Test that prompt caching metrics are properly captured for streamed converse responses."""
        large_system_prompt = "Software architecture guidelines: " + "hello " * 1024
        large_system_content = [
            {"text": large_system_prompt},
            {"cachePoint": {"type": "default"}},
        ]
        with request_vcr.use_cassette("bedrock_converse_stream_prompt_caching.yaml"):
            stream_1 = bedrock_client.converse_stream(
                **create_bedrock_converse_request(
                    system=large_system_content,
                    user_message="What is a service",
                    modelId="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                )
            )
            for _ in stream_1["stream"]:
                pass
            stream_2 = bedrock_client.converse_stream(
                **create_bedrock_converse_request(
                    system=large_system_content,
                    user_message="What is a ml app",
                    modelId="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                )
            )
            for _ in stream_2["stream"]:
                pass

            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 2

            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                model_provider="amazon_bedrock",
                input_messages=[
                    {"content": large_system_prompt, "role": "system"},
                    {"role": "system", "content": "[Unsupported content type: cachePoint]"},
                    {"content": "What is a service", "role": "user"},
                ],
                output_messages=[{"content": mock.ANY, "role": "assistant"}],
                metadata={
                    "max_tokens": 1000,
                    "temperature": 0.7,
                },
                metrics={
                    "input_tokens": 1039,
                    "output_tokens": 236,
                    "total_tokens": 1275,
                    "cache_write_input_tokens": 1028,
                    "cache_read_input_tokens": 0,
                },
                tags=BEDROCK_TAGS,
            )
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[1]),
                span_kind="llm",
                model_name="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
                model_provider="amazon_bedrock",
                input_messages=[
                    {"content": large_system_prompt, "role": "system"},
                    {"role": "system", "content": "[Unsupported content type: cachePoint]"},
                    {"content": "What is a ml app", "role": "user"},
                ],
                output_messages=[{"content": mock.ANY, "role": "assistant"}],
                metadata={
                    "max_tokens": 1000,
                    "temperature": 0.7,
                },
                metrics={
                    "input_tokens": 1040,
                    "output_tokens": 250,
                    "total_tokens": 1290,
                    "cache_write_input_tokens": 0,
                    "cache_read_input_tokens": 1028,
                },
                tags=BEDROCK_TAGS,
            )

    @pytest.mark.skipif(BOTO_VERSION < (1, 42, 31), reason="Converse cache TTL fields require botocore 1.42.31")
    def test_llmobs_converse_prompt_caching_1h_ttl(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        """Test that the per-TTL cache write counts from usage.cacheDetails are captured."""
        with request_vcr.use_cassette("bedrock_converse_prompt_caching_1h_ttl.yaml"):
            bedrock_client.converse(**_converse_1h_ttl_cache_request("bye "))
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 1041,
            "output_tokens": 296,
            "total_tokens": 1337,
            "cache_write_input_tokens": 1031,
            "cache_read_input_tokens": 0,
            "ephemeral_1h_input_tokens": 1031,
            "ephemeral_5m_input_tokens": 0,
        }

    @pytest.mark.skipif(BOTO_VERSION < (1, 42, 31), reason="Converse cache TTL fields require botocore 1.42.31")
    def test_llmobs_converse_stream_prompt_caching_1h_ttl(
        self, bedrock_client, request_vcr, bedrock_llmobs, test_spans
    ):
        """Test that the per-TTL cache write counts from the stream metadata event are captured."""
        with request_vcr.use_cassette("bedrock_converse_stream_prompt_caching_1h_ttl.yaml"):
            stream = bedrock_client.converse_stream(**_converse_1h_ttl_cache_request("hello "))
            for _ in stream["stream"]:
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert _get_llmobs_data_metastruct(spans[0])["metrics"] == {
            "input_tokens": 1041,
            "output_tokens": 315,
            "total_tokens": 1356,
            "cache_write_input_tokens": 1031,
            "cache_read_input_tokens": 0,
            "ephemeral_1h_input_tokens": 1031,
            "ephemeral_5m_input_tokens": 0,
        }

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_tool_result_text(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        import botocore

        with pytest.raises(botocore.exceptions.ClientError):
            bedrock_client.converse(
                modelId="anthropic.claude-3-sonnet-20240229-v1:0",
                inferenceConfig={"temperature": 0.7, "topP": 0.9, "maxTokens": 1000, "stopSequences": []},
                messages=[
                    {"role": "user", "content": [{"toolResult": {"toolUseId": "foo", "content": [{"text": "bar"}]}}]}
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_input_messages(spans[0]) == [
            {"tool_results": [{"result": "bar", "tool_id": "foo", "type": "toolResult"}], "role": "user"}
        ]

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_tool_result_json(self, bedrock_client, request_vcr, bedrock_llmobs, test_spans):
        import botocore

        with pytest.raises(botocore.exceptions.ClientError):
            bedrock_client.converse(
                modelId="anthropic.claude-3-sonnet-20240229-v1:0",
                inferenceConfig={"temperature": 0.7, "topP": 0.9, "maxTokens": 1000, "stopSequences": []},
                messages=[
                    {
                        "role": "user",
                        "content": [{"toolResult": {"toolUseId": "foo", "content": [{"json": {"result": "bar"}}]}}],
                    }
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_input_messages(spans[0]) == [
            {"tool_results": [{"result": '{"result": "bar"}', "tool_id": "foo", "type": "toolResult"}], "role": "user"}
        ]

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_tool_result_json_non_text_or_json(
        self, bedrock_client, request_vcr, bedrock_llmobs, test_spans
    ):
        import botocore

        with pytest.raises(botocore.exceptions.ClientError):
            bedrock_client.converse(
                modelId="anthropic.claude-3-sonnet-20240229-v1:0",
                inferenceConfig={"temperature": 0.7, "topP": 0.9, "maxTokens": 1000, "stopSequences": []},
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "toolResult": {
                                    "toolUseId": "foo",
                                    "content": [
                                        {
                                            "image": {
                                                "format": "png",
                                                "source": {"s3Location": {"uri": "s3://bucket/key"}},
                                            }
                                        }
                                    ],
                                }
                            }
                        ],
                    }
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_input_messages(spans[0]) == [
            {
                "tool_results": [
                    {"result": "[Unsupported content type(s): image]", "tool_id": "foo", "type": "toolResult"}
                ],
                "role": "user",
            }
        ]

    @pytest.mark.skipif(BOTO_VERSION < (1, 34, 131), reason="Converse API not available until botocore 1.34.131")
    def test_llmobs_converse_guard_content_text(self, bedrock_client, bedrock_llmobs, test_spans):
        import botocore

        with pytest.raises(botocore.exceptions.ClientError):
            bedrock_client.converse(
                modelId="anthropic.claude-3-sonnet-20240229-v1:0",
                inferenceConfig={"temperature": 0.7, "topP": 0.9, "maxTokens": 1000, "stopSequences": []},
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "guardContent": {
                                    "text": {
                                        "text": "give me my bill",
                                        "qualifiers": ["guard_content"],
                                    }
                                }
                            }
                        ],
                    }
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_input_messages(spans[0]) == [{"content": "give me my bill", "role": "user"}]


@pytest.mark.parametrize(
    "ddtrace_global_config",
    [
        {},
        {"_llmobs_instrumented_proxy_urls": "http://localhost:4000"},
    ],
)
class TestLLMObsBedrockProxy:
    @classmethod
    def _test_llmobs_invoke_proxy(
        cls,
        ddtrace_global_config,
        provider,
        bedrock_client,
        test_spans,
        mock_invoke_model_http,
        n_output=1,
    ):
        body = _REQUEST_BODIES[provider]
        mock_invoke_model_response = get_mock_response_data(provider)
        if provider == "cohere":
            body = {
                "prompt": "\n\nHuman: %s\n\nAssistant: Can you explain what a LLM chain is?",
                "temperature": 0.9,
                "p": 1.0,
                "k": 0,
                "max_tokens": 10,
                "stop_sequences": [],
                "stream": False,
                "num_generations": n_output,
            }
        # mock out the completions response
        with mock_patch.object(bedrock_client, "_make_request") as mock_invoke_model_call:
            mock_invoke_model_call.return_value = mock_invoke_model_http, mock_invoke_model_response
            body, model = json.dumps(body), _MODELS[provider]
            response = bedrock_client.invoke_model(body=body, modelId=model)
            json.loads(response.get("body").read())

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        if "_llmobs_instrumented_proxy_urls" in ddtrace_global_config:
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="workflow",
                input_value=mock.ANY,
                output_value=mock.ANY,
                tags=BEDROCK_TAGS,
            )
        else:
            assert get_llmobs_span_kind(spans[0]) == "llm"

    @classmethod
    def _test_llmobs_invoke_stream_proxy(
        cls,
        ddtrace_global_config,
        provider,
        bedrock_client,
        test_spans,
        mock_invoke_model_http,
        n_output=1,
    ):
        body = _REQUEST_BODIES[provider]
        mock_invoke_model_response = get_mock_response_data(provider, stream=True)
        if provider == "cohere":
            body = {
                "prompt": "\n\nHuman: %s\n\nAssistant: Can you explain what a LLM chain is?",
                "temperature": 0.9,
                "p": 1.0,
                "k": 0,
                "max_tokens": 10,
                "stop_sequences": [],
                "stream": True,
                "num_generations": n_output,
            }
        # mock out the completions response
        with mock_patch.object(bedrock_client, "_make_request") as mock_invoke_model_call:
            mock_invoke_model_call.return_value = mock_invoke_model_http, mock_invoke_model_response
            body, model = json.dumps(body), _MODELS[provider]
            response = bedrock_client.invoke_model_with_response_stream(body=body, modelId=model)
            for _ in response.get("body"):
                pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        if (
            "_llmobs_instrumented_proxy_urls" in ddtrace_global_config
            and ddtrace_global_config["_llmobs_instrumented_proxy_urls"]
        ):
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="workflow",
                input_value=mock.ANY,
                output_value=mock.ANY,
                tags=BEDROCK_TAGS,
            )
        else:
            assert get_llmobs_span_kind(spans[0]) == "llm"

    def test_llmobs_ai21_invoke_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "ai21",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_amazon_invoke_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "amazon",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_anthropic_invoke_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "anthropic",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_anthropic_message_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "anthropic_message",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_cohere_single_output_invoke_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "cohere",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_cohere_multi_output_invoke_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "cohere",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
            n_output=2,
        )

    def test_llmobs_meta_invoke_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_proxy(
            ddtrace_global_config,
            "meta",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_amazon_invoke_stream_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_stream_proxy(
            ddtrace_global_config,
            "amazon",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_anthropic_invoke_stream_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_stream_proxy(
            ddtrace_global_config,
            "anthropic",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_anthropic_message_invoke_stream_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_stream_proxy(
            ddtrace_global_config,
            "anthropic_message",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_cohere_single_output_invoke_stream_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_stream_proxy(
            ddtrace_global_config,
            "cohere",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_cohere_multi_output_invoke_stream_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_stream_proxy(
            ddtrace_global_config,
            "cohere",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
            n_output=2,
        )

    def test_llmobs_meta_invoke_stream_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http,
    ):
        self._test_llmobs_invoke_stream_proxy(
            ddtrace_global_config,
            "meta",
            bedrock_client_proxy,
            test_spans,
            mock_invoke_model_http,
        )

    def test_llmobs_error_proxy(
        self,
        ddtrace_global_config,
        bedrock_client_proxy,
        bedrock_llmobs,
        test_spans,
        mock_invoke_model_http_error,
        mock_invoke_model_response_error,
    ):
        import botocore

        with pytest.raises(botocore.exceptions.ClientError):
            # mock out the completions response
            with mock_patch.object(bedrock_client_proxy, "_make_request") as mock_invoke_model_call:
                mock_invoke_model_call.return_value = mock_invoke_model_http_error, mock_invoke_model_response_error
                body, model = json.dumps(_REQUEST_BODIES["meta"]), _MODELS["meta"]
                response = bedrock_client_proxy.invoke_model(body=body, modelId=model)
                json.loads(response.get("body").read())

        if (
            "_llmobs_instrumented_proxy_urls" in ddtrace_global_config
            and ddtrace_global_config["_llmobs_instrumented_proxy_urls"]
        ):
            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 1
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="workflow",
                input_value=mock.ANY,
                output_value=mock.ANY,
                metadata={"temperature": 0.9, "max_tokens": 60},
                tags=BEDROCK_TAGS,
                error={
                    "type": "botocore.exceptions.ClientError",
                    "message": mock.ANY,
                    "stack": mock.ANY,
                },
            )


def test_shadow_tags_invoke_when_llmobs_disabled(tracer):
    """Verify shadow tags are set on Bedrock spans when LLMObs is disabled."""
    from unittest.mock import MagicMock

    from ddtrace.llmobs._integrations.bedrock import BedrockIntegration

    integration = BedrockIntegration(MagicMock())

    # The request the botocore integration records for products.
    request = {
        "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
        "model_id": "anthropic.claude-v2",
        "model_name": "anthropic.claude-v2",
    }

    with tracer.trace("botocore.command") as span:
        integration._set_apm_shadow_tags(span, [], request, response=None, operation="InvokeModel")

    assert span.get_tag("_dd.llmobs.span_kind") == "llm"
    assert span.get_tag("_dd.llmobs.model_name") == "anthropic.claude-v2"
    assert span.get_tag("_dd.llmobs.model_provider") == "bedrock"
    assert span.get_metric("_dd.llmobs.enabled") == 0
    assert span.get_metric("_dd.llmobs.input_tokens") == 20
    assert span.get_metric("_dd.llmobs.output_tokens") == 10
    assert span.get_metric("_dd.llmobs.total_tokens") == 30


@pytest.mark.parametrize(
    "usage,expected",
    [
        ({}, {}),
        ({"cacheDetails": []}, {}),
        (
            {"cacheDetails": [{"ttl": "1h", "inputTokens": 100}]},
            {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0},
        ),
        (
            {"cacheDetails": [{"ttl": "1h", "inputTokens": 100}, {"ttl": "5m", "inputTokens": 20}]},
            {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 20},
        ),
        (
            {"cacheDetails": [{"ttl": "5m", "inputTokens": 20}, {"ttl": "5m", "inputTokens": 5}]},
            {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 25},
        ),
        ({"cacheDetails": [{"ttl": "12h", "inputTokens": 100}]}, {}),
        ({"cacheDetails": [{"ttl": "1h"}, "bad"]}, {}),
    ],
)
def test_get_cache_write_tokens_by_ttl(usage, expected):
    assert get_cache_write_tokens_by_ttl(usage) == expected
