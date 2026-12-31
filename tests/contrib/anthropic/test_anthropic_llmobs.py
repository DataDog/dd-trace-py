import json
from pathlib import Path
from unittest import mock
from unittest.mock import patch

import anthropic as anthropic_module
from anthropic.types import Message
from anthropic.types import MessageDeltaUsage
from anthropic.types import RawMessageDeltaEvent
from anthropic.types import RawMessageStartEvent
from anthropic.types import TextBlock
from anthropic.types import Usage
from anthropic.types.raw_message_delta_event import Delta
import pytest

from ddtrace.contrib.internal.anthropic.patch import patch as patch_anthropic
from ddtrace.contrib.internal.anthropic.patch import unpatch as unpatch_anthropic
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.evp_proxy.constants import DEFAULT_EVP_EVENT_SIZE_LIMIT
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs import _product
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._constants import SUPPORTED_LLMOBS_INTEGRATIONS
from ddtrace.llmobs._integrations.anthropic import _extract_anthropic_image_source
from ddtrace.llmobs._integrations.utils import LLMOBS_IMAGE_INLINE_MAX_BYTES
from ddtrace.llmobs._llmobs import _INTEGRATIONS_W_PROPAGATION_SUPPORT
from ddtrace.llmobs._subscribers import LLMObsLlmSubscriber
from ddtrace.llmobs._subscribers import integration_for
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_model_provider
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import safe_json
from ddtrace.trace import Span
from tests.contrib.anthropic.test_anthropic import ANTHROPIC_VERSION
from tests.contrib.anthropic.test_anthropic import BETA_SKIP_REASON
from tests.contrib.anthropic.utils import MOCK_MESSAGES_CREATE_REQUEST
from tests.contrib.anthropic.utils import httpx
from tests.contrib.anthropic.utils import sampling_kwargs
from tests.contrib.anthropic.utils import tools
from tests.llmobs._utils import DEEP_TOOL_SCHEMA
from tests.llmobs._utils import aiterate_stream
from tests.llmobs._utils import anext_stream
from tests.llmobs._utils import assert_llmobs_span_data
from tests.llmobs._utils import iterate_stream
from tests.llmobs._utils import next_stream
from tests.utils import override_global_config


WEATHER_PROMPT = "What is the weather in San Francisco, CA?"
WEB_SEARCH_PROMPT = "Use web search to find the latest released version of the Python package requests on PyPI."
WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
WEATHER_OUTPUT_MESSAGE_1 = '<thinking>\nThe get_weather tool is directly relevant for answering this \
question about the weather in a specific location. \n\nThe get_weather tool requires a "location" \
parameter. The user has provided the location of "San Francisco, CA" in their question, so we have \
the necessary information to make the API call.\n\nNo other tools are needed to answer this question. \
We can proceed with calling the get_weather tool with the provided location.\n</thinking>'
WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL = [
    {
        "name": "get_weather",
        "arguments": {"location": "San Francisco, CA"},
        "tool_id": "toolu_01DYJo37oETVsCdLTTcCWcdq",
        "type": "tool_use",
    }
]
WEATHER_OUTPUT_MESSAGE_3 = "Based on the result from the get_weather tool, the current weather in San \
Francisco, CA is 73°F."
WEATHER_TOOL_RESULT = [
    {"result": "The weather is 73f", "tool_id": "toolu_01DYJo37oETVsCdLTTcCWcdq", "type": "tool_result"}
]

EXPECTED_TOOL_DEFINITIONS = [
    {
        "name": "get_weather",
        "description": "Get the weather for a specific location",
        "schema": {
            "type": "object",
            "properties": {"location": {"type": "string"}},
        },
    }
]


def _assert_stream_helper_span(test_spans):
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len(spans) == 1
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(spans[0]),
        span_kind="llm",
        model_name="claude-3-opus-20240229",
        model_provider="anthropic",
        output_messages=[
            {
                "content": 'The famous philosophical statement "I think, therefore I am" (originally in',
                "role": "assistant",
            }
        ],
        metrics={"input_tokens": 27, "output_tokens": 15, "total_tokens": 42},
    )


class TestLLMObsAnthropic:
    def test_content_block_stop_without_content_does_not_crash(self):
        """Regression test for beta streaming: content_block_stop can arrive without any content blocks."""
        from ddtrace.contrib.internal.anthropic._streaming import _on_content_block_stop_chunk

        message = {"content": []}
        assert _on_content_block_stop_chunk(chunk=None, message=message) == message

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 37), reason=BETA_SKIP_REASON)
    @pytest.mark.parametrize("consume_stream", [iterate_stream, next_stream])
    def test_beta_server_tool_use_stream(self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream):
        """Regression test for streamed server-side tool usage/results being captured"""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_beta_tools_stream.yaml"):
            stream = llm.beta.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=200,
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=[
                    {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
                    {
                        "name": "get_weather",
                        "description": "Get the weather for a specific location",
                        "input_schema": {
                            "type": "object",
                            "properties": {"location": {"type": "string"}},
                        },
                        "defer_loading": True,
                    },
                ],
                betas=[
                    "context-management-2025-06-27",
                    "context-1m-2025-08-07",
                    "advanced-tool-use-2025-11-20",
                    "interleaved-thinking-2025-05-14",
                ],
                stream=True,
            )
            consume_stream(stream)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-6",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {
                    "content": "Let me search for a weather tool to help answer your question!",
                    "role": "assistant",
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "tool_search_tool_regex",
                            "arguments": {"pattern": "weather"},
                            "tool_id": "srvtoolu_01TbRQZ9sz7wNun27iQQ8zKf",
                            "type": "server_tool_use",
                        }
                    ],
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_results": [
                        {
                            "result": '{"tool_references": [{"tool_name": "get_weather",'
                            ' "type": "tool_reference"}],'
                            ' "type": "tool_search_tool_search_result"}',
                            "tool_id": "srvtoolu_01TbRQZ9sz7wNun27iQQ8zKf",
                            "type": "tool_result",
                        }
                    ],
                },
                {"content": "Found it! Let me get the weather for San Francisco, CA now.", "role": "assistant"},
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {"location": "San Francisco, CA"},
                            "tool_id": "toolu_01SHf2kbTahK9zYYPDyvNp5r",
                            "type": "tool_use",
                        }
                    ],
                },
            ],
            metadata={"max_tokens": 200},
            metrics={
                "input_tokens": 1595,
                "output_tokens": 143,
                "total_tokens": 1738,
                "cache_write_input_tokens": 0,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=[
                {"name": "tool_search_tool_regex", "description": "", "schema": {}},
                {
                    "name": "get_weather",
                    "description": "",
                    "schema": {},
                },
            ],
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 37), reason=BETA_SKIP_REASON)
    def test_beta_server_tool_use_non_stream(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_tools_server_tool_use.yaml"):
            llm.beta.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=200,
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=[
                    {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
                    {
                        "name": "get_weather",
                        "description": "Get the weather for a specific location",
                        "input_schema": {
                            "type": "object",
                            "properties": {"location": {"type": "string"}},
                        },
                        "defer_loading": True,
                    },
                ],
                betas=[
                    "context-management-2025-06-27",
                    "context-1m-2025-08-07",
                    "advanced-tool-use-2025-11-20",
                    "interleaved-thinking-2025-05-14",
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-6",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {
                    "content": "Let me search for a weather tool to help answer your question!",
                    "role": "assistant",
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "tool_search_tool_regex",
                            "arguments": {"pattern": "weather"},
                            "tool_id": "srvtoolu_01YBjcsxNhiKh8MPSRLFpXSk",
                            "type": "server_tool_use",
                        }
                    ],
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_results": [
                        {
                            "result": '{"tool_references": [{"tool_name": "get_weather",'
                            ' "type": "tool_reference"}],'
                            ' "type": "tool_search_tool_search_result"}',
                            "tool_id": "srvtoolu_01YBjcsxNhiKh8MPSRLFpXSk",
                            "type": "tool_result",
                        }
                    ],
                },
                {
                    "content": "I found a weather tool! Let me fetch the current weather for San Francisco, CA.",
                    "role": "assistant",
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {"location": "San Francisco, CA"},
                            "tool_id": "toolu_013vNgEGWuTc17pHztigU6j2",
                            "type": "tool_use",
                        }
                    ],
                },
            ],
            metadata={"max_tokens": 200},
            metrics={
                "input_tokens": 1595,
                "output_tokens": 146,
                "total_tokens": 1741,
                "cache_write_input_tokens": 0,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=[
                {"name": "tool_search_tool_regex", "description": "", "schema": {}},
                {
                    "name": "get_weather",
                    "description": "",
                    "schema": {},
                },
            ],
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 47), reason="Thinking support requires anthropic>=0.47.0")
    @pytest.mark.parametrize("consume_stream", [iterate_stream, next_stream])
    def test_stream_with_thinking(self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream):
        """Ensure thinking blocks are properly captured from streamed responses."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_stream_thinking.yaml"):
            stream = llm.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=16000,
                **sampling_kwargs(1),
                thinking={"type": "enabled", "budget_tokens": 1024},
                messages=[{"role": "user", "content": "What is the best selling book of all time?"}],
                stream=True,
            )
            consume_stream(stream)

            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 1
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="claude-sonnet-4-20250514",
                model_provider="anthropic",
                input_messages=[
                    {"content": "What is the best selling book of all time?", "role": "user"},
                ],
                output_messages=[
                    {
                        "content": "Let me think about the best selling book.",
                        "role": "reasoning",
                    },
                    {
                        "content": "The best-selling book of all time is Don Quixote.",
                        "role": "assistant",
                    },
                ],
                metadata={**sampling_kwargs(1), "max_tokens": 16000.0},
                metrics={"input_tokens": 50, "output_tokens": 200, "total_tokens": 250},
                tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            )

    @patch("anthropic._base_client.SyncAPIClient.post")
    def test_completion_extra_body_temperature(
        self, mock_anthropic_messages_post, anthropic, anthropic_llmobs, test_spans
    ):
        """anthropic>=1.0 sends temperature via extra_body; explicit kwargs win when both are given."""
        mock_anthropic_messages_post.return_value = MOCK_MESSAGES_CREATE_REQUEST
        llm = anthropic.Anthropic(base_url="http://localhost:8000")
        messages = [{"role": "user", "content": "Hello"}]
        llm.messages.create(
            model="claude-3-opus-20240229", max_tokens=15, messages=messages, extra_body={"temperature": 0.8}
        )
        llm.messages.create(
            model="claude-3-opus-20240229",
            max_tokens=15,
            messages=messages,
            extra_body={"temperature": 0.8},
            **sampling_kwargs(0.5),
        )
        llm.messages.create(
            model="claude-3-opus-20240229", max_tokens=15, messages=messages, extra_body={"temperature": 0}
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        assert _get_llmobs_data_metastruct(spans[2])["meta"]["metadata"]["temperature"] == 0
        assert _get_llmobs_data_metastruct(spans[0])["meta"]["metadata"]["temperature"] == 0.8
        expected = sampling_kwargs(0.5).get("temperature", 0.8)
        assert _get_llmobs_data_metastruct(spans[1])["meta"]["metadata"]["temperature"] == expected

    @patch("anthropic._base_client.SyncAPIClient.post")
    def test_completion_proxy(
        self,
        mock_anthropic_messages_post,
        anthropic,
        anthropic_llmobs,
        test_spans,
        request_vcr,
    ):
        llm = anthropic.Anthropic(base_url="http://localhost:4000")
        mock_anthropic_messages_post.return_value = MOCK_MESSAGES_CREATE_REQUEST
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Hello, I am looking for information about some books!"},
                    {"type": "text", "text": "What is the best selling book?"},
                ],
            }
        ]
        llm.messages.create(
            model="claude-3-opus-20240229",
            max_tokens=15,
            system="Respond only in all caps.",
            **sampling_kwargs(0.8),
            messages=messages,
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="workflow",
            input_value=safe_json(
                [
                    {"content": "Respond only in all caps.", "role": "system"},
                    {"content": "Hello, I am looking for information about some books!", "role": "user"},
                    {"content": "What is the best selling book?", "role": "user"},
                ],
                ensure_ascii=False,
            ),
            output_value=safe_json(
                [{"content": 'THE BEST-SELLING BOOK OF ALL TIME IS "DON', "role": "assistant"}], ensure_ascii=False
            ),
            metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
        )

        # span created from request with non-proxy URL should result in an LLM span
        llm = anthropic.Anthropic(base_url="http://localhost:8000")
        llm.messages.create(
            model="claude-3-opus-20240229",
            max_tokens=15,
            system="Respond only in all caps.",
            **sampling_kwargs(0.8),
            messages=messages,
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_span_kind(spans[0]) == "llm"

    @patch("anthropic._base_client.SyncAPIClient.post")
    def test_completion_unknown_provider(self, mock_anthropic_messages_post, anthropic, anthropic_llmobs, test_spans):
        """Ensure model_provider is set to 'unknown' when base_url doesn't match any known provider."""
        mock_anthropic_messages_post.return_value = MOCK_MESSAGES_CREATE_REQUEST
        llm = anthropic.Anthropic(base_url="http://localhost:8000")
        llm.messages.create(model="claude-3-opus-20240229", max_tokens=15, messages=[{"role": "user", "content": "Hi"}])
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_model_provider(spans[0]) == "unknown"

    @patch("anthropic._base_client.SyncAPIClient.post")
    def test_completion_bedrock_provider(self, mock_anthropic_messages_post, anthropic, anthropic_llmobs, test_spans):
        """model_provider resolves to 'amazon' for the Bedrock base_url (AnthropicBedrock)."""
        mock_anthropic_messages_post.return_value = MOCK_MESSAGES_CREATE_REQUEST
        llm = anthropic.Anthropic(base_url="https://bedrock-runtime.us-east-1.amazonaws.com")
        llm.messages.create(model="claude-3-opus-20240229", max_tokens=15, messages=[{"role": "user", "content": "Hi"}])
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_model_provider(spans[0]) == "amazon"

    @patch("anthropic._base_client.SyncAPIClient.post")
    def test_completion_vertex_provider(self, mock_anthropic_messages_post, anthropic, anthropic_llmobs, test_spans):
        """model_provider resolves to 'google' for the Vertex base_url (AnthropicVertex)."""
        mock_anthropic_messages_post.return_value = MOCK_MESSAGES_CREATE_REQUEST
        llm = anthropic.Anthropic(base_url="https://us-central1-aiplatform.googleapis.com/v1")
        llm.messages.create(model="claude-3-opus-20240229", max_tokens=15, messages=[{"role": "user", "content": "Hi"}])
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_model_provider(spans[0]) == "google"

    def test_completion_web_search(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """web_search_count is read from usage.server_tool_use.web_search_requests."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_web_search.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=1024,
                messages=[{"role": "user", "content": WEB_SEARCH_PROMPT}],
                tools=[WEB_SEARCH_TOOL],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        metrics = _get_llmobs_data_metastruct(spans[0])["metrics"]
        assert metrics["web_search_count"] == 1
        # Web fetch has no per-call price, so it is not recorded.
        assert not any("fetch" in key for key in metrics)
        _assert_web_search_messages(spans[0])

    @pytest.mark.parametrize("consume_stream", [iterate_stream, next_stream])
    def test_completion_web_search_stream(self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream):
        """Streamed usage keeps server_tool_use from the final message_delta event."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_web_search_stream.yaml"):
            stream = llm.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=1024,
                messages=[{"role": "user", "content": WEB_SEARCH_PROMPT}],
                tools=[WEB_SEARCH_TOOL],
                stream=True,
            )
            consume_stream(stream)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert _get_llmobs_data_metastruct(spans[0])["metrics"]["web_search_count"] == 1
        _assert_web_search_messages(spans[0])

    def test_completion(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for completion endpoints when configured.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_multi_prompt.yaml"):
            llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                system="Respond only in all caps.",
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Hello, I am looking for information about some books!"},
                            {"type": "text", "text": "What is the best selling book?"},
                        ],
                    }
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[
                {"content": "Respond only in all caps.", "role": "system"},
                {"content": "Hello, I am looking for information about some books!", "role": "user"},
                {"content": "What is the best selling book?", "role": "user"},
            ],
            output_messages=[{"content": 'THE BEST-SELLING BOOK OF ALL TIME IS "DON', "role": "assistant"}],
            metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
            metrics={"input_tokens": 32, "output_tokens": 15, "total_tokens": 47},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
        )

    def test_completion_with_multiple_system_prompts(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for completion endpoints with a list of messages as the system prompt.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_multi_system_prompt.yaml"):
            llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                system=[
                    {
                        "type": "text",
                        "text": "You are an AI assistant tasked with analyzing literary works.",
                    },
                    {"type": "text", "text": "only respond in all caps", "cache_control": {"type": "ephemeral"}},
                ],
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Hello, I am looking for information about some books!"},
                            {"type": "text", "text": "What is the best selling book?"},
                        ],
                    }
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": "You are an AI assistant tasked with analyzing literary works.",
                    "role": "system",
                },
                {"content": "only respond in all caps", "role": "system"},
                {"content": "Hello, I am looking for information about some books!", "role": "user"},
                {"content": "What is the best selling book?", "role": "user"},
            ],
            output_messages=[{"content": "HELLO THERE! ACCORDING TO VARIOUS SOURCES, THE", "role": "assistant"}],
            metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
            metrics={
                "input_tokens": 43,
                "output_tokens": 15,
                "total_tokens": 58,
                "cache_write_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
        )

    def test_error(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an error.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic(api_key="invalid_api_key")
        with request_vcr.use_cassette("anthropic_completion_invalid_api_key.yaml"):
            with pytest.raises(anthropic.AuthenticationError):
                llm.messages.create(
                    model="claude-3-opus-20240229",
                    max_tokens=15,
                    system="Respond only in all caps.",
                    **sampling_kwargs(0.8),
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Hello, I am looking for information about some books!"},
                                {"type": "text", "text": "What is the best selling book?"},
                            ],
                        }
                    ],
                )

                spans = [s for trace in test_spans.pop_traces() for s in trace]
                assert len(spans) == 1
                assert_llmobs_span_data(
                    _get_llmobs_data_metastruct(spans[0]),
                    span_kind="llm",
                    model_name="claude-3-opus-20240229",
                    model_provider="anthropic",
                    input_messages=[
                        {"content": "Respond only in all caps.", "role": "system"},
                        {"content": "Hello, I am looking for information about some books!", "role": "user"},
                        {"content": "What is the best selling book?", "role": "user"},
                    ],
                    output_messages=[{"content": ""}],
                    error={
                        "type": "anthropic.AuthenticationError",
                        "message": spans[0].get_tag("error.message"),
                        "stack": spans[0].get_tag("error.stack"),
                    },
                    metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
                    tags={
                        "ml_app": "<ml-app-name>",
                        "service": "tests.contrib.anthropic",
                        "integration": "anthropic",
                    },
                )

    @pytest.mark.parametrize("consume_stream", [iterate_stream, next_stream])
    def test_stream(self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an stream input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_stream.yaml"):
            stream = llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                            }
                        ],
                    },
                ],
                stream=True,
            )
            consume_stream(stream)

            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 1
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="claude-3-opus-20240229",
                model_provider="anthropic",
                input_messages=[
                    {
                        "content": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                        "role": "user",
                    },
                ],
                output_messages=[
                    {
                        "content": 'The phrase "I think, therefore I am" (originally in Latin as',
                        "role": "assistant",
                    }
                ],
                metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
                metrics={"input_tokens": 27, "output_tokens": 15, "total_tokens": 42},
                tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            )

    @pytest.mark.parametrize("consume_stream", [iterate_stream, next_stream])
    def test_stream_helper(self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an stream input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_stream_helper.yaml"):
            with llm.messages.stream(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                            }
                        ],
                    },
                ],
            ) as stream:
                consume_stream(stream.text_stream)

            message = stream.get_final_message()
            assert message is not None

            message = stream.get_final_text()
            assert message is not None

            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 1
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="claude-3-opus-20240229",
                model_provider="anthropic",
                input_messages=[
                    {
                        "content": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                        "role": "user",
                    },
                ],
                output_messages=[
                    {
                        "content": 'The famous philosophical statement "I think, therefore I am" (originally in',
                        "role": "assistant",
                    }
                ],
                metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
                metrics={"input_tokens": 27, "output_tokens": 15, "total_tokens": 42},
                tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            )

    @pytest.mark.parametrize("final_method", ["get_final_message", "get_final_text"])
    def test_stream_helper_final_method_without_proxy_iteration(
        self, anthropic, anthropic_llmobs, test_spans, request_vcr, final_method
    ):
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_stream_helper.yaml"):
            with llm.messages.stream(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                            }
                        ],
                    },
                ],
            ) as stream:
                result = getattr(stream, final_method)()
                assert result is not None

        _assert_stream_helper_span(test_spans)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("final_method", ["get_final_message", "get_final_text"])
    async def test_async_stream_helper_final_method_without_proxy_iteration(
        self, anthropic, anthropic_llmobs, test_spans, request_vcr, final_method
    ):
        llm = anthropic.AsyncAnthropic()
        with request_vcr.use_cassette("anthropic_completion_stream_helper.yaml"):
            async with llm.messages.stream(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                            }
                        ],
                    },
                ],
            ) as stream:
                result = await getattr(stream, final_method)()
                assert result is not None

        _assert_stream_helper_span(test_spans)

    @pytest.mark.asyncio
    async def test_async_stream_helper_traces_remaining_events_after_partial_proxy_iteration(
        self, anthropic, anthropic_llmobs, test_spans, request_vcr
    ):
        llm = anthropic.AsyncAnthropic()
        with request_vcr.use_cassette("anthropic_completion_stream_helper.yaml"):
            async with llm.messages.stream(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Can you explain what Descartes meant by 'I think, therefore I am'?",
                            }
                        ],
                    },
                ],
            ) as stream:
                first_event = await stream.__anext__()
                assert first_event is not None
                message = await stream.get_final_message()
                assert message is not None

        _assert_stream_helper_span(test_spans)

    def test_image(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an image input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_create_image.yaml"):
            llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Hello, what do you see in the following image?",
                            },
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": Path(__file__).parent.joinpath("images/bits.png"),
                                },
                            },
                        ],
                    },
                ],
            )

            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 1
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="claude-3-opus-20240229",
                model_provider="anthropic",
                input_messages=[
                    {"content": "Hello, what do you see in the following image?", "role": "user"},
                    {"content": "([IMAGE DETECTED])", "role": "user"},
                ],
                output_messages=[
                    {
                        "content": 'The image shows the logo for a company or product called "Datadog',
                        "role": "assistant",
                    }
                ],
                metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
                metrics={"input_tokens": 246, "output_tokens": 15, "total_tokens": 261},
                tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            )

    def test_image_base64_captured_as_image_parts(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """An inline base64 image source is captured as image_parts, with no '([IMAGE DETECTED])' marker."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_create_image.yaml"):
            llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                **sampling_kwargs(0.8),
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Hello, what do you see in the following image?"},
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
                            },
                        ],
                    },
                ],
            )
            spans = [s for trace in test_spans.pop_traces() for s in trace]
            assert len(spans) == 1
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(spans[0]),
                span_kind="llm",
                model_name="claude-3-opus-20240229",
                model_provider="anthropic",
                input_messages=[
                    {"content": "Hello, what do you see in the following image?", "role": "user"},
                    {
                        "content": "",
                        "role": "user",
                        "image_parts": [{"mime_type": "image/png", "content": "iVBORw0KGgo="}],
                    },
                ],
                output_messages=[
                    {
                        "content": 'The image shows the logo for a company or product called "Datadog',
                        "role": "assistant",
                    }
                ],
                metadata={**sampling_kwargs(0.8), "max_tokens": 15.0},
                metrics={"input_tokens": 246, "output_tokens": 15, "total_tokens": 261},
                tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            )

    def test_extract_anthropic_image_source_unit(self):
        """Only inline base64 str/bytes sources yield (data, mime); Path/URL/non-inline sources return None."""
        b64_block = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
        assert _extract_anthropic_image_source(b64_block) == ("iVBORw0KGgo=", "image/png")
        # Raw bytes are returned unencoded so the caller's guard can size them before encoding.
        bytes_block = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b"\x89PNG"}}
        assert _extract_anthropic_image_source(bytes_block) == (b"\x89PNG", "image/png")
        # Non-inline data (a file Path) is not read -> None (falls back to the marker).
        path_block = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": Path("x.png")}}
        assert _extract_anthropic_image_source(path_block) is None
        # A URL image source is not fetched -> None.
        url_block = {"type": "image", "source": {"type": "url", "url": "https://example.com/x.png"}}
        assert _extract_anthropic_image_source(url_block) is None
        # Missing data -> None.
        no_data = {"type": "image", "source": {"type": "base64", "media_type": "image/png"}}
        assert _extract_anthropic_image_source(no_data) is None
        # Missing media_type -> None (images have no sensible default mime, unlike audio).
        no_mime = {"type": "image", "source": {"type": "base64", "data": "iVBORw0KGgo="}}
        assert _extract_anthropic_image_source(no_mime) is None
        # Unrenderable mime -> None here rather than at the guard, so the caller cannot mislabel it as
        # oversized. Anthropic's media_type Literal only permits the four renderable types anyway.
        html = {"type": "image", "source": {"type": "base64", "media_type": "text/html", "data": "PHNjcmlwdD4="}}
        assert _extract_anthropic_image_source(html) is None
        # Non-ASCII str is not base64. Sizing it by len() would undercount its UTF-8 wire cost 4x and
        # sneak a 16 MiB payload past a 4 MiB guard, so it must not reach the guard at all.
        non_ascii = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "\U0001f600" * 4}}
        assert _extract_anthropic_image_source(non_ascii) is None
        # Extract-only: the caller applies the size guard, so an oversized inline image still extracts.
        big = "A" * (LLMOBS_IMAGE_INLINE_MAX_BYTES + 1)
        oversized = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big}}
        assert _extract_anthropic_image_source(oversized) == (big, "image/png")

    @pytest.mark.parametrize(
        "source,expected_content",
        [
            # Not inline bytes, so not fetched -- each falls back to the pre-existing generic marker.
            ({"type": "base64", "media_type": "image/png", "data": Path("x.png")}, "([IMAGE DETECTED])"),
            ({"type": "url", "url": "https://example.com/x.png"}, "([IMAGE DETECTED])"),
            ({"type": "file", "file_id": "file_abc"}, "([IMAGE DETECTED])"),
            # Inline but unrenderable mime -> the extractor rejects it, so the guard never runs.
            ({"type": "base64", "media_type": "text/html", "data": "PHNjcmlwdD4="}, "([IMAGE DETECTED])"),
        ],
    )
    def test_extract_input_message_uncaptured_image_sources(self, source, expected_content):
        """Sources we don't inline leave a text marker and no image_parts."""
        from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

        integration = AnthropicIntegration(mock.MagicMock())
        msgs = integration._extract_input_message([{"role": "user", "content": [{"type": "image", "source": source}]}])
        assert msgs[0]["content"] == expected_content
        assert "image_parts" not in msgs[0]

    def test_extract_input_message_captures_inline_image(self):
        """A captured image rides its own message as image_parts with empty text, and sibling blocks are
        untouched -- including a second image in the same content list.
        """
        from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

        integration = AnthropicIntegration(mock.MagicMock())
        png = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
        jpeg = {"type": "base64", "media_type": "image/jpeg", "data": "QUJDRA=="}
        msgs = integration._extract_input_message(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "compare these"},
                        {"type": "image", "source": png},
                        {"type": "image", "source": jpeg},
                        {"type": "text", "text": "which is sharper?"},
                    ],
                }
            ]
        )
        assert [m["content"] for m in msgs] == ["compare these", "", "", "which is sharper?"]
        assert msgs[1]["image_parts"] == [{"mime_type": "image/png", "content": "iVBORw0KGgo="}]
        assert msgs[2]["image_parts"] == [{"mime_type": "image/jpeg", "content": "QUJDRA=="}]

    def test_extract_input_message_oversized_image_preserves_sibling_text(self):
        """Regression: an oversized inline image becomes a marker while the surrounding text survives, so
        the event stays small enough that the writer never blanks the span's input+output.
        """
        from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

        integration = AnthropicIntegration(mock.MagicMock())
        oversized = {"type": "base64", "media_type": "image/png", "data": "A" * (5 * 1024 * 1024)}
        msgs = integration._extract_input_message(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is in this image?"},
                        {"type": "image", "source": oversized},
                    ],
                }
            ]
        )
        assert [m["content"] for m in msgs] == [
            "what is in this image?",
            "[image omitted: too large]",
        ]
        assert all("image_parts" not in m for m in msgs)
        assert len(json.dumps(msgs)) < DEFAULT_EVP_EVENT_SIZE_LIMIT

    def test_extract_input_message_cumulative_images_known_gap(self):
        """KNOWN GAP: the guard is per-image, so images that each fit are all captured even when their sum
        blows the per-event limit -- and the writer then drops the whole span I/O. Asserts the oversize
        consequence, so adding a shared budget flips this test. See MLOB-6408 follow-ups.
        """
        from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

        integration = AnthropicIntegration(mock.MagicMock())
        just_under_cap = "A" * (LLMOBS_IMAGE_INLINE_MAX_BYTES - 1)
        msgs = integration._extract_input_message(
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/png", "data": just_under_cap},
                        }
                    ],
                }
            ]
            * 2
        )
        assert [len(m.get("image_parts", [])) for m in msgs] == [1, 1]
        assert len(json.dumps(msgs)) > DEFAULT_EVP_EVENT_SIZE_LIMIT

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 27), reason="Anthropic Tools not available until 0.27.0, skipping.")
    def test_tools_sync(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an stream input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """

        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_tools.yaml"):
            message = llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=200,
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=tools,
            )
            assert message is not None

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {
                    "content": WEATHER_OUTPUT_MESSAGE_1,
                    "role": "assistant",
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL,
                },
            ],
            metadata={"max_tokens": 200.0},
            metrics={"input_tokens": 599, "output_tokens": 152, "total_tokens": 751},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

        tool = next(c for c in message.content if c.type == "tool_use")
        with request_vcr.use_cassette("anthropic_completion_tools_call_with_tool_result.yaml"):
            if message.stop_reason == "tool_use":
                response = llm.messages.create(
                    model="claude-3-opus-20240229",
                    max_tokens=500,
                    messages=[
                        {"role": "user", "content": WEATHER_PROMPT},
                        {"role": "assistant", "content": message.content},
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tool.id,
                                    "content": [{"type": "text", "text": "The weather is 73f"}],
                                }
                            ],
                        },
                    ],
                    tools=tools,
                )
                assert response is not None

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[
                {"content": WEATHER_PROMPT, "role": "user"},
                {
                    "content": WEATHER_OUTPUT_MESSAGE_1,
                    "role": "assistant",
                },
                {"content": "", "role": "assistant", "tool_calls": WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL},
                {
                    "content": "",
                    "role": "user",
                    "tool_results": WEATHER_TOOL_RESULT,
                },
            ],
            output_messages=[
                {
                    "content": WEATHER_OUTPUT_MESSAGE_3,
                    "role": "assistant",
                }
            ],
            metadata={"max_tokens": 500.0},
            metrics={"input_tokens": 768, "output_tokens": 29, "total_tokens": 797},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

    @pytest.mark.asyncio
    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 27), reason="Anthropic Tools not available until 0.27.0, skipping.")
    async def test_tools_async(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an stream input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """

        llm = anthropic.AsyncAnthropic()
        with request_vcr.use_cassette("anthropic_completion_tools.yaml"):
            message = await llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=200,
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=tools,
            )
            assert message is not None

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {
                    "content": WEATHER_OUTPUT_MESSAGE_1,
                    "role": "assistant",
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL,
                },
            ],
            metadata={"max_tokens": 200.0},
            metrics={"input_tokens": 599, "output_tokens": 152, "total_tokens": 751},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

        tool = next(c for c in message.content if c.type == "tool_use")
        with request_vcr.use_cassette("anthropic_completion_tools_call_with_tool_result.yaml"):
            if message.stop_reason == "tool_use":
                response = await llm.messages.create(
                    model="claude-3-opus-20240229",
                    max_tokens=500,
                    messages=[
                        {"role": "user", "content": WEATHER_PROMPT},
                        {"role": "assistant", "content": message.content},
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tool.id,
                                    "content": [{"type": "text", "text": "The weather is 73f"}],
                                }
                            ],
                        },
                    ],
                    tools=tools,
                )
                assert response is not None

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[
                {"content": WEATHER_PROMPT, "role": "user"},
                {
                    "content": WEATHER_OUTPUT_MESSAGE_1,
                    "role": "assistant",
                },
                {"content": "", "role": "assistant", "tool_calls": WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL},
                {"content": "", "role": "user", "tool_results": WEATHER_TOOL_RESULT},
            ],
            output_messages=[
                {
                    "content": WEATHER_OUTPUT_MESSAGE_3,
                    "role": "assistant",
                }
            ],
            metadata={"max_tokens": 500.0},
            metrics={"input_tokens": 768, "output_tokens": 29, "total_tokens": 797},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 27), reason="Anthropic Tools not available until 0.27.0, skipping.")
    @pytest.mark.parametrize("consume_stream", [iterate_stream, next_stream])
    def test_tools_sync_stream(self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an stream input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_tools_stream.yaml"):
            stream = llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=200,
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=tools,
                stream=True,
            )
            consume_stream(stream)

        message = [
            # this message output differs from the other weather outputs since it was produced from a different
            # streamed response.
            {
                "text": "<thinking>\nThe get_weather tool is relevant for answering this question as it provides "
                + "weather information for a specified location.\n\nThe tool has one required parameter:\n- location "
                + '(string): The user has provided the location as "San Francisco, CA".\n\nNo other tools are needed as'
                + " the location is fully specified. We can proceed with calling the get_weather tool.\n</thinking>",
                "type": "text",
            },
            {
                "name": "get_weather",
                "input": {"location": "San Francisco, CA"},
                "id": "toolu_01DYJo37oETVsCdLTTcCWcdq",
                "type": "tool_use",
            },
        ]

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {"content": message[0]["text"], "role": "assistant"},
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {"location": "San Francisco, CA"},
                            "tool_id": "toolu_01DYJo37oETVsCdLTTcCWcdq",
                            "type": "tool_use",
                        }
                    ],
                },
            ],
            metadata={"max_tokens": 200.0},
            metrics={"input_tokens": 599, "output_tokens": 135, "total_tokens": 734},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

        with request_vcr.use_cassette("anthropic_completion_tools_call_with_tool_result_stream.yaml"):
            response = llm.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=500,
                messages=[
                    {"role": "user", "content": WEATHER_PROMPT},
                    {"role": "assistant", "content": message},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_01DYJo37oETVsCdLTTcCWcdq",
                                "content": [{"type": "text", "text": "The weather is 73f"}],
                            }
                        ],
                    },
                ],
                tools=tools,
                stream=True,
            )
            for _ in response:
                pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[
                {"content": WEATHER_PROMPT, "role": "user"},
                {"content": message[0]["text"], "role": "assistant"},
                {"content": "", "role": "assistant", "tool_calls": WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL},
                {"content": "", "role": "user", "tool_results": WEATHER_TOOL_RESULT},
            ],
            output_messages=[
                {
                    "content": "\n\n" + WEATHER_OUTPUT_MESSAGE_3[:-1] + " (23°C).",
                    "role": "assistant",
                }
            ],
            metadata={"max_tokens": 500.0},
            metrics={"input_tokens": 762, "output_tokens": 33, "total_tokens": 795},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

    @pytest.mark.asyncio
    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 27), reason="Anthropic Tools not available until 0.27.0, skipping.")
    @pytest.mark.parametrize("consume_stream", [aiterate_stream, anext_stream])
    async def test_tools_async_stream_helper(
        self, anthropic, anthropic_llmobs, test_spans, request_vcr, consume_stream
    ):
        """Ensure llmobs records are emitted for completion endpoints when configured and there is an stream input.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        llm = anthropic.AsyncAnthropic()
        with request_vcr.use_cassette("anthropic_completion_tools_stream_helper.yaml"):
            async with llm.messages.stream(
                model="claude-3-opus-20240229",
                max_tokens=200,
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=tools,
            ) as stream:
                await consume_stream(stream.text_stream)

            message = await stream.get_final_message()
            assert message is not None

            raw_message = await stream.get_final_text()
            assert raw_message is not None

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {"content": message.content[0].text, "role": "assistant"},
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {"location": "San Francisco, CA"},
                            "tool_id": "toolu_01DYJo37oETVsCdLTTcCWcdq",
                            "type": "tool_use",
                        }
                    ],
                },
            ],
            metadata={"max_tokens": 200.0},
            metrics={"input_tokens": 599, "output_tokens": 146, "total_tokens": 745},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

        with request_vcr.use_cassette("anthropic_completion_tools_call_with_tool_result_stream_helper.yaml"):
            async with llm.messages.stream(
                model="claude-3-opus-20240229",
                max_tokens=500,
                messages=[
                    {"role": "user", "content": WEATHER_PROMPT},
                    {"role": "assistant", "content": message.content},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_01DYJo37oETVsCdLTTcCWcdq",
                                "content": [{"type": "text", "text": "The weather is 73f"}],
                            }
                        ],
                    },
                ],
                tools=tools,
            ) as stream:
                await consume_stream(stream.text_stream)

            message_2 = await stream.get_final_message()
            assert message_2 is not None

            raw_message = await stream.get_final_text()
            assert raw_message is not None

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[
                {"content": WEATHER_PROMPT, "role": "user"},
                {"content": message.content[0].text, "role": "assistant"},
                {"content": "", "role": "assistant", "tool_calls": WEATHER_OUTPUT_MESSAGE_2_TOOL_CALL},
                {"content": "", "role": "user", "tool_results": WEATHER_TOOL_RESULT},
            ],
            output_messages=[
                {
                    "content": "\n\nThe current weather in San Francisco, CA is 73°F.",
                    "role": "assistant",
                }
            ],
            metadata={"max_tokens": 500.0},
            metrics={"input_tokens": 762, "output_tokens": 18, "total_tokens": 780},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

    def test_completion_prompt_caching(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        llm = anthropic.Anthropic()
        """Test that prompt caching metrics are properly captured for both cache creation and cache read."""
        large_system_prompt = [
            {
                "type": "text",
                "text": "Hardware engineering best practices guide: " + "farewell " * 1024,
                "cache_control": {"type": "ephemeral"},
            },
        ]
        inference_args = {
            "model": "claude-sonnet-4-20250514",
            "max_tokens": 100,
            "system": large_system_prompt,
            **sampling_kwargs(0.1),
            "extra_headers": {"anthropic-beta": "prompt-caching-2024-07-31"},
        }
        with request_vcr.use_cassette("anthropic_completion_cache_write.yaml"):
            llm.messages.create(
                **inference_args,
                messages=[{"role": "user", "content": "What are the key principles for designing scalable systems?"}],
            )
        with request_vcr.use_cassette("anthropic_completion_cache_read.yaml"):
            llm.messages.create(**inference_args, messages=[{"role": "user", "content": "What is a system"}])
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": large_system_prompt[0]["text"],
                    "role": "system",
                },
                {
                    "content": "What are the key principles for designing scalable systems?",
                    "role": "user",
                },
            ],
            output_messages=[{"content": mock.ANY, "role": "assistant"}],
            metadata={
                **sampling_kwargs(0.1),
                "max_tokens": 100.0,
            },
            metrics={
                "input_tokens": 2073,
                "output_tokens": 100,
                "total_tokens": 2173,
                "cache_write_input_tokens": 2055,
                "cache_read_input_tokens": 0,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 2055,
            },
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.anthropic",
                "integration": "anthropic",
            },
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": large_system_prompt[0]["text"],
                    "role": "system",
                },
                {
                    "content": "What is a system",
                    "role": "user",
                },
            ],
            output_messages=[{"content": mock.ANY, "role": "assistant"}],
            metadata={
                **sampling_kwargs(0.1),
                "max_tokens": 100.0,
            },
            metrics={
                "input_tokens": 2066,
                "output_tokens": 100,
                "total_tokens": 2166,
                "cache_write_input_tokens": 0,
                "cache_read_input_tokens": 2055,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 0,
            },
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.anthropic",
                "integration": "anthropic",
            },
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 66), reason="1h cache TTL not available until 0.66.0, skipping.")
    def test_completion_prompt_caching_1h_ttl(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Test that prompt caching metrics with 1h TTL are properly captured."""
        llm = anthropic.Anthropic()
        large_system_prompt = [
            {
                "type": "text",
                "text": "Hardware engineering best practices guide: " + "farewell " * 1024,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            },
        ]
        with request_vcr.use_cassette("anthropic_completion_cache_write_1h_ttl.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=100,
                system=large_system_prompt,
                **sampling_kwargs(0.1),
                messages=[{"role": "user", "content": "What are the key principles for designing scalable systems?"}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": large_system_prompt[0]["text"],
                    "role": "system",
                },
                {
                    "content": "What are the key principles for designing scalable systems?",
                    "role": "user",
                },
            ],
            output_messages=[{"content": mock.ANY, "role": "assistant"}],
            metadata={
                **sampling_kwargs(0.1),
                "max_tokens": 100.0,
            },
            metrics={
                "input_tokens": 2073,
                "output_tokens": 100,
                "total_tokens": 2173,
                "cache_write_input_tokens": 2056,
                "cache_read_input_tokens": 0,
                "ephemeral_1h_input_tokens": 2056,
                "ephemeral_5m_input_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
        )

    def test_completion_stream_prompt_caching(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Test that prompt caching metrics are properly captured for streamed completions."""
        large_system_prompt = [
            {
                "type": "text",
                "text": "Software engineering best practices guide: " + "goodbye " * 1024,
                "cache_control": {"type": "ephemeral"},
            },
        ]
        inference_args = {
            "model": "claude-sonnet-4-20250514",
            "max_tokens": 100,
            "system": large_system_prompt,
            **sampling_kwargs(0.1),
            "extra_headers": {"anthropic-beta": "prompt-caching-2024-07-31"},
            "stream": True,
        }
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_stream_cache_write.yaml"):
            stream1 = llm.messages.create(
                **inference_args,
                messages=[{"role": "user", "content": "What are the key principles for designing scalable systems?"}],
            )
            for _ in stream1:
                pass
        with request_vcr.use_cassette("anthropic_completion_stream_cache_read.yaml"):
            stream2 = llm.messages.create(**inference_args, messages=[{"role": "user", "content": "What is a system"}])
            for _ in stream2:
                pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": large_system_prompt[0]["text"],
                    "role": "system",
                },
                {
                    "content": "What are the key principles for designing scalable systems?",
                    "role": "user",
                },
            ],
            output_messages=[{"content": mock.ANY, "role": "assistant"}],
            metadata={
                **sampling_kwargs(0.1),
                "max_tokens": 100.0,
            },
            metrics={
                "input_tokens": 1049,
                "output_tokens": 100,
                "total_tokens": 1149,
                "cache_write_input_tokens": 1031,
                "cache_read_input_tokens": 0,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 1031,
            },
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.anthropic",
                "integration": "anthropic",
            },
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": large_system_prompt[0]["text"],
                    "role": "system",
                },
                {
                    "content": "What is a system",
                    "role": "user",
                },
            ],
            output_messages=[{"content": mock.ANY, "role": "assistant"}],
            metadata={
                **sampling_kwargs(0.1),
                "max_tokens": 100.0,
            },
            metrics={
                "input_tokens": 1042,
                "output_tokens": 100,
                "total_tokens": 1142,
                "cache_write_input_tokens": 0,
                "cache_read_input_tokens": 1031,
                "ephemeral_1h_input_tokens": 0,
                "ephemeral_5m_input_tokens": 0,
            },
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.anthropic",
                "integration": "anthropic",
            },
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 66), reason="1h cache TTL not available until 0.66.0, skipping.")
    def test_completion_stream_prompt_caching_1h_ttl(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Test that the 1h TTL cache write breakdown, sent only in message_start, is kept for streamed completions."""
        llm = anthropic.Anthropic()
        large_system_prompt = [
            {
                "type": "text",
                "text": "Network engineering best practices guide: "
                + "Design every service so that it can fail safely. " * 300,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            },
        ]
        with request_vcr.use_cassette("anthropic_completion_stream_cache_write_1h_ttl.yaml"):
            stream = llm.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=100,
                system=large_system_prompt,
                **sampling_kwargs(0.1),
                messages=[{"role": "user", "content": "What are the key principles for designing scalable systems?"}],
                stream=True,
            )
            for _ in stream:
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-6",
            model_provider="anthropic",
            input_messages=[
                {
                    "content": large_system_prompt[0]["text"],
                    "role": "system",
                },
                {
                    "content": "What are the key principles for designing scalable systems?",
                    "role": "user",
                },
            ],
            output_messages=[{"content": mock.ANY, "role": "assistant"}],
            metadata={
                **sampling_kwargs(0.1),
                "max_tokens": 100.0,
            },
            metrics={
                "input_tokens": 3026,
                "output_tokens": 100,
                "total_tokens": 3126,
                "cache_write_input_tokens": 3009,
                "cache_read_input_tokens": 0,
                "ephemeral_1h_input_tokens": 3009,
                "ephemeral_5m_input_tokens": 0,
            },
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.anthropic",
                "integration": "anthropic",
            },
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 37), reason=BETA_SKIP_REASON)
    def test_beta_completion(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Ensure llmobs records are emitted for beta completion endpoints."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion.yaml"):
            response = llm.beta.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                messages=[{"role": "user", "content": "What does Nietzsche mean by 'God is dead'?"}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-3-opus-20240229",
            model_provider="anthropic",
            input_messages=[{"content": "What does Nietzsche mean by 'God is dead'?", "role": "user"}],
            output_messages=[{"content": response.content[0].text, "role": "assistant"}],
            metadata={"max_tokens": 15.0},
            metrics={
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.input_tokens + response.usage.output_tokens,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 47), reason="Thinking support requires anthropic>=0.47.0")
    def test_completion_with_thinking(
        self,
        anthropic,
        anthropic_llmobs,
        test_spans,
        request_vcr,
    ):
        """Ensure extended thinking content blocks are captured as reasoning messages."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_thinking.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=16000,
                **sampling_kwargs(1),
                thinking={"type": "enabled", "budget_tokens": 1024},
                messages=[{"role": "user", "content": "What is the best selling book of all time?"}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[{"content": "What is the best selling book of all time?", "role": "user"}],
            output_messages=[
                {
                    "content": "Let me think about the best selling book of all time.",
                    "role": "reasoning",
                },
                {"content": 'THE BEST-SELLING BOOK OF ALL TIME IS "DON QUIXOTE"', "role": "assistant"},
            ],
            metadata={**sampling_kwargs(1), "max_tokens": 16000.0},
            metrics={"input_tokens": 50, "output_tokens": 200, "total_tokens": 250},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 47), reason="Thinking support requires anthropic>=0.47.0")
    def test_completion_with_thinking_and_tools(
        self,
        anthropic,
        anthropic_llmobs,
        test_spans,
        request_vcr,
    ):
        """Ensure extended thinking + tool_use content blocks are both captured correctly."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_thinking_tools.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=16000,
                **sampling_kwargs(1),
                thinking={"type": "enabled", "budget_tokens": 1024},
                messages=[{"role": "user", "content": WEATHER_PROMPT}],
                tools=tools,
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[{"content": WEATHER_PROMPT, "role": "user"}],
            output_messages=[
                {
                    "content": "I need to use the get_weather tool to answer this question.",
                    "role": "reasoning",
                },
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {"location": "San Francisco, CA"},
                            "tool_id": "toolu_thinking_001",
                            "type": "tool_use",
                        }
                    ],
                },
            ],
            metadata={"max_tokens": 16000.0, **sampling_kwargs(1)},
            metrics={"input_tokens": 100, "output_tokens": 150, "total_tokens": 250},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

    @pytest.mark.skipif(ANTHROPIC_VERSION < (0, 47), reason="Thinking support requires anthropic>=0.47.0")
    def test_thinking_in_input_messages(
        self,
        anthropic,
        anthropic_llmobs,
        test_spans,
        request_vcr,
    ):
        """Ensure thinking blocks in assistant input messages (tool use continuations) are captured."""
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_thinking_tool_result.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-20250514",
                max_tokens=16000,
                **sampling_kwargs(1),
                thinking={"type": "enabled", "budget_tokens": 1024},
                messages=[
                    {"role": "user", "content": WEATHER_PROMPT},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "I need to check the weather.", "signature": "sig_abc"},
                            {
                                "type": "tool_use",
                                "id": "toolu_thinking_001",
                                "name": "get_weather",
                                "input": {"location": "San Francisco, CA"},
                            },
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_thinking_001",
                                "content": [{"type": "text", "text": "The weather is 73f"}],
                            }
                        ],
                    },
                ],
                tools=tools,
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            model_name="claude-sonnet-4-20250514",
            model_provider="anthropic",
            input_messages=[
                {"content": WEATHER_PROMPT, "role": "user"},
                {"content": "I need to check the weather.", "role": "reasoning"},
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {"location": "San Francisco, CA"},
                            "tool_id": "toolu_thinking_001",
                            "type": "tool_use",
                        }
                    ],
                },
                {
                    "content": "",
                    "role": "user",
                    "tool_results": [
                        {
                            "result": "The weather is 73f",
                            "tool_id": "toolu_thinking_001",
                            "type": "tool_result",
                        }
                    ],
                },
            ],
            output_messages=[
                {
                    "content": "The weather in San Francisco, CA is currently 73\u00b0F.",
                    "role": "assistant",
                },
            ],
            metadata={"max_tokens": 16000.0, **sampling_kwargs(1)},
            metrics={"input_tokens": 200, "output_tokens": 30, "total_tokens": 230},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.anthropic", "integration": "anthropic"},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
        )

    def test_deferred_tool_schema_stripped_in_span(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Regression test: deferred tools (defer_loading=True) should have description and schema
        stripped from LLMObs spans to avoid inflating payload size. Non-deferred tools keep their
        full definitions.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_tools_deferred.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=200,
                messages=[{"role": "user", "content": "What is the weather in San Francisco, CA?"}],
                tools=[
                    {
                        "name": "get_weather",
                        "description": "Get the weather for a specific location",
                        "input_schema": {
                            "type": "object",
                            "properties": {"location": {"type": "string"}},
                        },
                    },
                    {
                        "name": "search_logs",
                        "description": "Search Datadog logs",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                        "defer_loading": True,
                    },
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            tool_definitions=[
                {
                    "name": "get_weather",
                    "description": "Get the weather for a specific location",
                    "schema": {"type": "object", "properties": {"location": {"type": "string"}}},
                },
                {
                    "name": "search_logs",
                    "description": "",
                    "schema": {},
                },
            ],
        )

    def test_tool_with_deep_schema_has_schema_stringified(self, anthropic, anthropic_llmobs, test_spans, request_vcr):
        """Tool schemas that exceed the maximum nested depth are stringified at the point where
        they exceed the limit, preserving all data as a JSON string while keeping shallower
        structure intact. Tools with shallow schemas are unaffected.
        """
        llm = anthropic.Anthropic()
        with request_vcr.use_cassette("anthropic_completion_tools_deep_schema.yaml"):
            llm.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=200,
                messages=[{"role": "user", "content": "What is the weather in San Francisco, CA?"}],
                tools=[
                    {
                        "name": "get_weather",
                        "description": "Get the weather for a specific location",
                        "input_schema": {
                            "type": "object",
                            "properties": {"location": {"type": "string"}},
                        },
                    },
                    {
                        "name": "deep_tool",
                        "description": "A tool with a deeply nested schema",
                        "input_schema": DEEP_TOOL_SCHEMA,
                    },
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            tool_definitions=[
                {
                    "name": "get_weather",
                    "description": "Get the weather for a specific location",
                    "schema": {"type": "object", "properties": {"location": {"type": "string"}}},
                },
                {
                    "name": "deep_tool",
                    "description": "A tool with a deeply nested schema",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "l1": {
                                "type": "object",
                                "properties": {
                                    "l2": {
                                        "type": "object",
                                        "properties": {
                                            "l3": {
                                                "type": "object",
                                                "properties": {
                                                    "l4": {
                                                        "type": "object",
                                                        "properties": (
                                                            '{"l5": {"properties": {"l6": {"properties":'
                                                            ' {"l7": {"type": "string"}}, "type": "object"}},'
                                                            ' "type": "object"}}'
                                                        ),
                                                    }
                                                },
                                            }
                                        },
                                    }
                                },
                            }
                        },
                    },
                },
            ],
        )


def test_shadow_tags_chat_when_llmobs_disabled(tracer):
    """Verify shadow tags are set on Anthropic spans when LLMObs is disabled."""
    from unittest.mock import MagicMock

    from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

    integration = AnthropicIntegration(MagicMock())

    response = MagicMock()
    response.usage.input_tokens = 12
    response.usage.output_tokens = 8
    response.usage.cache_creation_input_tokens = None
    response.usage.cache_read_input_tokens = None
    response.usage.server_tool_use = None

    with tracer.trace("anthropic.request") as span:
        span._set_ctx_item(REQUEST_BASE_URL, "https://api.anthropic.com")
        span._set_attribute("anthropic.request.model", "claude-3-sonnet")
        integration._set_apm_shadow_tags(span, [], {}, response=response)

    assert span.get_tag("_dd.llmobs.span_kind") == "llm"
    assert span.get_tag("_dd.llmobs.model_name") == "claude-3-sonnet"
    assert span.get_tag("_dd.llmobs.model_provider") == "anthropic"
    assert span.get_metric("_dd.llmobs.enabled") == 0
    assert span.get_metric("_dd.llmobs.input_tokens") == 12
    assert span.get_metric("_dd.llmobs.output_tokens") == 8


def test_shadow_tags_chat_with_cache_tokens(tracer):
    """Verify cache-token shadow metrics propagate from Anthropic usage to APM span."""
    from unittest.mock import MagicMock

    from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

    integration = AnthropicIntegration(MagicMock())

    response = MagicMock()
    response.usage.input_tokens = 12
    response.usage.output_tokens = 8
    response.usage.cache_creation_input_tokens = 5
    response.usage.cache_read_input_tokens = 3
    response.usage.cache_creation = None
    response.usage.server_tool_use = None

    with tracer.trace("anthropic.request") as span:
        span._set_ctx_item(REQUEST_BASE_URL, "https://api.anthropic.com")
        span._set_attribute("anthropic.request.model", "claude-3-sonnet")
        integration._set_apm_shadow_tags(span, [], {}, response=response)

    assert span.get_metric("_dd.llmobs.cache_read_input_tokens") == 3
    assert span.get_metric("_dd.llmobs.cache_write_input_tokens") == 5


def test_stream_server_tool_cache_writes_count_as_5m_ttl(tracer):
    """Cache writes added after message_start (server tool results) count as 5m TTL writes.

    The TTL breakdown is sent only in message_start, while the cumulative total in message_delta also counts
    the server tool result writes, which the API always makes with the 5m TTL.
    """
    from unittest.mock import MagicMock

    from ddtrace.contrib.internal.anthropic._streaming import _construct_message
    from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

    chunks = [
        {
            "type": "message_start",
            "message": {
                "role": "assistant",
                "content": [],
                "usage": {
                    "input_tokens": 17,
                    "output_tokens": 1,
                    "cache_creation_input_tokens": 3000,
                    "cache_read_input_tokens": 0,
                    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 3000},
                },
            },
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {
                "input_tokens": 40,
                "output_tokens": 200,
                "cache_creation_input_tokens": 4200,
                "cache_read_input_tokens": 3000,
                "server_tool_use": {"web_search_requests": 1},
            },
        },
    ]
    message = _construct_message(chunks)
    integration = AnthropicIntegration(MagicMock())
    with tracer.trace("anthropic.request") as span:
        metrics = integration._extract_usage(span, message["usage"])

    assert metrics["cache_write_input_tokens"] == 4200
    assert metrics["ephemeral_1h_input_tokens"] == 3000
    assert metrics["ephemeral_5m_input_tokens"] == 1200


def _assert_web_search_messages(span):
    """The server-side search is recorded as a tool call and a result carrying its sources."""
    messages = _get_llmobs_data_metastruct(span)["meta"]["output"]["messages"]
    tool_call = messages[0]["tool_calls"][0]
    assert tool_call["name"] == "web_search"
    assert tool_call["type"] == "server_tool_use"
    assert tool_call["arguments"]["query"]
    tool_result = messages[1]["tool_results"][0]
    assert tool_result["tool_id"] == tool_call["tool_id"]
    sources = json.loads(tool_result["result"])["sources"]
    assert sources
    assert all(set(source) <= {"url", "title"} and source["url"] for source in sources)


@pytest.mark.parametrize(
    "base_url,expected",
    [
        ("https://api.anthropic.com", "anthropic"),
        ("https://bedrock-runtime.us-east-1.amazonaws.com", "amazon"),
        ("https://us-central1-aiplatform.googleapis.com/v1", "google"),
        ("https://myresource.services.ai.azure.com/anthropic/", "anthropic"),
        ("http://localhost:8000", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
    ],
)
def test_get_model_provider_from_base_url(tracer, base_url, expected):
    """_get_model_provider maps the per-span base_url to the expected provider."""
    from unittest.mock import MagicMock

    from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

    integration = AnthropicIntegration(MagicMock())
    with tracer.trace("anthropic.request") as span:
        if base_url is not None:
            span._set_ctx_item(REQUEST_BASE_URL, base_url)
        assert integration._get_model_provider(span) == expected


def test_get_model_provider_is_per_span(tracer):
    """Provider is resolved per-span, so a later request on the singleton integration
    cannot overwrite an earlier (e.g. deferred streaming) span's provider.
    """
    from unittest.mock import MagicMock

    from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

    integration = AnthropicIntegration(MagicMock())
    with tracer.trace("bedrock.request") as bedrock_span:
        bedrock_span._set_ctx_item(REQUEST_BASE_URL, "https://bedrock-runtime.us-east-1.amazonaws.com")
        assert integration._get_model_provider(bedrock_span) == "amazon"

    with tracer.trace("default.request") as default_span:
        default_span._set_ctx_item(REQUEST_BASE_URL, "https://api.anthropic.com")
        assert integration._get_model_provider(default_span) == "anthropic"

    # The first span still resolves independently after the second request.
    assert integration._get_model_provider(bedrock_span) == "amazon"


@pytest.mark.parametrize(
    "cache_creation,expected_1h,expected_5m",
    [
        ({"ephemeral_1h_input_tokens": 3000, "ephemeral_5m_input_tokens": 0}, 3000, 0),
        ({"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 3000}, 0, 3000),
        ({"ephemeral_1h_input_tokens": 1000, "ephemeral_5m_input_tokens": 2000}, 1000, 2000),
        (None, 0, 3000),
    ],
)
@pytest.mark.parametrize("delta_has_input_usage", [False, True])
def test_streamed_cache_creation_ttl_breakdown(cache_creation, expected_1h, expected_5m, delta_has_input_usage):
    """Preserve the reported TTL split when final output usage is merged into message_start."""
    from unittest.mock import MagicMock

    from ddtrace.contrib.internal.anthropic._streaming import _construct_message
    from ddtrace.llmobs._integrations.anthropic import AnthropicIntegration

    usage = Usage(
        input_tokens=12,
        output_tokens=0,
        cache_creation_input_tokens=3000,
        cache_read_input_tokens=7,
        cache_creation=cache_creation,
    )
    message = Message(
        id="msg_1",
        type="message",
        role="assistant",
        model="claude-sonnet-4-5",
        content=[TextBlock(type="text", text="hi")],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=usage,
    )
    delta_usage = {"output_tokens": 5}
    if delta_has_input_usage:
        delta_usage.update(input_tokens=13, cache_creation_input_tokens=3000, cache_read_input_tokens=8)
    chunks = [
        RawMessageStartEvent(
            type="message_start",
            message=message.model_copy(update={"content": [], "usage": usage}),
        ),
        RawMessageDeltaEvent(
            type="message_delta",
            delta=Delta(stop_reason="end_turn", stop_sequence=None),
            usage=MessageDeltaUsage(**delta_usage),
        ),
    ]

    integration = AnthropicIntegration(MagicMock())
    streamed_metrics = integration._extract_usage(None, _construct_message(chunks)["usage"])
    non_streamed_metrics = integration._extract_usage(None, usage.model_copy(update=delta_usage))

    assert streamed_metrics == non_streamed_metrics
    assert streamed_metrics["cache_write_input_tokens"] == 3000
    assert streamed_metrics["input_tokens"] == (3021 if delta_has_input_usage else 3019)
    assert streamed_metrics["output_tokens"] == 5
    assert streamed_metrics["ephemeral_1h_input_tokens"] == expected_1h
    assert streamed_metrics["ephemeral_5m_input_tokens"] == expected_5m


@pytest.fixture
def subscriber_lifecycle(tracer):
    LLMObs.disable()
    unpatch_anthropic()
    with (
        override_global_config({"_llmobs_ml_app": "subscriber-tests", "_dd_api_key": "not-a-real-key"}),
        patch("ddtrace.llmobs._llmobs.LLMObsSpanWriter"),
        patch("ddtrace.llmobs._llmobs.LLMObsEvalMetricWriter"),
        patch("ddtrace.llmobs._llmobs.EvaluatorRunner"),
    ):
        try:

            def enable():
                LLMObs.enable(_tracer=tracer, integrations_enabled=False, agentless_enabled=False)
                tracer._span_aggregator.llmobs_processor._keep_meta_struct = True

            yield enable
        finally:
            unpatch_anthropic()
            LLMObs.disable()


@pytest.mark.parametrize("patch_before_enable", [True, False])
def test_subscriber_real_patch_enable_lifecycle(subscriber_lifecycle, test_spans, patch_before_enable):
    def respond(request):
        return httpx.Response(
            200,
            json={
                "id": "msg-test",
                "type": "message",
                "role": "assistant",
                "model": "claude-3-opus-20240229",
                "content": [{"type": "text", "text": "Hello"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )

    def request(enabled):
        # Observe actual writes while preserving the real span and extraction methods.
        writes = []
        set_attribute = Span._set_attribute

        def record_attribute(span, key, value):
            writes.append(key)
            return set_attribute(span, key, value)

        integration = integration_for("anthropic")
        with (
            patch.object(Span, "_set_attribute", record_attribute),
            patch.object(integration, "_set_base_span_tags", wraps=integration._set_base_span_tags) as base_tags,
            patch.object(integration, "llmobs_set_tags", wraps=integration.llmobs_set_tags) as response_tags,
        ):
            client.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=10,
                messages=[{"role": "user", "content": "Hi"}],
            )
        spans = [span for trace in test_spans.pop_traces() for span in trace]
        assert len(spans) == 1
        span = spans[0]
        assert span.span_type == (SpanTypes.LLM if enabled else None)
        assert span.get_metric(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY) == int(enabled)
        assert span.get_metric(LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY) == 5
        base_tags.assert_called_once()
        response_tags.assert_called_once()
        assert writes.count(LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY) == 1
        if enabled:
            assert_llmobs_span_data(
                _get_llmobs_data_metastruct(span),
                span_kind="llm",
                model_name="claude-3-opus-20240229",
                input_messages=[{"role": "user", "content": "Hi"}],
                output_messages=[{"role": "assistant", "content": "Hello"}],
            )

    with anthropic_module.Anthropic(
        api_key="not-a-real-key", http_client=httpx.Client(transport=httpx.MockTransport(respond))
    ) as client:
        if patch_before_enable:
            patch_anthropic()
            request(False)
        subscriber_lifecycle()
        if not patch_before_enable:
            patch_anthropic()
        integration = integration_for("anthropic")
        assert integration.llmobs_enabled
        request(True)
        LLMObs.disable()
        assert not integration.llmobs_enabled
        request(False)
        subscriber_lifecycle()
        assert integration_for("anthropic") is integration
        assert integration.llmobs_enabled
        request(True)


@pytest.mark.parametrize("streaming", [False, True])
def test_subscriber_real_unpatch_inflight(subscriber_lifecycle, test_spans, request_vcr, streaming):
    subscriber_lifecycle()
    patch_anthropic()
    integration = integration_for("anthropic")

    # Unpatch while the real SDK request is in progress, before response extraction.
    def unpatch_during_request(request):
        unpatch_anthropic()
        assert integration_for("anthropic") is None

    with anthropic_module.Anthropic(
        api_key="not-a-real-key", http_client=httpx.Client(event_hooks={"request": [unpatch_during_request]})
    ) as client:
        cassette = "anthropic_completion_stream.yaml" if streaming else "anthropic_completion.yaml"
        with request_vcr.use_cassette(cassette):
            response = client.messages.create(
                model="claude-3-opus-20240229",
                max_tokens=15,
                messages=[{"role": "user", "content": "Hi"}],
                stream=streaming,
            )
            if streaming:
                assert not test_spans.pop_traces()
                list(response)
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len(spans) == 1
    assert spans[0].finished
    assert spans[0].get_metric(LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY) > 0
    assert_llmobs_span_data(_get_llmobs_data_metastruct(spans[0]), span_kind="llm")
    assert integration.llmobs_enabled


def test_product_start_restores_bundle_with_real_enable(subscriber_lifecycle):
    subscriber_lifecycle()
    patch_anthropic()
    LLMObs.disable()
    LLMObsLlmSubscriber.unregister()
    assert not core.has_listeners("span.finishing.llm.request")
    # Keep the normal product enablement path and limit automatic patching to this integration.
    modules = ",".join(
        f"{name}:false"
        for name in list(SUPPORTED_LLMOBS_INTEGRATIONS.values()) + list(_INTEGRATIONS_W_PROPAGATION_SUPPORT.values())
    )
    # The product manager only calls start() when LLMObs is enabled, and disable() above turned it off.
    with (
        patch.dict("os.environ", {"DD_PATCH_MODULES": modules + ",anthropic:true"}),
        override_global_config({"_llmobs_enabled": True}),
    ):
        _product.start()
    assert LLMObs.enabled
    assert core.has_listeners("span.finishing.llm.request")
    assert integration_for("anthropic").llmobs_enabled
