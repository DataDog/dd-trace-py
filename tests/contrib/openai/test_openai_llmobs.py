import asyncio
import json
from unittest import mock

import openai as openai_module
import pytest

from ddtrace.internal.utils.formats import _get_attr
from ddtrace.internal.utils.version import parse_version
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._integrations.utils import _est_tokens
from ddtrace.llmobs._integrations.utils import _inline_image_budget
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_input_messages
from ddtrace.llmobs._utils import get_llmobs_metadata
from ddtrace.llmobs._utils import get_llmobs_metrics
from ddtrace.llmobs._utils import get_llmobs_model_name
from ddtrace.llmobs._utils import get_llmobs_model_provider
from ddtrace.llmobs._utils import get_llmobs_output_messages
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import get_llmobs_span_name
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import safe_json
from tests.contrib.openai.utils import SERVER_TOOL_PROMPT
from tests.contrib.openai.utils import SERVER_TOOL_VECTOR_STORE
from tests.contrib.openai.utils import assert_prompt_tracking
from tests.contrib.openai.utils import chat_completion_custom_functions
from tests.contrib.openai.utils import chat_completion_input_description
from tests.contrib.openai.utils import get_openai_vcr
from tests.contrib.openai.utils import mock_openai_chat_completions_response
from tests.contrib.openai.utils import mock_openai_completions_response
from tests.contrib.openai.utils import mock_response_mcp_tool_call
from tests.contrib.openai.utils import multi_message_input
from tests.contrib.openai.utils import response_tool_function
from tests.contrib.openai.utils import response_tool_function_expected_output
from tests.contrib.openai.utils import response_tool_function_expected_output_streamed
from tests.contrib.openai.utils import tool_call_expected_output
from tests.llmobs._utils import DEEP_TOOL_SCHEMA
from tests.llmobs._utils import assert_llmobs_span_data
from tests.llmobs.test_prompts import CHAT_PROMPT_RESPONSE
from tests.llmobs.test_prompts import mock_api


EXPECTED_TOOL_DEFINITIONS = [
    {
        "name": "extract_student_info",
        "description": "Get the student information from the body of the input text",
        "schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name of the person"},
                "major": {"type": "string", "description": "Major subject."},
                "school": {"type": "string", "description": "The university name."},
                "grades": {"type": "integer", "description": "GPA of the student."},
                "clubs": {
                    "type": "array",
                    "description": "School clubs for extracurricular activities. ",
                    "items": {"type": "string", "description": "Name of School Club"},
                },
            },
        },
    }
]


DECISION_INPUT = "I was charged twice for my subscription this month."
DECISION_QUESTIONS = [
    {
        "type": "choice",
        "name": "department",
        "instructions": "Which team should handle this request?",
        "choices": [{"value": "billing"}, {"value": "technical"}, {"value": "sales"}],
    },
    {
        "type": "score",
        "name": "severity",
        "instructions": "How severe is the issue?",
        "levels": [{"label": "Minor"}, {"label": "Workaround available"}, {"label": "Blocking"}],
    },
    {"type": "predicate", "name": "needs_refund", "instructions": "Is the customer asking for a refund?"},
    {"type": "predicate", "name": "legal_threat", "instructions": "Is the customer threatening legal action?"},
]

DECISION_EXPECTED_INPUT = {"model": "gpt-6-luna", "input": DECISION_INPUT, "questions": DECISION_QUESTIONS}
DECISION_EXPECTED_OUTPUT = {
    "model": "gpt-6-luna",
    "answers": [
        {
            "type": "choice",
            "name": "department",
            "choice": "billing",
            "probabilities": [
                {"value": "billing", "probability": 1.0},
                {"value": "technical", "probability": 0.0},
                {"value": "sales", "probability": 0.0},
            ],
            "confidence": 1.0,
        },
        {
            "type": "score",
            "name": "severity",
            "score": 0.7,
            "probabilities": [
                {"value": 0, "label": "Minor", "probability": 0.42},
                {"value": 1, "label": "Workaround available", "probability": 0.46},
                {"value": 2, "label": "Blocking", "probability": 0.12},
            ],
            "confidence": 0.19,
        },
        {"type": "predicate", "name": "needs_refund", "probability": 0.29},
        {"type": "predicate", "name": "legal_threat", "probability": 0.0},
    ],
}

DECISION_IMAGE_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGBgAAAABQABpfZFQAAAAABJRU5ErkJggg=="
)
DECISION_EXPECTED_INPUT_JSON = json.dumps(DECISION_EXPECTED_INPUT, sort_keys=True)
DECISION_EXPECTED_OUTPUT_JSON = json.dumps(DECISION_EXPECTED_OUTPUT, sort_keys=True)


def _decision_io(span):
    """Return the decisions request and response bodies recorded on the span, parsed."""
    input_messages = get_llmobs_input_messages(span)
    output_messages = get_llmobs_output_messages(span)
    assert len(input_messages) == 1 and input_messages[0]["role"] == "user"
    assert len(output_messages) == 1
    output = output_messages[0]["content"]
    return json.loads(input_messages[0]["content"]), json.loads(output) if output else None


def _server_tool_output_messages(web_query, file_queries):
    """Expected output for the hosted tool items in response_server_tool_usage[_stream].yaml."""

    def hosted(name, item_type, arguments, result):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"name": name, "arguments": arguments, "tool_id": mock.ANY, "type": item_type}],
            "tool_results": [{"name": name, "result": safe_json(result), "tool_id": mock.ANY, "type": "tool_result"}],
        }

    return [
        hosted(
            "web_search",
            "web_search_call",
            {"type": "search", "query": web_query, "queries": [web_query]},
            {"status": "completed"},
        ),
        {"role": "assistant", "content": mock.ANY},
        hosted("file_search", "file_search_call", {"queries": file_queries}, {"status": "completed"}),
        {"role": "assistant", "content": mock.ANY},
    ]


class TestLLMObsOpenaiV1:
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_completion_proxy(self, mock_completions_post, openai, openai_llmobs, test_spans):
        # mock out the completions response
        mock_completions_post.return_value = mock_openai_completions_response
        model = "gpt-3.5-turbo"
        client = openai.OpenAI(base_url="http://localhost:4000")
        client.completions.create(
            model=model,
            prompt="Hello world",
            temperature=0.8,
            n=2,
            stop=".",
            max_tokens=10,
            user="ddtrace-test",
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="workflow",
            name="OpenAI.createCompletion",
            input_value=safe_json([{"content": "Hello world"}], ensure_ascii=False),
            output_value=safe_json(
                [
                    {"content": "Hello! How can I assist you today?"},
                    {"content": "Hello! How can I assist you today?"},
                ],
                ensure_ascii=False,
            ),
            metadata={
                "temperature": 0.8,
                "n": 2,
                "stop": ".",
                "max_tokens": 10,
                "user": "ddtrace-test",
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

        # span created from request with non-proxy URL should result in an LLM span
        client = openai.OpenAI(base_url="http://localhost:8000")
        client.completions.create(
            model=model,
            prompt="Hello world",
            temperature=0.8,
            n=2,
            stop=".",
            max_tokens=10,
            user="ddtrace-test",
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_span_kind(spans[0]) == "llm"

    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_unknown_provider(self, mock_completions_post, openai, openai_llmobs, test_spans):
        """Ensure model_provider is set to 'unknown' for chat completions with unknown base_url."""
        mock_completions_post.return_value = mock_openai_chat_completions_response
        client = openai.OpenAI(base_url="http://localhost:8000")
        client.chat.completions.create(model="gpt-3.5-turbo", messages=multi_message_input)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_model_provider(spans[0]) == "unknown"

    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_filters_openai_sentinel_metadata(
        self, mock_completions_post, openai, openai_llmobs, test_spans
    ):
        """openai.Omit / openai.NotGiven sentinels for unset params must not pollute span metadata.

        Frameworks like PydanticAI forward every chat-completion parameter explicitly, defaulting
        any the caller didn't set to ``openai.omit``. Without filtering, these sentinels are
        serialized into span metadata as noisy repr strings (e.g. "<openai.Omit object at 0x...>"),
        making the field unqueryable. Regression test for MLOS-693.
        """
        mock_completions_post.return_value = mock_openai_chat_completions_response
        # Sentinel availability varies by openai version: NotGiven was exported starting in ~1.30,
        # Omit only in openai>=2, and neither in very old clients (e.g. 1.0.0). Only construct and
        # exercise the sentinels this installed version actually exposes; skip if it has none.
        not_given_cls = getattr(openai, "NotGiven", None)
        omit_cls = getattr(openai, "Omit", None)
        sentinel_kwargs = {}
        if not_given_cls is not None:
            sentinel_kwargs["presence_penalty"] = not_given_cls()
            sentinel_kwargs["seed"] = not_given_cls()
        if omit_cls is not None:
            sentinel_kwargs["temperature"] = omit_cls()
            sentinel_kwargs["frequency_penalty"] = omit_cls()
        if not sentinel_kwargs:
            pytest.skip("installed openai exposes no Omit/NotGiven sentinel types")
        client = openai.OpenAI(base_url="http://localhost:8000")
        client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=multi_message_input,
            top_p=0.9,
            **sentinel_kwargs,
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        # Only the explicitly-set value should survive; the Omit/NotGiven sentinels are dropped.
        # finish_reason comes from the response, not request kwargs, so it survives too; the
        # mocked response returns two choices, so its reasons are comma-joined.
        assert get_llmobs_metadata(spans[0]) == {"top_p": 0.9, "finish_reason": "stop,stop"}

    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_provider_attribution_with_concurrent_openai_and_azure_clients(
        self, mock_completions_post, openai, azure_openai_config, openai_llmobs, test_spans
    ):
        """Regression test for provider mis-attribution when multiple OpenAI-family
        clients are instantiated concurrently. Each span must reflect the client that
        actually made the call, not whichever client was constructed last.
        """
        mock_completions_post.return_value = mock_openai_chat_completions_response

        # Construction order: OpenAI first, then AzureOpenAI. Calling order: OpenAI, then Azure.
        oai_client = openai.OpenAI(api_key="<not-a-real-key>")
        azure_client = openai.AzureOpenAI(
            api_key=azure_openai_config["api_key"],
            api_version=azure_openai_config["api_version"],
            azure_endpoint=azure_openai_config["azure_endpoint"],
        )
        oai_client.chat.completions.create(model="gpt-3.5-turbo", messages=multi_message_input)
        azure_client.chat.completions.create(model="gpt-3.5-turbo", messages=multi_message_input)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2
        assert get_llmobs_model_provider(spans[0]) == "openai"
        assert get_llmobs_model_provider(spans[1]) == "azure_openai"

        # Reverse construction and call order to rule out passing-by-coincidence
        # (e.g. fix only works when the "right" client was the most recently
        # constructed one).
        azure_client = openai.AzureOpenAI(
            api_key=azure_openai_config["api_key"],
            api_version=azure_openai_config["api_version"],
            azure_endpoint=azure_openai_config["azure_endpoint"],
        )
        oai_client = openai.OpenAI(api_key="<not-a-real-key>")
        azure_client.chat.completions.create(model="gpt-3.5-turbo", messages=multi_message_input)
        oai_client.chat.completions.create(model="gpt-3.5-turbo", messages=multi_message_input)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2
        assert get_llmobs_model_provider(spans[0]) == "azure_openai"
        assert get_llmobs_model_provider(spans[1]) == "openai"

    def test_completion(self, openai, openai_llmobs, test_spans):
        """Ensure llmobs records are emitted for completion endpoints when configured.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("completion.yaml"):
            model = "ada"
            client = openai.OpenAI()
            client.completions.create(
                model=model,
                prompt="Hello world",
                temperature=0.8,
                n=2,
                stop=".",
                max_tokens=10,
                user="ddtrace-test",
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createCompletion",
            model_name=model,
            model_provider="openai",
            input_messages=[{"content": "Hello world"}],
            output_messages=[{"content": ", relax!” I said to my laptop"}, {"content": " (1"}],
            metadata={"temperature": 0.8, "max_tokens": 10, "n": 2, "stop": ".", "user": "ddtrace-test"},
            metrics={"input_tokens": 2, "output_tokens": 12, "total_tokens": 14},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_completion_azure_proxy(
        self, mock_completions_post, openai, azure_openai_config, openai_llmobs, test_spans
    ):
        prompt = "Hello world"
        mock_completions_post.return_value = mock_openai_completions_response
        azure_client = openai.AzureOpenAI(
            base_url="http://localhost:4000",
            api_key=azure_openai_config["api_key"],
            api_version=azure_openai_config["api_version"],
        )
        azure_client.completions.create(
            model="gpt-3.5-turbo", prompt=prompt, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="workflow",
            name="OpenAI.createCompletion",
            input_value=safe_json([{"content": "Hello world"}], ensure_ascii=False),
            output_value=safe_json(
                [
                    {"content": "Hello! How can I assist you today?"},
                    {"content": "Hello! How can I assist you today?"},
                ],
                ensure_ascii=False,
            ),
            metadata={
                "temperature": 0,
                "n": 1,
                "max_tokens": 20,
                "user": "ddtrace-test",
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

        # span created from request with non-proxy URL should result in an LLM span
        azure_client = openai.AzureOpenAI(
            base_url="http://localhost:8000",
            api_key=azure_openai_config["api_key"],
            api_version=azure_openai_config["api_version"],
        )
        azure_client.completions.create(
            model="gpt-3.5-turbo", prompt=prompt, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_span_kind(spans[0]) == "llm"

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    def test_completion_azure(self, openai, azure_openai_config, openai_llmobs, test_spans):
        prompt = "why do some languages have words that can't directly be translated to other languages?"
        expected_output = (
            '". The answer is that languages are not just a collection of words, but also a collection of cultural'  # noqa: E501
        )
        with get_openai_vcr(subdirectory_name="v1").use_cassette("azure_completion.yaml"):
            azure_client = openai.AzureOpenAI(
                api_version=azure_openai_config["api_version"],
                azure_endpoint=azure_openai_config["azure_endpoint"],
                azure_deployment=azure_openai_config["azure_deployment"],
                api_key=azure_openai_config["api_key"],
            )
            resp = azure_client.completions.create(
                model="gpt-35-turbo", prompt=prompt, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="AzureOpenAI.createCompletion",
            model_name=resp.model,
            model_provider="azure_openai",
            input_messages=[{"content": prompt}],
            output_messages=[{"content": expected_output}],
            metadata={"temperature": 0, "max_tokens": 20, "n": 1, "user": "ddtrace-test"},
            metrics={"input_tokens": 16, "output_tokens": 20, "total_tokens": 36},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    async def test_completion_azure_async(self, openai, azure_openai_config, openai_llmobs, test_spans):
        prompt = "why do some languages have words that can't directly be translated to other languages?"
        expected_output = (
            '". The answer is that languages are not just a collection of words, but also a collection of cultural'  # noqa: E501
        )
        with get_openai_vcr(subdirectory_name="v1").use_cassette("azure_completion.yaml"):
            azure_client = openai.AsyncAzureOpenAI(
                api_version=azure_openai_config["api_version"],
                azure_endpoint=azure_openai_config["azure_endpoint"],
                azure_deployment=azure_openai_config["azure_deployment"],
                api_key=azure_openai_config["api_key"],
            )
            resp = await azure_client.completions.create(
                model="gpt-35-turbo", prompt=prompt, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="AzureOpenAI.createCompletion",
            model_name=resp.model,
            model_provider="azure_openai",
            input_messages=[{"content": prompt}],
            output_messages=[{"content": expected_output}],
            metadata={"temperature": 0, "max_tokens": 20, "n": 1, "user": "ddtrace-test"},
            metrics={"input_tokens": 16, "output_tokens": 20, "total_tokens": 36},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_completion_stream(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("completion_streamed.yaml"):
            with mock.patch("ddtrace.llmobs._integrations.utils._est_tokens") as mock_est:
                mock_est.return_value = 2
                model = "ada"
                expected_completion = '! ... A page layouts page drawer? ... Interesting. The "Tools" is'
                client = openai.OpenAI()
                resp = client.completions.create(model=model, prompt="Hello world", stream=True)
                for _ in resp:
                    pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createCompletion",
            model_name=model,
            model_provider="openai",
            input_messages=[{"content": "Hello world"}],
            output_messages=[{"content": expected_completion}],
            metadata={"stream": True},
            metrics={"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_proxy(self, mock_completions_post, openai, openai_llmobs, test_spans):
        mock_completions_post.return_value = mock_openai_chat_completions_response
        model = "gpt-3.5-turbo"
        input_messages = multi_message_input
        client = openai.OpenAI(base_url="http://localhost:4000")
        client.chat.completions.create(model=model, messages=input_messages, top_p=0.9, n=2, user="ddtrace-test")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="workflow",
            name="OpenAI.createChatCompletion",
            input_value=safe_json(input_messages, ensure_ascii=False),
            output_value=safe_json(
                [
                    {
                        "content": "The 2020 World Series was played at Globe Life Field in Arlington, Texas.",
                        "role": "assistant",
                    },
                    {
                        "content": "The 2020 World Series was played at Globe Life Field in Arlington, Texas.",
                        "role": "assistant",
                    },
                ],
                ensure_ascii=False,
            ),
            metadata={
                "top_p": 0.9,
                "n": 2,
                "user": "ddtrace-test",
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

        # span created from request with non-proxy URL should result in an LLM span
        client = openai.OpenAI(base_url="http://localhost:8000")
        client.chat.completions.create(model=model, messages=input_messages, top_p=0.9, n=2, user="ddtrace-test")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_span_kind(spans[0]) == "llm"

    def test_chat_completion(self, openai, openai_llmobs, test_spans):
        """Ensure llmobs records are emitted for chat completion endpoints when configured.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion.yaml"):
            model = "gpt-3.5-turbo"
            input_messages = multi_message_input
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model=model, messages=input_messages, top_p=0.9, n=2, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"role": "assistant", "content": choice.message.content} for choice in resp.choices],
            metadata={"top_p": 0.9, "n": 2, "user": "ddtrace-test"},
            metrics={"input_tokens": 57, "output_tokens": 34, "total_tokens": 91},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert "decision_provider" not in get_llmobs_tags(spans[0])

    def test_chat_completion_multimodal_content(self, openai, openai_llmobs, test_spans):
        """Multimodal content renders as readable text, and input audio is captured as audio_parts."""
        image_url = (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/d/dd/Gfp-wisconsin-madison-the-nature-boardwalk"
            ".jpg/2560px-Gfp-wisconsin-madison-the-nature-boardwalk.jpg"
        )
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_image_input.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model="gpt-4-vision-preview",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What\u2019s in this image?"},
                            {"type": "image_url", "image_url": image_url},
                            {"type": "input_audio", "input_audio": {"data": "base64data", "format": "wav"}},
                        ],
                    }
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[
                {
                    "role": "user",
                    "content": "What\u2019s in this image?\n[image]",
                    "audio_parts": [{"mime_type": "audio/wav", "content": "base64data"}],
                }
            ],
            output_messages=[{"role": "assistant", "content": resp.choices[0].message.content}],
            metadata={},
            metrics={"input_tokens": 1118, "output_tokens": 16, "total_tokens": 1134},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_chat_completion_inline_image_captured(self, openai, openai_llmobs, test_spans):
        """An inline base64 image reaches the span as an image_part, leaving only the text content."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_image_input.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model="gpt-4-vision-preview",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What’s in this image?"},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAECAw=="}},
                        ],
                    }
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[
                {
                    "role": "user",
                    "content": "What’s in this image?",
                    "image_parts": [{"mime_type": "image/png", "content": "AAECAw=="}],
                }
            ],
            output_messages=[{"role": "assistant", "content": resp.choices[0].message.content}],
            metadata={},
            metrics={"input_tokens": 1118, "output_tokens": 16, "total_tokens": 1134},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_chat_completion_oversize_inline_image_preserves_text_and_response(self, openai, openai_llmobs, test_spans):
        """Regression: an oversize inline image degrades to a marker rather than costing the whole
        span input+output, so the message text and the model response both survive.
        """
        oversize_data_url = "data:image/png;base64," + "A" * (_inline_image_budget() + 4)
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_image_input.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model="gpt-4-vision-preview",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What’s in this image?"},
                            {"type": "image_url", "image_url": {"url": oversize_data_url}},
                        ],
                    }
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span_event = _get_llmobs_data_metastruct(spans[0])
        assert span_event["meta"]["input"]["messages"] == [
            {"role": "user", "content": "What’s in this image?\n[image omitted: too large]"}
        ]
        assert span_event["meta"]["output"]["messages"] == [
            {"role": "assistant", "content": resp.choices[0].message.content}
        ]

    def test_chat_completion_multimodal_lazy_iterator(self, openai, openai_llmobs, test_spans):
        """Test that iterable message content is materialized to a list before the SDK
        consumes it, so post-call tag extraction still sees the content.
        """
        image_url = (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/d/dd/Gfp-wisconsin-madison-the-nature-boardwalk"
            ".jpg/2560px-Gfp-wisconsin-madison-the-nature-boardwalk.jpg"
        )
        content_parts = [
            {"type": "text", "text": "What\u2019s in this image?"},
            {"type": "image_url", "image_url": image_url},
            {"type": "input_audio", "input_audio": {"data": "base64data", "format": "wav"}},
        ]

        # Simulate a Pydantic-like lazy iterator as the content value inside a normal dict message.
        # This is the exact scenario that caused the original bug — ValidatorIterator is iterable
        # but not a list, so _materialize_message_content must convert it before the SDK consumes it.
        class LazyIterator:
            """Mimics Pydantic's ValidatorIterator: iterable, not a list, single-use."""

            def __init__(self, items):
                self._items = items
                self._iter = None

            def __iter__(self):
                self._iter = iter(self._items)
                return self._iter

            def __next__(self):
                return next(self._iter)

        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_image_input.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model="gpt-4-vision-preview",
                messages=[{"role": "user", "content": LazyIterator(content_parts)}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[
                {
                    "role": "user",
                    "content": "What\u2019s in this image?\n[image]",
                    "audio_parts": [{"mime_type": "audio/wav", "content": "base64data"}],
                }
            ],
            output_messages=[{"role": "assistant", "content": resp.choices[0].message.content}],
            metadata={},
            metrics={"input_tokens": 1118, "output_tokens": 16, "total_tokens": 1134},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 45),
        reason="audio output (ChatCompletionAudio) not supported before openai 1.45",
    )
    def test_chat_completion_audio_output(self, openai, openai_llmobs, test_spans):
        """Assistant audio output is captured as audio_parts, with the transcript surfaced as content."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_audio_output.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model="gpt-4o-audio-preview",
                modalities=["text", "audio"],
                audio={"voice": "alloy", "format": "wav"},
                messages=[{"role": "user", "content": "Say hello."}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": "Say hello."}],
            output_messages=[
                {
                    "role": "assistant",
                    "content": "Hello! How can I help you today?",
                    "audio_parts": [{"mime_type": "audio/wav", "content": "QUJDRA=="}],
                }
            ],
            metadata={},
            metrics={"input_tokens": 9, "output_tokens": 12, "total_tokens": 21},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_azure_proxy(
        self, mock_completions_post, openai, azure_openai_config, openai_llmobs, test_spans
    ):
        input_messages = [
            {"content": "Where did the Los Angeles Dodgers play to win the world series in 2020?", "role": "user"}
        ]
        mock_completions_post.return_value = mock_openai_chat_completions_response
        azure_client = openai.AzureOpenAI(
            base_url="http://localhost:4000",
            api_key=azure_openai_config["api_key"],
            api_version=azure_openai_config["api_version"],
        )
        azure_client.chat.completions.create(
            model="gpt-3.5-turbo", messages=input_messages, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="workflow",
            name="OpenAI.createChatCompletion",
            input_value=safe_json(input_messages, ensure_ascii=False),
            output_value=safe_json(
                [
                    {
                        "content": "The 2020 World Series was played at Globe Life Field in Arlington, Texas.",
                        "role": "assistant",
                    },
                    {
                        "content": "The 2020 World Series was played at Globe Life Field in Arlington, Texas.",
                        "role": "assistant",
                    },
                ],
                ensure_ascii=False,
            ),
            metadata={
                "temperature": 0,
                "n": 1,
                "max_tokens": 20,
                "user": "ddtrace-test",
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

        # span created from request with non-proxy URL should result in an LLM span
        azure_client = openai.AzureOpenAI(
            base_url="http://localhost:8000",
            api_key=azure_openai_config["api_key"],
            api_version=azure_openai_config["api_version"],
        )
        azure_client.chat.completions.create(
            model="gpt-3.5-turbo", messages=input_messages, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
        )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_span_kind(spans[0]) == "llm"

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    def test_chat_completion_azure(self, openai, azure_openai_config, openai_llmobs, test_spans):
        input_messages = [{"role": "user", "content": "What's the weather like in NYC right now?"}]
        expected_output = "I'm sorry, as an AI language model, I do not have real-time information. Please check"
        with get_openai_vcr(subdirectory_name="v1").use_cassette("azure_chat_completion.yaml"):
            azure_client = openai.AzureOpenAI(
                api_version=azure_openai_config["api_version"],
                azure_endpoint=azure_openai_config["azure_endpoint"],
                azure_deployment=azure_openai_config["azure_deployment"],
                api_key=azure_openai_config["api_key"],
            )
            resp = azure_client.chat.completions.create(
                model="gpt-35-turbo", messages=input_messages, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="AzureOpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="azure_openai",
            input_messages=input_messages,
            output_messages=[{"role": "assistant", "content": expected_output}],
            metadata={"temperature": 0, "max_tokens": 20, "n": 1, "user": "ddtrace-test"},
            metrics={"input_tokens": 18, "output_tokens": 20, "total_tokens": 38},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    def test_chat_completion_azure_streamed(self, openai, azure_openai_config, openai_llmobs, test_spans):
        input_messages = [{"role": "user", "content": "What's the weather like in NYC right now?"}]
        expected_output = (
            "I'm unable to provide real-time weather updates. To find the current weather in New York City, "
            "I recommend checking a reliable weather website or app for the most accurate and up-to-date information."
        )
        with get_openai_vcr(subdirectory_name="v1").use_cassette("azure_chat_completion_streamed.yaml"):
            azure_client = openai.AzureOpenAI(
                api_version=azure_openai_config["api_version"],
                azure_endpoint=azure_openai_config["azure_endpoint"],
                azure_deployment=azure_openai_config["azure_deployment"],
                api_key=azure_openai_config["api_key"],
            )
            resp = azure_client.chat.completions.create(
                model="gpt-4o-mini",
                stream=True,
                messages=input_messages,
                temperature=0,
                n=1,
                max_tokens=300,
                user="ddtrace-test",
            )
            for chunk in resp:
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        expected_metadata = {
            "stream": True,
            "temperature": 0,
            "n": 1,
            "max_tokens": 300,
            "user": "ddtrace-test",
        }
        if parse_version(openai_module.version.VERSION) >= (1, 26):
            expected_metadata["stream_options"] = {"include_usage": True}

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="AzureOpenAI.createChatCompletion",
            model_name="gpt-4o-mini-2024-07-18",
            model_provider="azure_openai",
            input_messages=input_messages,
            # note: investigate why role is empty; in the streamed chunks there is no role returned.
            output_messages=[{"content": expected_output, "role": ""}],
            metadata=expected_metadata,
            metrics={"input_tokens": 9, "output_tokens": 45, "total_tokens": 54},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) >= (1, 60),
        reason="latest openai versions use modified azure requests",
    )
    async def test_chat_completion_azure_async(self, openai, azure_openai_config, openai_llmobs, test_spans):
        input_messages = [{"role": "user", "content": "What's the weather like in NYC right now?"}]
        expected_output = "I'm sorry, as an AI language model, I do not have real-time information. Please check"
        with get_openai_vcr(subdirectory_name="v1").use_cassette("azure_chat_completion.yaml"):
            azure_client = openai.AsyncAzureOpenAI(
                api_version=azure_openai_config["api_version"],
                azure_endpoint=azure_openai_config["azure_endpoint"],
                azure_deployment=azure_openai_config["azure_deployment"],
                api_key=azure_openai_config["api_key"],
            )
            resp = await azure_client.chat.completions.create(
                model="gpt-35-turbo", messages=input_messages, temperature=0, n=1, max_tokens=20, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="AzureOpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="azure_openai",
            input_messages=input_messages,
            output_messages=[{"role": "assistant", "content": expected_output}],
            metadata={"temperature": 0, "max_tokens": 20, "n": 1, "user": "ddtrace-test"},
            metrics={"input_tokens": 18, "output_tokens": 20, "total_tokens": 38},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26), reason="Stream options only available openai >= 1.26"
    )
    def test_chat_completion_stream_explicit_no_tokens(self, openai, openai_llmobs, test_spans):
        """Ensure llmobs records are emitted for chat completion endpoints when configured.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """

        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed.yaml"):
            with mock.patch("ddtrace.llmobs._integrations.utils._est_tokens") as mock_est:
                mock_est.return_value = 8
                model = "gpt-3.5-turbo"
                resp_model = model
                input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
                expected_completion = "The Los Angeles Dodgers won the World Series in 2020."
                client = openai.OpenAI()
                resp = client.chat.completions.create(
                    model=model,
                    messages=input_messages,
                    stream=True,
                    user="ddtrace-test",
                    stream_options={"include_usage": False},
                )
                for chunk in resp:
                    resp_model = chunk.model
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"content": expected_completion, "role": "assistant"}],
            metadata={"stream": True, "stream_options": {"include_usage": False}, "user": "ddtrace-test"},
            metrics={"input_tokens": 8, "output_tokens": 8, "total_tokens": 16},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26, 0), reason="Streamed tokens available in 1.26.0+"
    )
    def test_chat_completion_stream_tokens(self, openai, openai_llmobs, test_spans):
        """Assert that streamed token chunk extraction logic works when options are not explicitly passed from user."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed_tokens.yaml"):
            model = "gpt-3.5-turbo"
            resp_model = model
            input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
            expected_completion = "The Los Angeles Dodgers won the World Series in 2020."
            client = openai.OpenAI()
            resp = client.chat.completions.create(model=model, messages=input_messages, stream=True)
            for chunk in resp:
                resp_model = chunk.model
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"content": expected_completion, "role": "assistant"}],
            metadata={"stream": True, "stream_options": {"include_usage": True}},
            metrics={"input_tokens": 17, "output_tokens": 19, "total_tokens": 36},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 40, 0),
        reason="`client.beta.chat.completions.stream` available in 1.40.0+",
    )
    def test_chat_completion_stream_tokens_beta(self, openai, openai_llmobs, test_spans):
        """Assert that streamed token chunk extraction logic works when options are not explicitly passed from user."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed_tokens.yaml"):
            model = "gpt-3.5-turbo"
            resp_model = model
            input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
            expected_completion = "The Los Angeles Dodgers won the World Series in 2020."
            client = openai.OpenAI()
            with client.beta.chat.completions.stream(model=model, messages=input_messages) as stream:
                for chunk in stream:
                    if hasattr(chunk, "chunk") and hasattr(chunk.chunk, "model"):
                        resp_model = chunk.chunk.model
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_metadata(spans[0])["stream_options"]["include_usage"] is True
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"content": expected_completion, "role": "assistant"}],
            metrics={"input_tokens": 17, "output_tokens": 19, "total_tokens": 36},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def _assert_stream_tokens_multiple_choices(self, chunks, test_spans):
        contents = {0: "", 1: ""}
        for chunk in chunks:
            # The usage chunk was requested by the integration, so the user must not see it
            assert chunk.choices
            for choice in chunk.choices:
                contents[choice.index] += choice.delta.content or ""
        # Choice 0 finishes before choice 1 has streamed " there friend"
        assert contents == {0: "Hello friend", 1: "Hello there friend"}
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name="gpt-4o-mini-2024-07-18",
            model_provider="openai",
            input_messages=[{"role": "user", "content": "Say hello"}],
            output_messages=[
                {"content": "Hello friend", "role": "assistant"},
                {"content": "Hello there friend", "role": "assistant"},
            ],
            metadata={"n": 2, "stream": True, "stream_options": {"include_usage": True}},
            metrics={"input_tokens": 9, "output_tokens": 5, "total_tokens": 14},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26, 0), reason="Streamed tokens available in 1.26.0+"
    )
    def test_chat_completion_stream_tokens_multiple_choices(self, openai, openai_llmobs, test_spans):
        """Assert that token chunk extraction waits for every choice to finish when n > 1."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed_tokens_n2.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model="gpt-4o-mini", messages=[{"role": "user", "content": "Say hello"}], n=2, stream=True
            )
            chunks = list(resp)
        self._assert_stream_tokens_multiple_choices(chunks, test_spans)

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26, 0), reason="Streamed tokens available in 1.26.0+"
    )
    async def test_chat_completion_stream_tokens_multiple_choices_async(self, openai, openai_llmobs, test_spans):
        """Async mirror of test_chat_completion_stream_tokens_multiple_choices."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed_tokens_n2.yaml"):
            client = openai.AsyncOpenAI()
            resp = await client.chat.completions.create(
                model="gpt-4o-mini", messages=[{"role": "user", "content": "Say hello"}], n=2, stream=True
            )
            chunks = [chunk async for chunk in resp]
        self._assert_stream_tokens_multiple_choices(chunks, test_spans)

    def test_chat_completion_function_call(self, openai, openai_llmobs, test_spans):
        """Test that function call chat completion calls are recorded as LLMObs events correctly."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_function_call.yaml"):
            model = "gpt-3.5-turbo"
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": chat_completion_input_description}],
                functions=chat_completion_custom_functions,
                function_call="auto",
                user="ddtrace-test",
            )
        expected_output = {
            "content": "",
            "role": "assistant",
            "tool_calls": [
                {
                    "name": "extract_student_info",
                    "arguments": {
                        "name": "David Nguyen",
                        "major": "computer science",
                        "school": "Stanford University",
                        "grades": 3.8,
                        "clubs": ["Chess Club", "South Asian Student Association"],
                    },
                }
            ],
        }
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[{"content": chat_completion_input_description, "role": "user"}],
            output_messages=[expected_output],
            metadata={"function_call": "auto", "user": "ddtrace-test"},
            metrics={"input_tokens": 157, "output_tokens": 57, "total_tokens": 214},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    def test_chat_completion_tool_call(self, openai, openai_llmobs, test_spans):
        """Test that tool call chat completion calls are recorded as LLMObs events correctly."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_tool_call.yaml"):
            model = "gpt-3.5-turbo"
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                tools=chat_completion_custom_functions,
                model=model,
                messages=[{"role": "user", "content": chat_completion_input_description}],
                user="ddtrace-test",
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[{"content": chat_completion_input_description, "role": "user"}],
            output_messages=[tool_call_expected_output],
            metadata={"user": "ddtrace-test"},
            metrics={"input_tokens": 157, "output_tokens": 57, "total_tokens": 214},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    def test_chat_completion_tool_call_with_follow_up(self, openai, openai_llmobs, test_spans):
        """Test a conversation flow where a tool call response is used in a follow-up message."""
        model = "gpt-3.5-turbo"
        messages = [{"role": "user", "content": chat_completion_input_description}]
        client = openai.OpenAI()
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_tool_call.yaml"):
            first_resp = client.chat.completions.create(
                tools=chat_completion_custom_functions,
                model=model,
                messages=messages,
                user="ddtrace-test",
            )
        tool_call_id = first_resp.choices[0].message.tool_calls[0].id
        tool_name = first_resp.choices[0].message.tool_calls[0].function.name
        tool_arguments_str = first_resp.choices[0].message.tool_calls[0].function.arguments

        tool_result = {"status": "success", "gpa_verified": True}
        messages += [
            first_resp.choices[0].message,
            {
                "role": "tool",
                "tool_call_id": first_resp.choices[0].message.tool_calls[0].id,
                "content": json.dumps(tool_result),
            },
            {"role": "user", "content": "Can you summarize the student's academic performance?"},
        ]
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_tool_call_follow_up.yaml"):
            second_resp = client.chat.completions.create(
                model=model,
                messages=messages,
                user="ddtrace-test",
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=first_resp.model,
            model_provider="openai",
            input_messages=[{"content": chat_completion_input_description, "role": "user"}],
            output_messages=[
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": tool_name,
                            "arguments": json.loads(tool_arguments_str),
                            "tool_id": tool_call_id,
                            "type": "function",
                        }
                    ],
                }
            ],
            metadata={"user": "ddtrace-test"},
            metrics={"input_tokens": 157, "output_tokens": 57, "total_tokens": 214},
            tool_definitions=[
                {
                    "name": "extract_student_info",
                    "description": "Get the student information from the body of the input text",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Name of the person"},
                            "major": {"type": "string", "description": "Major subject."},
                            "school": {"type": "string", "description": "The university name."},
                            "grades": {"type": "integer", "description": "GPA of the student."},
                            "clubs": {
                                "type": "array",
                                "description": "School clubs for extracurricular activities. ",
                                "items": {"type": "string", "description": "Name of School Club"},
                            },
                        },
                    },
                }
            ],
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=second_resp.model,
            model_provider="openai",
            input_messages=[
                {"content": chat_completion_input_description, "role": "user"},
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": tool_name,
                            "arguments": json.loads(tool_arguments_str),
                            "tool_id": tool_call_id,
                            "type": "function",
                        }
                    ],
                },
                {
                    "content": "",
                    "role": "tool",
                    "tool_results": [
                        {
                            "name": "",
                            "result": json.dumps(tool_result),
                            "tool_id": tool_call_id,
                            "type": "tool_result",
                        }
                    ],
                },
                {"content": "Can you summarize the student's academic performance?", "role": "user"},
            ],
            output_messages=[
                {
                    "content": (
                        "David Nguyen is a sophomore majoring in computer science at Stanford "
                        "University with a GPA of 3.8. His academic performance is impressive "
                        "and he is excelling in his studies."
                    ),
                    "role": "assistant",
                }
            ],
            metadata={"user": "ddtrace-test"},
            metrics={
                "input_tokens": 143,
                "output_tokens": 36,
                "total_tokens": 179,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_tool_call_preserves_assistant_content(
        self, mock_completions_post, openai, openai_llmobs, test_spans
    ):
        """MLOS-605: assistant messages carrying both prose content and structured tool_calls
        on the same message must preserve the prose in the LLMObs span. OpenAI's native
        function-calling schema allows content and tool_calls to coexist (content is the
        model's narration, tool_calls is the structured invocation) — earlier logic cleared
        content unconditionally which dropped legitimate prose from replayed history.
        """
        mock_completions_post.return_value = mock_openai_chat_completions_response
        assistant_prose = "I'll look up the student's profile before answering."
        tool_call_id = "call_get_user_context_0"
        messages = [
            {"role": "user", "content": chat_completion_input_description},
            {
                "role": "assistant",
                "content": assistant_prose,
                "tool_calls": [
                    {
                        "id": tool_call_id,
                        "type": "function",
                        "function": {"name": "extract_student_info", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": tool_call_id, "content": '{"verified": true}'},
            {"role": "user", "content": "Thanks, can you summarize?"},
        ]
        client = openai.OpenAI()
        client.chat.completions.create(model="gpt-3.5-turbo", messages=messages)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            input_messages=[
                {"role": "user", "content": chat_completion_input_description},
                {
                    "role": "assistant",
                    "content": assistant_prose,
                    "tool_calls": [
                        {"name": "extract_student_info", "arguments": {}, "tool_id": tool_call_id, "type": "function"}
                    ],
                },
                {
                    "role": "tool",
                    "content": "",
                    "tool_results": [
                        {"name": "", "result": '{"verified": true}', "tool_id": tool_call_id, "type": "tool_result"}
                    ],
                },
                {"role": "user", "content": "Thanks, can you summarize?"},
            ],
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_tool_call_with_none_content_does_not_leak_string(
        self, mock_completions_post, openai, openai_llmobs, test_spans
    ):
        """MLOS-605: OpenAI returns `content=None` alongside `tool_calls` when the model issues
        a pure function call with no narration. Earlier logic ran `str(None)` → "None" and
        relied on the unconditional content-clear to mask it; once the clear became conditional
        the literal string "None" leaked into the span. Normalize None → "" before stringifying.
        """
        mock_completions_post.return_value = mock_openai_chat_completions_response
        tool_call_id = "call_get_user_context_0"
        messages = [
            {"role": "user", "content": chat_completion_input_description},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": tool_call_id,
                        "type": "function",
                        "function": {"name": "extract_student_info", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": tool_call_id, "content": '{"verified": true}'},
            {"role": "user", "content": "Thanks, can you summarize?"},
        ]
        client = openai.OpenAI()
        client.chat.completions.create(model="gpt-3.5-turbo", messages=messages)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            input_messages=[
                {"role": "user", "content": chat_completion_input_description},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"name": "extract_student_info", "arguments": {}, "tool_id": tool_call_id, "type": "function"}
                    ],
                },
                {
                    "role": "tool",
                    "content": "",
                    "tool_results": [
                        {"name": "", "result": '{"verified": true}', "tool_id": tool_call_id, "type": "tool_result"}
                    ],
                },
                {"role": "user", "content": "Thanks, can you summarize?"},
            ],
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_chat_completion_react_style_content_still_deduplicates(
        self, mock_completions_post, openai, openai_llmobs, test_spans
    ):
        """Regression guard for ReAct-style agents: when content literally contains the
        `Action:/Action Input:` pattern and structured tool_calls are extracted from it,
        clear content to avoid rendering the same call twice in the LLMObs UI.
        """
        mock_completions_post.return_value = mock_openai_chat_completions_response
        react_content = "Action: extract_student_info\nAction Input: {}"
        messages = [
            {"role": "user", "content": chat_completion_input_description},
            {"role": "assistant", "content": react_content},
        ]
        client = openai.OpenAI()
        client.chat.completions.create(model="gpt-3.5-turbo", messages=messages)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            input_messages=[
                {"role": "user", "content": chat_completion_input_description},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"name": "extract_student_info", "arguments": {}, "tool_id": "", "type": "function"}
                    ],
                },
            ],
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66),
        reason="Responses API with custom tools available after v1.66.0",
    )
    def test_response_custom_tool_call(self, openai, openai_llmobs, test_spans):
        """Test that custom tool calls in responses API are recorded as LLMObs events correctly."""
        grammar = """
        start: expr
        expr: term (SP ADD SP term)* -> add
        | term
        term: factor (SP MUL SP factor)* -> mul
        | factor
        factor: INT
        SP: " "
        ADD: "+"
        MUL: "*"
        %import common.INT
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_custom_tool_call.yaml"):
            client = openai.OpenAI()
            resp = client.responses.create(
                model="gpt-5",
                input="Use the math_exp tool to add four plus four.",
                tools=[
                    {
                        "type": "custom",
                        "name": "math_exp",
                        "description": "Creates valid mathematical expressions",
                        "format": {
                            "type": "grammar",
                            "syntax": "lark",
                            "definition": grammar,
                        },
                    }
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": "Use the math_exp tool to add four plus four."}],
            output_messages=[
                {
                    "role": "reasoning",
                    "content": mock.ANY,  # reasoning content unstable
                },
                {
                    "tool_calls": [
                        {
                            "tool_id": "call_H8YsBUDPYjNHSq9fWOzwetxr",
                            "arguments": {"value": "4 + 4"},
                            "name": "math_exp",
                            "type": "custom_tool_call",
                        }
                    ],
                    "role": "assistant",
                },
            ],
            metrics={
                "input_tokens": 159,
                "output_tokens": 275,
                "total_tokens": 434,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 256,
            },
            tool_definitions=[
                {
                    "name": "math_exp",
                    "description": "Creates valid mathematical expressions",
                    "schema": {
                        "type": "grammar",
                        "syntax": "lark",
                        "definition": grammar,
                    },
                }
            ],
            metadata={
                "temperature": 1.0,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}, "verbosity": "medium"},
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1),
        reason="Tool calls available after v1.1.0",
    )
    def test_chat_completion_custom_tool_call(self, openai, openai_llmobs, test_spans):
        """Test that custom tool calls in chat completions API are recorded as LLMObs events correctly."""
        grammar = """
start: expr
expr: term (SP ADD SP term)* -> add
| term
term: factor (SP MUL SP factor)* -> mul
| factor
factor: INT
SP: " "
ADD: "+"
MUL: "*"
%import common.INT
"""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_custom_tool_call.yaml"):
            model = "gpt-5"
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "user", "content": "Use the math_exp tool to add four plus four."},
                ],
                tools=[
                    {
                        "type": "custom",
                        "custom": {
                            "name": "math_exp",
                            "description": "Creates valid mathematical expressions",
                            "format": {"type": "grammar", "grammar": {"syntax": "lark", "definition": grammar}},
                        },
                    },
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[{"content": "Use the math_exp tool to add four plus four.", "role": "user"}],
            output_messages=[
                {
                    "content": "",
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "math_exp",
                            "arguments": {"value": "4 + 4"},
                            "tool_id": mock.ANY,
                            "type": "custom",
                        }
                    ],
                }
            ],
            metrics={
                "input_tokens": 241,
                "output_tokens": 214,
                "total_tokens": 455,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 192,
            },
            tool_definitions=[
                {
                    "name": "math_exp",
                    "description": "Creates valid mathematical expressions",
                    "schema": {"type": "grammar", "grammar": {"syntax": "lark", "definition": grammar}},
                }
            ],
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26, 0), reason="Streamed tokens available in 1.26.0+"
    )
    def test_chat_completion_tool_call_stream(self, openai, openai_llmobs, test_spans):
        """Test that tool call chat completion calls are recorded as LLMObs events correctly."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_tool_call_streamed.yaml"):
            model = "gpt-3.5-turbo"
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                tools=chat_completion_custom_functions,
                model=model,
                messages=[{"role": "user", "content": chat_completion_input_description}],
                user="ddtrace-test",
                stream=True,
            )
            for chunk in resp:
                resp_model = chunk.model
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"content": chat_completion_input_description, "role": "user"}],
            output_messages=[tool_call_expected_output],
            metadata={"user": "ddtrace-test", "stream": True, "stream_options": {"include_usage": True}},
            metrics={"input_tokens": 166, "output_tokens": 43, "total_tokens": 209},
            tool_definitions=EXPECTED_TOOL_DEFINITIONS,
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_completion_error(self, openai, openai_llmobs, test_spans):
        """Ensure erroneous llmobs records are emitted for completion endpoints when configured."""
        with pytest.raises(Exception) as exc_info:
            with get_openai_vcr(subdirectory_name="v1").use_cassette("completion_error.yaml"):
                model = "babbage-002"
                client = openai.OpenAI()
                client.completions.create(
                    model=model,
                    prompt="Hello world",
                    temperature=0.8,
                    n=2,
                    stop=".",
                    max_tokens=10,
                    user="ddtrace-test",
                )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createCompletion",
            model_name=model,
            model_provider="openai",
            input_messages=[{"content": "Hello world"}],
            output_messages=[{"content": ""}],
            metadata={"temperature": 0.8, "max_tokens": 10, "n": 2, "stop": ".", "user": "ddtrace-test"},
            metrics={},
            error={
                "type": "openai.AuthenticationError",
                "message": str(exc_info.value),
                "stack": spans[0].get_tag("error.stack"),
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_chat_completion_error(self, openai, openai_llmobs, test_spans):
        """Ensure erroneous llmobs records are emitted for chat completion endpoints when configured."""
        with pytest.raises(Exception) as exc_info:
            with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_error.yaml"):
                model = "gpt-3.5-turbo"
                client = openai.OpenAI()
                input_messages = multi_message_input
                client.chat.completions.create(
                    model=model, messages=input_messages, top_p=0.9, n=2, user="ddtrace-test"
                )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"content": ""}],
            metadata={"n": 2, "top_p": 0.9, "user": "ddtrace-test"},
            metrics={},
            error={
                "type": "openai.AuthenticationError",
                "message": str(exc_info.value),
                "stack": spans[0].get_tag("error.stack"),
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_chat_completion_prompt_caching(self, openai, openai_llmobs, test_spans):
        """Test that prompt caching metrics are properly captured"""
        model = "gpt-4o"
        client = openai.OpenAI()
        base_messages = [{"role": "system", "content": "You are an expert software engineer " * 200}]
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_prompt_caching_cache_write.yaml"):
            resp1 = client.chat.completions.create(
                model=model,
                messages=base_messages + [{"role": "user", "content": "What are the best practices for API design?"}],
                max_tokens=100,
                temperature=0.1,
            )
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_prompt_caching_cache_read.yaml"):
            resp2 = client.chat.completions.create(
                model=model,
                messages=base_messages + [{"role": "user", "content": "How should I structure my database schema?"}],
                max_tokens=100,
                temperature=0.1,
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp1.model,
            model_provider="openai",
            input_messages=base_messages + [{"role": "user", "content": "What are the best practices for API design?"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={"max_tokens": 100, "temperature": 0.1},
            metrics={
                "input_tokens": 1221,
                "output_tokens": 100,
                "total_tokens": 1321,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp2.model,
            model_provider="openai",
            input_messages=base_messages + [{"role": "user", "content": "How should I structure my database schema?"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={"max_tokens": 100, "temperature": 0.1},
            metrics={
                "input_tokens": 1220,
                "output_tokens": 100,
                "total_tokens": 1320,
                "cache_read_input_tokens": 1152,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_chat_completion_prompt_caching_cache_write(self, openai, openai_llmobs, test_spans):
        """Test that cache write token metrics are captured for models that report them.

        Newer OpenAI models (GPT-5.6+) report ``cache_write_tokens`` on
        ``usage.prompt_tokens_details`` for the chat completions API.
        """
        model = "gpt-5.6-sol"
        client = openai.OpenAI()
        base_messages = [{"role": "system", "content": "You are an expert software engineer " * 200}]
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_prompt_caching_5_6_cache_write.yaml"):
            resp = client.chat.completions.create(
                model=model,
                messages=base_messages + [{"role": "user", "content": "What are the best practices for API design?"}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=base_messages + [{"role": "user", "content": "What are the best practices for API design?"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metrics={
                "input_tokens": 1220,
                "output_tokens": 100,
                "total_tokens": 1320,
                "cache_read_input_tokens": 0,
                "cache_write_input_tokens": 1217,
                "reasoning_output_tokens": 100,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_embedding_string(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("embedding.yaml"):
            client = openai.OpenAI()
            resp = client.embeddings.create(input="hello world", model="text-embedding-ada-002")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            name="OpenAI.createEmbedding",
            span_kind="embedding",
            model_name=resp.model,
            model_provider="openai",
            metadata={"encoding_format": "float"},
            input_documents=[{"text": "hello world"}],
            output_value="[1 embedding(s) returned with size 1536]",
            metrics={"input_tokens": 2, "output_tokens": 0, "total_tokens": 2},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_embedding_string_array(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("embedding_string_array.yaml"):
            client = openai.OpenAI()
            resp = client.embeddings.create(input=["hello world", "hello again"], model="text-embedding-ada-002")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            name="OpenAI.createEmbedding",
            span_kind="embedding",
            model_name=resp.model,
            model_provider="openai",
            metadata={"encoding_format": "float"},
            input_documents=[{"text": "hello world"}, {"text": "hello again"}],
            output_value="[2 embedding(s) returned with size 1536]",
            metrics={"input_tokens": 4, "output_tokens": 0, "total_tokens": 4},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_embedding_token_array(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("embedding_token_array.yaml"):
            client = openai.OpenAI()
            resp = client.embeddings.create(input=[1111, 2222, 3333], model="text-embedding-ada-002")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            name="OpenAI.createEmbedding",
            span_kind="embedding",
            model_name=resp.model,
            model_provider="openai",
            metadata={"encoding_format": "float"},
            input_documents=[{"text": "[1111, 2222, 3333]"}],
            output_value="[1 embedding(s) returned with size 1536]",
            metrics={"input_tokens": 3, "output_tokens": 0, "total_tokens": 3},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_embedding_array_of_token_arrays(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("embedding_array_of_token_arrays.yaml"):
            client = openai.OpenAI()
            resp = client.embeddings.create(
                input=[[1111, 2222, 3333], [4444, 5555, 6666], [7777, 8888, 9999]], model="text-embedding-ada-002"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            name="OpenAI.createEmbedding",
            span_kind="embedding",
            model_name=resp.model,
            model_provider="openai",
            metadata={"encoding_format": "float"},
            input_documents=[
                {"text": "[1111, 2222, 3333]"},
                {"text": "[4444, 5555, 6666]"},
                {"text": "[7777, 8888, 9999]"},
            ],
            output_value="[3 embedding(s) returned with size 1536]",
            metrics={"input_tokens": 9, "output_tokens": 0, "total_tokens": 9},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 10, 0), reason="Embedding dimensions available in 1.10.0+"
    )
    def test_embedding_string_base64(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("embedding_b64.yaml"):
            client = openai.OpenAI()
            resp = client.embeddings.create(
                input="hello world", model="text-embedding-3-small", encoding_format="base64", dimensions=512
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            name="OpenAI.createEmbedding",
            span_kind="embedding",
            model_name=resp.model,
            model_provider="openai",
            metadata={"encoding_format": "base64", "dimensions": 512},
            input_documents=[{"text": "hello world"}],
            output_value="[1 embedding(s) returned]",
            metrics={"input_tokens": 2, "output_tokens": 0, "total_tokens": 2},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    def test_deepseek_as_provider(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("deepseek_completion.yaml"):
            client = openai.OpenAI(api_key="<not-a-real-key>", base_url="https://api.deepseek.com")

            client.chat.completions.create(
                model="deepseek-chat",
                messages=[
                    {"role": "system", "content": "You are a helpful assistant"},
                    {"role": "user", "content": "Hello"},
                ],
            )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert get_llmobs_span_name(spans[0]) == "Deepseek.createChatCompletion"
        assert get_llmobs_model_provider(spans[0]) == "deepseek"
        assert get_llmobs_model_name(spans[0]) == "deepseek-chat"

    def test_deepseek_streamed_reasoning_content(self, openai, openai_llmobs, test_spans):
        """Regression test for #18257 / PR #18274: streamed ``reasoning_content`` deltas
        from an OpenAI-compatible reasoning provider (DeepSeek) must be aggregated and
        surfaced on the LLM Obs span as an output message with ``role="reasoning"``.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("deepseek_streamed_reasoning_content.yaml"):
            client = openai.OpenAI(api_key="<not-a-real-key>", base_url="https://api.deepseek.com")
            resp = client.chat.completions.create(
                model="deepseek-v4-pro",
                messages=[
                    {"role": "system", "content": "You are a helpful assistant"},
                    {"role": "user", "content": "What is 17 * 23?"},
                ],
                stream=True,
                max_tokens=1024,
                extra_body={"reasoning_effort": "high", "thinking": {"type": "enabled"}},
            )
            for _ in resp:
                pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        output_messages = get_llmobs_output_messages(spans[0]) or []
        reasoning_messages = [m for m in output_messages if m.get("role") == "reasoning"]
        assert reasoning_messages, f"expected a reasoning output message, got: {output_messages}"
        assert reasoning_messages[0].get("content"), "reasoning output message had empty content"

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26), reason="Stream options only available openai >= 1.26"
    )
    def test_deepseek_streamed_cumulative_usage(self, openai, openai_llmobs, test_spans):
        """Some OpenAI-compatible providers emit a cumulative usage object on every streamed chunk
        (a running completion_tokens count that only reaches the true total on the last chunk),
        unlike OpenAI which emits a single trailing usage chunk. The span must record the final
        cumulative total, not the first usage-bearing chunk.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("deepseek_streamed_cumulative_tokens.yaml"):
            client = openai.OpenAI(api_key="<not-a-real-key>", base_url="https://api.deepseek.com")
            resp = client.chat.completions.create(
                model="deepseek-chat",
                messages=[{"role": "user", "content": "What is 17 * 23?"}],
                stream=True,
                stream_options={"include_usage": True},
            )
            for _ in resp:
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="Deepseek.createChatCompletion",
            model_name="deepseek-chat",
            model_provider="deepseek",
            input_messages=[{"role": "user", "content": "What is 17 * 23?"}],
            output_messages=[{"content": "The answer is 391.", "role": "assistant"}],
            metadata={"stream": True, "stream_options": {"include_usage": True}},
            metrics={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26), reason="Stream options only available openai >= 1.26"
    )
    def test_completion_stream_no_resp(self, openai, openai_llmobs, test_spans):
        """Test that None responses from streamed chat completions results in a finished span regardless."""
        client = openai.OpenAI()
        with mock.patch.object(client.completions, "_post", return_value=None):
            model = "ada"
            resp_model = model
            resp = client.completions.create(model=model, prompt="Hello world", stream=True)
            assert resp is None
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"content": "Hello world"}],
            output_messages=[{"content": ""}],
            metadata={"stream": True},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26), reason="Stream options only available openai >= 1.26"
    )
    def test_chat_completion_stream_prompt_caching(self, openai, openai_llmobs, test_spans):
        client = openai.OpenAI()
        """Test that prompt caching metrics are properly captured for streamed chat completions."""
        input_messages = [
            {
                "role": "system",
                "content": "you are not an expert software engineer " * 200,
            },
        ]
        request_args = {
            "model": "gpt-4o",
            "max_tokens": 100,
            "temperature": 0.1,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        with get_openai_vcr(subdirectory_name="v1").use_cassette(
            "chat_completion_stream_prompt_caching_cache_write.yaml"
        ):
            resp1 = client.chat.completions.create(
                messages=input_messages + [{"role": "user", "content": "What are the best practices for API design?"}],
                **request_args,
            )
            for chunk in resp1:
                if hasattr(chunk, "model"):
                    resp_model = chunk.model
        with get_openai_vcr(subdirectory_name="v1").use_cassette(
            "chat_completion_stream_prompt_caching_cache_read.yaml"
        ):
            resp2 = client.chat.completions.create(
                messages=input_messages + [{"role": "user", "content": "How should I structure my database schema?"}],
                **request_args,
            )
            for chunk in resp2:
                if hasattr(chunk, "model"):
                    resp_model = chunk.model

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=input_messages
            + [{"role": "user", "content": "What are the best practices for API design?"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "max_tokens": 100,
                "temperature": 0.1,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            metrics={
                "input_tokens": 1421,
                "output_tokens": 100,
                "total_tokens": 1521,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=input_messages + [{"role": "user", "content": "How should I structure my database schema?"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "max_tokens": 100,
                "temperature": 0.1,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            metrics={
                "input_tokens": 1420,
                "output_tokens": 100,
                "total_tokens": 1520,
                "cache_read_input_tokens": 1280,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 26), reason="Stream options only available openai >= 1.26"
    )
    def test_chat_stream_no_resp(self, openai, openai_llmobs, test_spans):
        """Test that None responses from streamed chat completions results in a finished span regardless."""
        client = openai.OpenAI()
        with mock.patch.object(client.chat.completions, "_post", return_value=None):
            model = "gpt-3.5-turbo"
            resp_model = model
            input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
            resp = client.chat.completions.create(
                model=model,
                messages=input_messages,
                stream=True,
                user="ddtrace-test",
                stream_options={"include_usage": False},
            )
            assert resp is None
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createChatCompletion",
            model_name=resp_model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"content": ""}],
            metadata={"stream": True, "stream_options": {"include_usage": False}, "user": "ddtrace-test"},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 6),
        reason="Streamed responses are only traced via the stream handler on openai >= 1.6",
    )
    def test_chat_completion_stream_aborted_keeps_partial_response(self, openai, openai_llmobs, test_spans):
        """A stream that errors part-way still reports the chunks it did receive.

        Throwing into the traced stream's generator reproduces a consumer-side abort (a client
        disconnect or cancellation surfacing at the `yield`). The span must be tagged as an error
        *and* carry the input messages plus whatever output arrived before the abort.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed.yaml"):
            model = "gpt-3.5-turbo"
            input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
            client = openai.OpenAI()
            resp = client.chat.completions.create(
                model=model,
                messages=input_messages,
                stream=True,
                user="ddtrace-test",
            )
            stream = iter(resp)
            partial = ""
            for _ in range(3):
                chunk = next(stream)
                partial += chunk.choices[0].delta.content or ""
            with pytest.raises(ValueError):
                stream.throw(ValueError("client went away"))

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span = spans[0]
        assert get_llmobs_span_kind(span) == "llm"
        assert get_llmobs_input_messages(span) == input_messages
        # The partial text survives the abort rather than being discarded wholesale.
        output_messages = get_llmobs_output_messages(span)
        assert len(output_messages) == 1
        assert output_messages[0]["content"] == partial
        assert partial != ""
        # Token counts fall back to the estimate computed from the partial text.
        metrics = get_llmobs_metrics(span)
        assert metrics["output_tokens"] == _est_tokens(partial)
        assert metrics["input_tokens"] > 0
        # The abort is still recorded as an error on the span.
        assert span.error == 1
        assert span.get_tag("error.type") == "builtins.ValueError"

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 6),
        reason="Streamed responses are only traced via the stream handler on openai >= 1.6",
    )
    async def test_chat_completion_async_stream_aborted_keeps_partial_response(self, openai, openai_llmobs, test_spans):
        """Async mirror of the sync partial-response-on-abort case."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed.yaml"):
            model = "gpt-3.5-turbo"
            input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
            client = openai.AsyncOpenAI()
            resp = await client.chat.completions.create(
                model=model,
                messages=input_messages,
                stream=True,
                user="ddtrace-test",
            )
            stream = resp.__aiter__()
            partial = ""
            for _ in range(3):
                chunk = await stream.__anext__()
                partial += chunk.choices[0].delta.content or ""
            with pytest.raises(ValueError):
                await stream.athrow(ValueError("client went away"))

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span = spans[0]
        assert get_llmobs_input_messages(span) == input_messages
        output_messages = get_llmobs_output_messages(span)
        assert len(output_messages) == 1
        assert output_messages[0]["content"] == partial
        assert partial != ""
        assert span.error == 1

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 6),
        reason="Streamed responses are only traced via the stream handler on openai >= 1.6",
    )
    async def test_chat_completion_async_stream_cancelled_keeps_partial_response(
        self, openai, openai_llmobs, test_spans
    ):
        """A cancelled async stream is recorded as an error and keeps whatever output arrived.

        `asyncio.CancelledError` derives from `BaseException`, so it is handled separately from
        ordinary exceptions in the shared stream handler.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_streamed.yaml"):
            model = "gpt-3.5-turbo"
            input_messages = [{"role": "user", "content": "Who won the world series in 2020?"}]
            client = openai.AsyncOpenAI()
            resp = await client.chat.completions.create(
                model=model,
                messages=input_messages,
                stream=True,
                user="ddtrace-test",
            )
            stream = resp.__aiter__()
            partial = ""
            for _ in range(3):
                chunk = await stream.__anext__()
                partial += chunk.choices[0].delta.content or ""
            with pytest.raises(asyncio.CancelledError):
                await stream.athrow(asyncio.CancelledError())

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span = spans[0]
        assert get_llmobs_input_messages(span) == input_messages
        output_messages = get_llmobs_output_messages(span)
        assert len(output_messages) == 1
        assert output_messages[0]["content"] == partial
        assert partial != ""
        assert get_llmobs_metrics(span)["output_tokens"] == _est_tokens(partial)
        assert span.error == 1

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response(self, openai, openai_llmobs, test_spans):
        """Ensure llmobs records are emitted for response endpoints when configured.

        Also ensure the llmobs records have the correct tagging including trace/span ID for trace correlation.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response.yaml"):
            model = "gpt-4.1"
            input_messages = multi_message_input
            client = openai.OpenAI()
            resp = client.responses.create(
                model=model, input=input_messages, top_p=0.9, max_output_tokens=100, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp.model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"role": "assistant", "content": output.content[0].text} for output in resp.output],
            metadata={
                "top_p": 0.9,
                "max_output_tokens": 100,
                "user": "ddtrace-test",
                "temperature": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
            },
            metrics={
                "input_tokens": 53,
                "output_tokens": 40,
                "total_tokens": 93,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_inline_image_captured_end_to_end(self, openai, openai_llmobs, test_spans):
        """The Responses API path that previously dumped the whole data URL into message text.

        Covered end to end (kwargs -> span tags -> metastruct) rather than by a direct call to the
        parser, since that leak reached customers through this full path.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response.yaml"):
            client = openai.OpenAI()
            resp = client.responses.create(
                model="gpt-4.1",
                input=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "What is in this image?"},
                            {"type": "input_image", "image_url": "data:image/png;base64,AAECAw=="},
                        ],
                    }
                ],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        messages = _get_llmobs_data_metastruct(spans[0])["meta"]["input"]["messages"]
        assert messages == [
            {
                "role": "user",
                "content": "What is in this image?",
                "image_parts": [{"mime_type": "image/png", "content": "AAECAw=="}],
            }
        ]
        assert resp.output  # the cassette response still flows through untouched

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_stream_tokens(self, openai, openai_llmobs, test_spans):
        """Assert that streamed token chunk extraction logic works when options are not explicitly passed from user."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_stream.yaml"):
            model = "gpt-4.1"
            resp_model = model
            input_messages = "Hello world"
            expected_completion = "Hello! 🌍 How can I assist you today?"
            client = openai.OpenAI()
            resp = client.responses.create(model=model, input=input_messages, stream=True)
            for chunk in resp:
                resp_response = getattr(chunk, "response", {})
                resp_model = getattr(resp_response, "model", "")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"content": input_messages, "role": "user"}],
            output_messages=[{"role": "assistant", "content": expected_completion}],
            metadata={
                "stream": True,
                "temperature": 1.0,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
            },
            metrics={
                "input_tokens": 9,
                "output_tokens": 12,
                "total_tokens": 21,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_stream_aborted_keeps_partial_response(self, openai, openai_llmobs, test_spans):
        """A Responses API stream that errors part-way still produces an annotated LLM span.

        The Responses path salvages the most recent whole `response` snapshot rather than
        accumulating `output_text.delta` events, so a mid-stream abort recovers the request input
        but not the partial output text. Before this was fixed the span had no annotations at all:
        the token-estimation fallback tried to iterate the pydantic snapshot and raised, taking
        every tag with it.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_stream.yaml"):
            client = openai.OpenAI()
            resp = client.responses.create(model="gpt-4.1", input="Hello world", stream=True)
            stream = iter(resp)
            for _ in range(5):
                next(stream)
            with pytest.raises(ValueError):
                stream.throw(ValueError("client went away"))

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span = spans[0]
        assert get_llmobs_span_kind(span) == "llm"
        assert get_llmobs_input_messages(span) == [{"content": "Hello world", "role": "user"}]
        assert span.error == 1
        assert span.get_tag("error.type") == "builtins.ValueError"

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_stream_incomplete(self, openai, openai_llmobs, test_spans):
        client = openai.OpenAI()
        request_args = {
            "model": "gpt-4o",
            "max_output_tokens": 16,
            "temperature": 0.1,
            "stream": True,
        }
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_stream_incomplete.yaml"):
            resp1 = client.responses.create(
                input="Give me a multi paragraph narrative on the life of a car",
                **request_args,
            )
            for chunk in resp1:
                if hasattr(chunk, "response") and hasattr(chunk.response, "model"):
                    resp_model = chunk.response.model
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"content": "Give me a multi paragraph narrative on the life of a car", "role": "user"}],
            output_messages=[
                {
                    "role": "assistant",
                    "content": "In the bustling city of Detroit, a sleek, metallic blue sedan rolled off the",
                }
            ],
            metadata={
                "max_output_tokens": 16,
                "temperature": 0.1,
                "stream": True,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
            },
            metrics={
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_function_call(self, openai, openai_llmobs, test_spans, snapshot_tracer):
        """Test that function call response calls are recorded as LLMObs events correctly."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_function_call.yaml"):
            model = "gpt-4.1"
            client = openai.OpenAI()
            input_messages = "What is the weather like in Boston today?"
            resp = client.responses.create(
                tools=response_tool_function, model=model, input=input_messages, tool_choice="auto"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": input_messages}],
            output_messages=response_tool_function_expected_output,
            metadata={
                "tool_choice": "auto",
                "temperature": 1.0,
                "top_p": 1.0,
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
            },
            metrics={
                "input_tokens": 75,
                "output_tokens": 23,
                "total_tokens": 98,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tool_definitions=[
                {
                    "name": "get_current_weather",
                    "description": "Get the current weather in a given location",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "location": {
                                "type": "string",
                                "description": "The city and state, e.g. San Francisco, CA",
                            },
                            "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
                        },
                        "required": ["location", "unit"],
                    },
                }
            ],
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_function_call_stream(self, openai, openai_llmobs, test_spans, snapshot_tracer):
        """Test that Response tool calls are recorded as LLMObs events correctly."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_function_call_streamed.yaml"):
            model = "gpt-4.1"
            input_messages = "What is the weather like in Boston today?"
            client = openai.OpenAI()
            resp = client.responses.create(
                tools=response_tool_function,
                model=model,
                input=input_messages,
                user="ddtrace-test",
                stream=True,
            )
            for chunk in resp:
                if hasattr(chunk, "response") and hasattr(chunk.response, "model"):
                    resp_model = chunk.response.model
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": input_messages}],
            output_messages=response_tool_function_expected_output_streamed,
            metadata={
                "temperature": 1.0,
                "top_p": 1.0,
                "user": "ddtrace-test",
                "stream": True,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
            },
            tool_definitions=[
                {
                    "name": "get_current_weather",
                    "description": "Get the current weather in a given location",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "location": {
                                "type": "string",
                                "description": "The city and state, e.g. San Francisco, CA",
                            },
                            "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
                        },
                        "required": ["location", "unit"],
                    },
                }
            ],
            metrics={
                "input_tokens": 75,
                "output_tokens": 23,
                "total_tokens": 98,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (3, 26), reason="Decisions API only available openai >= 3.26"
    )
    def test_decision(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("decision.yaml"):
            client = openai.OpenAI()
            client.decisions.create(model="gpt-6-luna", input=DECISION_INPUT, questions=DECISION_QUESTIONS)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createDecision",
            model_name="gpt-6-luna",
            model_provider="openai",
            input_messages=[{"content": DECISION_EXPECTED_INPUT_JSON, "role": "user"}],
            output_messages=[{"content": DECISION_EXPECTED_OUTPUT_JSON, "role": "assistant"}],
            metrics={
                "input_tokens": 534,
                "output_tokens": 0,
                "total_tokens": 534,
                "cache_read_input_tokens": 0,
                "cache_write_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.openai",
                "integration": "openai",
                "decision_provider": "openai",
            },
        )
        metadata = get_llmobs_metadata(spans[0]) or {}
        assert "decisions" not in metadata
        assert "questions" not in metadata

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (3, 26), reason="Decisions API only available openai >= 3.26"
    )
    def test_decision_generator_args(self, openai, openai_llmobs, test_spans):
        """Generator questions and input are consumed by the SDK, so they must be captured before the request."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("decision.yaml"):
            client = openai.OpenAI()
            client.decisions.create(
                model="gpt-6-luna",
                input=(m for m in [{"role": "user", "content": DECISION_INPUT}]),
                questions=(q for q in DECISION_QUESTIONS),
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        request, _ = _decision_io(spans[0])
        assert request == {
            "model": "gpt-6-luna",
            "input": [{"role": "user", "content": DECISION_INPUT}],
            "questions": DECISION_QUESTIONS,
        }

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (3, 26), reason="Decisions API only available openai >= 3.26"
    )
    async def test_decision_async(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("decision.yaml"):
            client = openai.AsyncOpenAI()
            await client.decisions.create(model="gpt-6-luna", input=DECISION_INPUT, questions=DECISION_QUESTIONS)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createDecision",
            model_name="gpt-6-luna",
            model_provider="openai",
            input_messages=[{"content": DECISION_EXPECTED_INPUT_JSON, "role": "user"}],
            output_messages=[{"content": DECISION_EXPECTED_OUTPUT_JSON, "role": "assistant"}],
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.openai",
                "integration": "openai",
                "decision_provider": "openai",
            },
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (3, 26), reason="Decisions API only available openai >= 3.26"
    )
    def test_decision_request_fields_and_parts(self, openai, openai_llmobs, test_spans):
        """Known request fields in extra_body and every input part are recorded; other extra_body fields are not."""
        decision_input = [
            {"role": "developer", "content": "Route support tickets."},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": DECISION_INPUT},
                    {"type": "input_json", "data": {"plan": "pro", "seats": 50}},
                    {"type": "input_image", "image_url": DECISION_IMAGE_URL},
                    {"type": "input_image", "image_url": "https://example.com/receipt.png"},
                ],
            },
            {"type": "custom_tool_call", "call_id": "call_1", "name": "lookup", "input": "acct 42"},
            {"type": "custom_tool_call_output", "call_id": "call_1", "output": "two charges on 2026-10-01"},
        ]
        with get_openai_vcr(subdirectory_name="v1").use_cassette("decision.yaml"):
            client = openai.OpenAI()
            client.decisions.create(
                model="gpt-6-luna",
                input=decision_input,
                questions=DECISION_QUESTIONS,
                extra_body={"prompt_cache_key": "tickets", "safety_identifier": "user-1", "provider_token": "secret"},
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        request, response = _decision_io(spans[0])
        decision_input[1]["content"][2]["image_url"] = "([IMAGE DETECTED])"
        assert request == {
            "model": "gpt-6-luna",
            "input": decision_input,
            "questions": DECISION_QUESTIONS,
            "prompt_cache_key": "tickets",
            "safety_identifier": "user-1",
        }
        assert response == DECISION_EXPECTED_OUTPUT
        image_parts = get_llmobs_input_messages(spans[0])[0]["image_parts"]
        assert len(image_parts) == 1

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (3, 26), reason="Decisions API only available openai >= 3.26"
    )
    def test_decision_images_only_from_image_parts(self, openai, openai_llmobs, test_spans):
        """Only input_image parts are read as images, also in SDK models; text and input_json data stay as sent."""
        pydantic = pytest.importorskip("pydantic")

        class InputImage(pydantic.BaseModel):
            type: str
            image_url: str

        questions = [{"type": "predicate", "name": "log_line", "instructions": "data: is this a log line?"}]
        decision_input = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "data: customer reports a duplicate charge"},
                    {"type": "input_text", "text": DECISION_IMAGE_URL},
                    InputImage(type="input_image", image_url=DECISION_IMAGE_URL),
                    {"type": "input_image", "image_url": {"url": DECISION_IMAGE_URL}},
                    {"type": "input_json", "data": {"type": "input_image", "image_url": DECISION_IMAGE_URL}},
                    {"type": "input_json", "data": {"type": "input_image", "count": 3}},
                ],
            }
        ]
        with get_openai_vcr(subdirectory_name="v1").use_cassette("decision.yaml"):
            client = openai.OpenAI()
            client.decisions.create(model="gpt-6-luna", input=decision_input, questions=questions)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        request, _ = _decision_io(spans[0])
        assert request == {
            "model": "gpt-6-luna",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "data: customer reports a duplicate charge"},
                        {"type": "input_text", "text": DECISION_IMAGE_URL},
                        {"type": "input_image", "image_url": "([IMAGE DETECTED])"},
                        {"type": "input_image", "image_url": "([IMAGE DETECTED])"},
                        {"type": "input_json", "data": {"type": "input_image", "image_url": DECISION_IMAGE_URL}},
                        {"type": "input_json", "data": {"type": "input_image", "count": 3}},
                    ],
                }
            ],
            "questions": questions,
        }
        assert len(get_llmobs_input_messages(spans[0])[0]["image_parts"]) == 2

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (3, 26), reason="Decisions API only available openai >= 3.26"
    )
    def test_decision_error(self, openai, openai_llmobs, test_spans):
        with pytest.raises(openai.AuthenticationError):
            with get_openai_vcr(subdirectory_name="v1").use_cassette("decision_error.yaml"):
                client = openai.OpenAI()
                client.decisions.create(model="gpt-6-luna", input=DECISION_INPUT, questions=DECISION_QUESTIONS)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        span_data = _get_llmobs_data_metastruct(spans[0])
        assert_llmobs_span_data(
            span_data,
            span_kind="llm",
            name="OpenAI.createDecision",
            model_name="gpt-6-luna",
            model_provider="openai",
            input_messages=[{"content": DECISION_EXPECTED_INPUT_JSON, "role": "user"}],
            output_messages=[{"content": ""}],
            error=mock.ANY,
            tags={
                "ml_app": "<ml-app-name>",
                "service": "tests.contrib.openai",
                "integration": "openai",
                "decision_provider": "openai",
            },
        )
        assert spans[0].error == 1

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_error(self, openai, openai_llmobs, test_spans, snapshot_tracer):
        """Ensure erroneous llmobs records are emitted for response function call stream endpoints when configured."""
        with pytest.raises(Exception) as exc_info:
            with get_openai_vcr(subdirectory_name="v1").use_cassette("response_error.yaml"):
                model = "gpt-4.1"
                client = openai.OpenAI()
                input_messages = "Hello world"
                client.responses.create(model=model, input=input_messages, user="ddtrace-test")
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=model,
            model_provider="openai",
            input_messages=[{"content": input_messages, "role": "user"}],
            output_messages=[{"content": ""}],
            metadata={"user": "ddtrace-test"},
            metrics={},
            error={
                "type": "openai.AuthenticationError",
                "message": str(exc_info.value),
                "stack": spans[0].get_tag("error.stack"),
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    async def test_response_async(self, openai, openai_llmobs, test_spans):
        input_messages = multi_message_input
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response.yaml"):
            model = "gpt-4.1"
            input_messages = multi_message_input
            client = openai.AsyncOpenAI()
            resp = await client.responses.create(model=model, input=input_messages, top_p=0.9, max_output_tokens=100)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp.model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=[{"role": "assistant", "content": output.content[0].text} for output in resp.output],
            metadata={
                "temperature": 1.0,
                "max_output_tokens": 100,
                "top_p": 0.9,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
                "user": "ddtrace-test",
            },
            metrics={
                "input_tokens": 53,
                "output_tokens": 40,
                "total_tokens": 93,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_responses_prompt_caching(self, openai, openai_llmobs, test_spans):
        client = openai.OpenAI()
        """Test that prompt caching metrics are properly captured for responses API"""
        model = "gpt-4o"
        base_input = "hello " * 1500
        with get_openai_vcr(subdirectory_name="v1").use_cassette("responses_prompt_caching_cache_write.yaml"):
            resp1 = client.responses.create(
                model=model,
                input=base_input + " count from 1 to 3",
                max_output_tokens=100,
                temperature=0.1,
                user="ddtrace-test",
            )
        with get_openai_vcr(subdirectory_name="v1").use_cassette("responses_prompt_caching_cache_read.yaml"):
            resp2 = client.responses.create(
                model=model,
                input=base_input + " count from 2 to 4",
                max_output_tokens=100,
                temperature=0.1,
                user="ddtrace-test",
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp1.model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": base_input + " count from 1 to 3"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "max_output_tokens": 100,
                "temperature": 0.1,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
                "user": "ddtrace-test",
            },
            metrics={
                "input_tokens": 1515,
                "output_tokens": 14,
                "total_tokens": 1529,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp2.model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": base_input + " count from 2 to 4"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "max_output_tokens": 100,
                "temperature": 0.1,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
                "user": "ddtrace-test",
            },
            metrics={
                "input_tokens": 1515,
                "output_tokens": 8,
                "total_tokens": 1523,
                "cache_read_input_tokens": 1390,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_responses_prompt_caching_cache_write(self, openai, openai_llmobs, test_spans):
        """Test that cache write token metrics are captured for the responses API.

        Newer OpenAI models (GPT-5.6+) report cache_write_tokens on usage.input_tokens_details for the
        responses API, split by cache TTL in cache_write_tokens_details. The openai SDK does not type
        prompt_cache_options yet, so it is sent through extra_body.
        """
        client = openai.OpenAI()
        model = "gpt-5.6-sol"
        base_instructions = "You are an expert software engineer " * 200
        with get_openai_vcr(subdirectory_name="v1").use_cassette("responses_prompt_caching_5_6_cache_write_ttl.yaml"):
            resp = client.responses.create(
                model=model,
                instructions=base_instructions,
                input="What are the best practices for API design?",
                max_output_tokens=100,
                extra_body={"prompt_cache_options": {"ttl": "12h"}},
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp.model,
            model_provider="openai",
            metrics={
                "input_tokens": 1220,
                "output_tokens": 100,
                "total_tokens": 1320,
                "cache_read_input_tokens": 0,
                "cache_write_input_tokens": 1217,
                "ephemeral_30m_input_tokens": 0,
                "ephemeral_12h_input_tokens": 1217,
                "reasoning_output_tokens": 62,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_responses_stream_prompt_caching(self, openai, openai_llmobs, test_spans):
        client = openai.OpenAI()
        """Test that prompt caching metrics are properly captured for streamed responses API"""
        base_input = "hello " * 1500
        request_args = {
            "model": "gpt-4o",
            "max_output_tokens": 100,
            "temperature": 0.1,
            "stream": True,
        }
        with get_openai_vcr(subdirectory_name="v1").use_cassette("responses_stream_prompt_caching_cache_write.yaml"):
            resp1 = client.responses.create(
                input=base_input + " count from 1 to 3",
                **request_args,
            )
            for chunk in resp1:
                if hasattr(chunk, "response") and hasattr(chunk.response, "model"):
                    resp_model = chunk.response.model
        with get_openai_vcr(subdirectory_name="v1").use_cassette("responses_stream_prompt_caching_cache_read.yaml"):
            resp2 = client.responses.create(
                input=base_input + " count from 2 to 4",
                **request_args,
            )
            for chunk in resp2:
                if hasattr(chunk, "response") and hasattr(chunk.response, "model"):
                    resp_model = chunk.response.model

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": base_input + " count from 1 to 3"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "max_output_tokens": 100,
                "temperature": 0.1,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
                "stream": True,
            },
            metrics={
                "input_tokens": 1515,
                "output_tokens": 14,
                "total_tokens": 1529,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[1]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp_model,
            model_provider="openai",
            input_messages=[{"role": "user", "content": base_input + " count from 2 to 4"}],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "max_output_tokens": 100,
                "temperature": 0.1,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}},
                "stream": True,
            },
            metrics={
                "input_tokens": 1515,
                "output_tokens": 8,
                "total_tokens": 1523,
                "cache_read_input_tokens": 1390,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_responses_reasoning_stream(self, openai, openai_llmobs, test_spans):
        client = openai.OpenAI(base_url="http://127.0.0.1:9126/vcr/openai")

        stream = client.responses.create(
            input="If one plus a number is 10, what is the number?",
            model="o4-mini",
            reasoning={"effort": "medium", "summary": "detailed"},
            stream=True,
        )

        for event in stream:
            pass

        # special assertion on rough reasoning content
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        output_messages = get_llmobs_output_messages(spans[0])
        reasoning_content = json.loads(output_messages[0]["content"])
        assistant_content = output_messages[1]["content"]
        assert reasoning_content["summary"] is not None
        assert assistant_content == "The number is 9, since 1 + x = 10 ⇒ x = 10 − 1 = 9."

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_responses_tool_message_input(self, openai, openai_llmobs, test_spans):
        client = openai.OpenAI(base_url="http://127.0.0.1:9126/vcr/openai")

        client.responses.create(
            input=[
                {"role": "user", "content": "What's the weather like in San Francisco?"},
                {
                    "type": "function_call",
                    "call_id": "call_123",
                    "name": "get_weather",
                    "arguments": '{"location": "San Francisco, CA"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_123",
                    "output": '{"temperature": "72°F", "conditions": "sunny", "humidity": "65%"}',
                },
            ],
            model="gpt-4.1",
            temperature=0,
        )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert (
            get_llmobs_input_messages(spans[0])[2]["tool_results"][0]["result"]
            == '{"temperature": "72°F", "conditions": "sunny", "humidity": "65%"}'
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 92), reason="Parse method only available in openai >= 1.92"
    )
    def test_chat_completion_parse(self, openai, openai_llmobs, test_spans):
        from pydantic import BaseModel

        class Step(BaseModel):
            explanation: str
            output: str

        class MathResponse(BaseModel):
            steps: list[Step]
            final_answer: str

        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_parse.yaml"):
            client = openai.OpenAI()
            resp = client.chat.completions.parse(
                model="gpt-4o-2024-08-06",
                messages=[
                    {"role": "system", "content": "You are a helpful math tutor."},
                    {"role": "user", "content": "solve 8x + 31 = 2"},
                ],
                response_format=MathResponse,
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.parseChatCompletion",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[
                {"role": "system", "content": "You are a helpful math tutor."},
                {"role": "user", "content": "solve 8x + 31 = 2"},
            ],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={"response_format": "MathResponse"},
            metrics={
                "input_tokens": 127,
                "output_tokens": 93,
                "total_tokens": 220,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 92), reason="Parse method only available in openai >= 1.92"
    )
    def test_response_parse(self, openai, openai_llmobs, test_spans):
        from pydantic import BaseModel

        class Step(BaseModel):
            explanation: str
            output: str

        class MathResponse(BaseModel):
            steps: list[Step]
            final_answer: str

        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_parse.yaml"):
            client = openai.OpenAI()
            resp = client.responses.parse(
                model="gpt-4o-2024-08-06",
                input="solve 8x + 31 = 2",
                text_format=MathResponse,
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.parseResponse",
            model_name=resp.model,
            model_provider="openai",
            input_messages=[
                {"role": "user", "content": "solve 8x + 31 = 2"},
            ],
            output_messages=[{"role": "assistant", "content": mock.ANY}],
            metadata={
                "temperature": 1.0,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {
                    "format": {
                        "name": "MathResponse",
                        "schema_": mock.ANY,
                        "type": "json_schema",
                        "strict": True,
                    },
                    "verbosity": "medium",
                },
            },
            metrics={
                "input_tokens": 113,
                "output_tokens": 99,
                "total_tokens": 212,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 0,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_server_tool_usage(self, openai, openai_llmobs, test_spans):
        """Web searches come from tool_usage.web_search.num_requests; file searches from file_search_call items."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_server_tool_usage.yaml"):
            client = openai.OpenAI()
            client.responses.create(
                model="gpt-4.1",
                tools=[{"type": "web_search"}, {"type": "file_search", "vector_store_ids": [SERVER_TOOL_VECTOR_STORE]}],
                input=SERVER_TOOL_PROMPT,
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_provider="openai",
            metrics={"web_search_count": 1, "storage_search_count": 1},
            output_messages=_server_tool_output_messages(
                "latest released version of requests Python package PyPI",
                ["holiday policy", "company holiday policy", "leave policy", "paid holidays", "vacation policy"],
            ),
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_server_tool_usage_stream(self, openai, openai_llmobs, test_spans):
        """tool_usage arrives on the response.completed event of a streamed response."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_server_tool_usage_stream.yaml"):
            client = openai.OpenAI()
            stream = client.responses.create(
                model="gpt-4.1",
                tools=[{"type": "web_search"}, {"type": "file_search", "vector_store_ids": [SERVER_TOOL_VECTOR_STORE]}],
                input=SERVER_TOOL_PROMPT,
                stream=True,
            )
            for _ in stream:
                pass
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_provider="openai",
            metrics={"web_search_count": 1, "storage_search_count": 1},
            output_messages=_server_tool_output_messages(
                "latest released version of Python package requests on PyPI",
                ["holiday policy", "company holiday policy", "paid holidays", "paid time off", "PTO"],
            ),
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 80),
        reason="Full OpenAI MCP support only available with openai >= 1.80",
    )
    @mock.patch("openai._base_client.SyncAPIClient.post")
    def test_response_mcp_tool_call(self, mock_response_post, openai, openai_llmobs, test_spans):
        mock_response_post.return_value = mock_response_mcp_tool_call()

        client = openai.OpenAI()
        client.responses.create(
            model="gpt-5",
            tools=[
                {
                    "type": "mcp",
                    "server_label": "dice_roller",
                    "server_description": "Public dice-roller MCP server for testing.",
                    "server_url": "https://dice-rolling-mcp.vercel.app/sse",
                    "require_approval": "never",
                },
            ],
            input="Roll 2d4+1",
        )

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 2

        response_span = spans[0]
        tool_span = spans[1]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            name="MCP Client Tool Call: dice_roll",
            input_value=safe_json(
                {"notation": "2d4+1", "label": "2d4+1 roll", "verbose": True},
                ensure_ascii=False,
            ),
            output_value="You rolled 2d4+1 for 2d4+1 roll:\n🎲 Total: 8\n📊 Breakdown: 2d4:[3,4] + 1",
            metadata={"tool_id": "mcp_0f873afd7ff4f5b30168ffa1f7ddec81a0a114abda192da6b3"},
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )
        assert tool_span.parent_id == response_span.span_id

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(response_span),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name="gpt-5-2025-08-07",
            model_provider="openai",
            input_messages=[{"role": "user", "content": "Roll 2d4+1"}],
            output_messages=[
                {
                    "role": "reasoning",
                    "content": (
                        '{"encrypted_content": null, '
                        '"id": "rs_0f873afd7ff4f5b30168ffa1f5d91c81a0890e78a4873fbc1b", '
                        '"summary": []}'
                    ),
                },
                {
                    "tool_calls": [
                        {
                            "name": "dice_roll",
                            "type": "mcp_call",
                            "tool_id": "mcp_0f873afd7ff4f5b30168ffa1f7ddec81a0a114abda192da6b3",
                            "arguments": {"notation": "2d4+1", "label": "2d4+1 roll", "verbose": True},
                        }
                    ],
                    "tool_results": [
                        {
                            "name": "dice_roll",
                            "type": "mcp_tool_result",
                            "tool_id": "mcp_0f873afd7ff4f5b30168ffa1f7ddec81a0a114abda192da6b3",
                            "result": "You rolled 2d4+1 for 2d4+1 roll:\n🎲 Total: 8\n📊 Breakdown: 2d4:[3,4] + 1",
                        }
                    ],
                    "role": "assistant",
                },
                {"role": "assistant", "content": "You rolled 2d4+1:\n- Total: 8\n- Breakdown: 2d4 → [3, 4] + 1"},
            ],
            metadata={
                "temperature": 1.0,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}, "verbosity": "medium"},
            },
            metrics={
                "input_tokens": 642,
                "output_tokens": 206,
                "total_tokens": 848,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 128,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
            tool_definitions=[
                {
                    "name": "dice_roll",
                    "description": (
                        "Roll dice using standard notation. IMPORTANT: For D&D advantage use '2d20kh1' (NOT '2d20')"
                    ),
                    "schema": {
                        "type": "object",
                        "properties": {
                            "notation": {
                                "type": "string",
                                "description": (
                                    'Dice notation. Examples: "1d20+5" (basic), "2d20kh1" (advantage), '
                                    '"2d20kl1" (disadvantage), "4d6kh3" (stats), "3d6!" (exploding), '
                                    '"4d6r1" (reroll 1s), "5d10>7" (successes)'
                                ),
                            },
                            "label": {
                                "type": "string",
                                "description": 'Optional label e.g., "Attack roll", "Fireball damage"',
                            },
                            "verbose": {
                                "type": "boolean",
                                "description": "Show detailed breakdown of individual dice results",
                            },
                        },
                        "required": ["notation"],
                        "additionalProperties": False,
                        "$schema": "http://json-schema.org/draft-07/schema#",
                    },
                }
            ],
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 87),
        reason="Reusable prompts only available in openai >= 1.87",
    )
    def test_response_with_prompt_tracking(self, openai, openai_llmobs, test_spans):
        """Test that prompt metadata (id, version, variables) is captured for reusable prompts."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_with_prompt.yaml"):
            client = openai.OpenAI()
            client.responses.create(
                prompt={
                    "id": "pmpt_690b24669d8c81948acc0e98da10e6490190feb3a62eee0b",
                    "version": "4",
                    "variables": {"question": "What is machine learning?"},
                }
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_prompt_tracking(
            span_event=_get_llmobs_data_metastruct(spans[0]),
            prompt_id="pmpt_690b24669d8c81948acc0e98da10e6490190feb3a62eee0b",
            prompt_version="4",
            variables={"question": "What is machine learning?"},
            expected_chat_template=[
                {"role": "developer", "content": "Direct & Conversational tone"},
                {"role": "user", "content": "You are a helpful assistant. Please answer this question: {{question}}"},
            ],
            expected_messages=[
                {"role": "developer", "content": "Direct & Conversational tone"},
                {
                    "role": "user",
                    "content": "You are a helpful assistant. Please answer this question: What is machine learning?",
                },
            ],
        )

    def test_chat_completion_managed_prompt_auto_tracking(self, openai, openai_llmobs, test_spans):
        """A managed prompt rendered with .format() and passed straight into chat.completions.create
        auto-tags the resulting LLM span, with no annotation_context.
        """
        with mock_api(200, CHAT_PROMPT_RESPONSE):
            prompt = LLMObs.get_prompt("assistant")
        messages = prompt.format(persona="helpful assistant", question="What is Python?")

        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion.yaml"):
            client = openai.OpenAI()
            client.chat.completions.create(model="gpt-3.5-turbo", messages=messages)

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_prompt_tracking(
            span_event=_get_llmobs_data_metastruct(spans[0]),
            prompt_id="assistant",
            prompt_version="v2",
            variables={"persona": "helpful assistant", "question": "What is Python?"},
            expected_chat_template=CHAT_PROMPT_RESPONSE["template"],
            expected_messages=[
                {"role": "system", "content": "You are helpful assistant."},
                {"role": "user", "content": "What is Python?"},
            ],
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 87),
        reason="Reusable prompts only available in openai >= 1.87",
    )
    def test_response_with_mixed_input_prompt_tracking_url_stripped(self, openai, openai_llmobs, test_spans):
        """Test default behavior: image_url is stripped, file_id is preserved."""
        from openai.types.responses import ResponseInputFile
        from openai.types.responses import ResponseInputImage
        from openai.types.responses import ResponseInputText

        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_with_mixed_prompt_url_stripped.yaml"):
            client = openai.OpenAI()
            client.responses.create(
                prompt={
                    "id": "pmpt_69201db75c4c81959c01ea6987ab023c070192cd2843dec0",
                    "version": "2",
                    "variables": {
                        "user_message": ResponseInputText(type="input_text", text="Analyze these images and document"),
                        "user_image_1": ResponseInputImage(
                            type="input_image",
                            image_url="https://raw.githubusercontent.com/github/explore/main/topics/python/python.png",
                            detail="auto",
                        ),
                        "user_file": ResponseInputFile(
                            type="input_file",
                            file_url="https://www.berkshirehathaway.com/letters/2024ltr.pdf",
                        ),
                        "user_image_2": ResponseInputImage(
                            type="input_image",
                            file_id="file-BCuhT1HQ24kmtsuuzF1mh2",
                            detail="auto",
                        ),
                    },
                },
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_prompt_tracking(
            span_event=_get_llmobs_data_metastruct(spans[0]),
            prompt_id="pmpt_69201db75c4c81959c01ea6987ab023c070192cd2843dec0",
            prompt_version="2",
            variables={
                "user_message": "Analyze these images and document",
                "user_image_1": "https://raw.githubusercontent.com/github/explore/main/topics/python/python.png",
                "user_file": "https://www.berkshirehathaway.com/letters/2024ltr.pdf",
                "user_image_2": "file-BCuhT1HQ24kmtsuuzF1mh2",
            },
            expected_chat_template=[
                {
                    "role": "user",
                    "content": (
                        "Analyze the following content from the user:\n\n"
                        "Text message: {{user_message}}\n"
                        "Image reference 1: [image]\n"
                        "Document reference: {{user_file}}\n"
                        "Image reference 2: {{user_image_2}}\n\n"
                        "Please provide a comprehensive analysis."
                    ),
                }
            ],
            expected_messages=[
                {
                    "role": "user",
                    "content": (
                        "Analyze the following content from the user:\n\n"
                        "Text message: Analyze these images and document\n"
                        "Image reference 1: [image]\n"
                        "Document reference: https://www.berkshirehathaway.com/letters/2024ltr.pdf\n"
                        "Image reference 2: file-BCuhT1HQ24kmtsuuzF1mh2\n\n"
                        "Please provide a comprehensive analysis."
                    ),
                }
            ],
            prompt_multimodal=True,
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 87),
        reason="Reusable prompts only available in openai >= 1.87",
    )
    def test_response_with_mixed_input_prompt_tracking_url_preserved(self, openai, openai_llmobs, test_spans):
        """Test with include parameter: image_url is preserved."""
        from openai.types.responses import ResponseInputFile
        from openai.types.responses import ResponseInputImage
        from openai.types.responses import ResponseInputText

        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_with_mixed_prompt_url_preserved.yaml"):
            client = openai.OpenAI()
            client.responses.create(
                include=["message.input_image.image_url"],
                prompt={
                    "id": "pmpt_69201db75c4c81959c01ea6987ab023c070192cd2843dec0",
                    "version": "2",
                    "variables": {
                        "user_message": ResponseInputText(type="input_text", text="Analyze these images and document"),
                        "user_image_1": ResponseInputImage(
                            type="input_image",
                            image_url="https://raw.githubusercontent.com/github/explore/main/topics/python/python.png",
                            detail="auto",
                        ),
                        "user_file": ResponseInputFile(
                            type="input_file",
                            file_url="https://www.berkshirehathaway.com/letters/2024ltr.pdf",
                        ),
                        "user_image_2": ResponseInputImage(
                            type="input_image",
                            file_id="file-BCuhT1HQ24kmtsuuzF1mh2",
                            detail="auto",
                        ),
                    },
                },
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        assert_prompt_tracking(
            span_event=_get_llmobs_data_metastruct(spans[0]),
            prompt_id="pmpt_69201db75c4c81959c01ea6987ab023c070192cd2843dec0",
            prompt_version="2",
            variables={
                "user_message": "Analyze these images and document",
                "user_image_1": "https://raw.githubusercontent.com/github/explore/main/topics/python/python.png",
                "user_file": "https://www.berkshirehathaway.com/letters/2024ltr.pdf",
                "user_image_2": "file-BCuhT1HQ24kmtsuuzF1mh2",
            },
            expected_chat_template=[
                {
                    "role": "user",
                    "content": (
                        "Analyze the following content from the user:\n\n"
                        "Text message: {{user_message}}\n"
                        "Image reference 1: {{user_image_1}}\n"
                        "Document reference: {{user_file}}\n"
                        "Image reference 2: {{user_image_2}}\n\n"
                        "Please provide a comprehensive analysis."
                    ),
                }
            ],
            expected_messages=[
                {
                    "role": "user",
                    "content": (
                        "Analyze the following content from the user:\n\n"
                        "Text message: Analyze these images and document\n"
                        "Image reference 1: "
                        "https://raw.githubusercontent.com/github/explore/main/topics/python/python.png\n"
                        "Document reference: https://www.berkshirehathaway.com/letters/2024ltr.pdf\n"
                        "Image reference 2: file-BCuhT1HQ24kmtsuuzF1mh2\n\n"
                        "Please provide a comprehensive analysis."
                    ),
                }
            ],
            prompt_multimodal=True,
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 66), reason="Response options only available openai >= 1.66"
    )
    def test_response_reasoning_tokens(self, openai, openai_llmobs, test_spans):
        """Test that reasoning tokens are captured in response endpoints."""
        with get_openai_vcr(subdirectory_name="v1").use_cassette("response_reasoning_tokens.yaml"):
            model = "gpt-5-mini"
            input_messages = multi_message_input
            client = openai.OpenAI()
            resp = client.responses.create(
                model=model, input=input_messages, max_output_tokens=500, user="ddtrace-test"
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1

        # Extract output messages including reasoning items
        output_messages = []
        for output in resp.output:
            if output.type == "reasoning":
                # Extract both reasoning and assistant messages
                reasoning_content = {
                    "summary": output.summary if hasattr(output, "summary") else [],
                    "encrypted_content": output.encrypted_content if hasattr(output, "encrypted_content") else "",
                    "id": output.id if hasattr(output, "id") else "",
                }
                output_messages.append({"role": "reasoning", "content": safe_json(reasoning_content)})
            elif output.type == "message":
                output_messages.append({"role": "assistant", "content": output.content[0].text})

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            name="OpenAI.createResponse",
            model_name=resp.model,
            model_provider="openai",
            input_messages=input_messages,
            output_messages=output_messages,
            metadata={
                "max_output_tokens": 500,
                "user": "ddtrace-test",
                "temperature": 1.0,
                "top_p": 1.0,
                "tool_choice": "auto",
                "truncation": "disabled",
                "text": {"format": {"type": "text"}, "verbosity": "medium"},
            },
            metrics={
                "input_tokens": 54,
                "output_tokens": 164,
                "total_tokens": 218,
                "cache_read_input_tokens": 0,
                "reasoning_output_tokens": 128,
            },
            tags={"ml_app": "<ml-app-name>", "service": "tests.contrib.openai", "integration": "openai"},
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    def test_deferred_tool_schema_stripped_in_span(self, openai, openai_llmobs, test_spans):
        """Regression test: deferred tools (defer_loading=True) should have description and schema
        stripped from LLMObs spans to avoid inflating payload size. Non-deferred tools keep their
        full definitions.
        """
        deferred_tool = {
            "type": "function",
            "function": {
                "name": "search_logs",
                "description": "Search Datadog logs",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "Search query"}},
                    "required": ["query"],
                },
            },
            "defer_loading": True,
        }
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_tool_call.yaml"):
            model = "gpt-3.5-turbo"
            client = openai.OpenAI()
            client.chat.completions.create(
                tools=[chat_completion_custom_functions[0], deferred_tool],
                model=model,
                messages=[{"role": "user", "content": chat_completion_input_description}],
                user="ddtrace-test",
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            tool_definitions=[
                EXPECTED_TOOL_DEFINITIONS[0],
                {"name": "search_logs", "description": "", "schema": {}},
            ],
        )

    @pytest.mark.skipif(
        parse_version(openai_module.version.VERSION) < (1, 1), reason="Tool calls available after v1.1.0"
    )
    def test_tool_with_deep_schema_has_schema_stringified(self, openai, openai_llmobs, test_spans):
        """Tool schemas that exceed the maximum nested depth are stringified at the point where
        they exceed the limit, preserving all data as a JSON string while keeping shallower
        structure intact. Tools with shallow schemas are unaffected.
        """
        deep_tool = {
            "type": "function",
            "function": {
                "name": "deep_tool",
                "description": "A tool with a deeply nested schema",
                "parameters": DEEP_TOOL_SCHEMA,
            },
        }
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_tool_call.yaml"):
            client = openai.OpenAI()
            client.chat.completions.create(
                tools=[chat_completion_custom_functions[0], deep_tool],
                model="gpt-3.5-turbo",
                messages=[{"role": "user", "content": chat_completion_input_description}],
                user="ddtrace-test",
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(spans[0]),
            span_kind="llm",
            tool_definitions=[
                EXPECTED_TOOL_DEFINITIONS[0],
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


def test_est_tokens():
    """Oracle numbers are from https://platform.openai.com/tokenizer (GPT-3)."""
    assert _est_tokens("") == 0  # oracle: 1
    assert _est_tokens("hello") == 1  # oracle: 1
    assert _est_tokens("hello, world") == 3  # oracle: 3
    assert _est_tokens("hello world") == 2  # oracle: 2
    assert _est_tokens("Hello world, how are you?") == 6  # oracle: 7
    assert _est_tokens("    hello    ") == 3  # oracle: 8
    assert (
        _est_tokens(
            "The GPT family of models process text using tokens, which are common sequences of characters found in text. The models understand the statistical relationships between these tokens, and excel at producing the next token in a sequence of tokens."  # noqa E501
        )
        == 54
    )  # oracle: 44
    assert (
        _est_tokens(
            "You can use the tool below to understand how a piece of text would be tokenized by the API, and the total count of tokens in that piece of text."  # noqa: E501
        )
        == 33
    )  # oracle: 33
    assert (
        _est_tokens(
            "A helpful rule of thumb is that one token generally corresponds to ~4 characters of text for common "
            "English text. This translates to roughly ¾ of a word (so 100 tokens ~= 75 words). If you need a "
            "programmatic interface for tokenizing text, check out our tiktoken package for Python. For JavaScript, "
            "the gpt-3-encoder package for node.js works for most GPT-3 models."
        )
        == 83
    )  # oracle: 87

    # Expected to be a disparity since our assumption is based on english words
    assert (
        _est_tokens(
            """Lorem ipsum dolor sit amet, consectetur adipiscing elit. Donec hendrerit sapien eu erat imperdiet, in
 maximus elit malesuada. Pellentesque quis gravida purus. Nullam eu eros vitae dui placerat viverra quis a magna. Mauris
 vitae lorem quis neque pharetra congue. Praesent volutpat dui eget nibh auctor, sit amet elementum velit faucibus.
 Nullam ultricies dolor sit amet nisl molestie, a porta metus suscipit. Vivamus eget luctus mauris. Proin commodo
 elementum ex a pretium. Nam vitae ipsum sed dolor congue fermentum. Sed quis bibendum sapien, dictum venenatis urna.
 Morbi molestie lacinia iaculis. Proin lorem mauris, interdum eget lectus a, auctor volutpat nisl. Suspendisse ac
 tincidunt sapien. Cras congue ipsum sit amet congue ullamcorper. Proin hendrerit at erat vulputate consequat."""
        )
        == 175
    )  # oracle 281

    assert (
        _est_tokens(
            "I want you to act as a linux terminal. I will type commands and you will reply with what the terminal should show. I want you to only reply with the terminal output inside one unique code block, and nothing else. do not write explanations. do not type commands unless I instruct you to do so. When I need to tell you something in English, I will do so by putting text inside curly brackets {like this}. My first command is pwd"  # noqa: E501
        )
        == 97
    )  # oracle: 92


def test_shadow_tags_chat_completion_when_llmobs_disabled(tracer):
    """Verify shadow tags are set on OpenAI spans when LLMObs is disabled."""
    from unittest.mock import MagicMock

    from ddtrace.contrib.internal.openai._constants import BASE_URL
    from ddtrace.llmobs._integrations.openai import OpenAIIntegration

    integration = OpenAIIntegration(MagicMock())

    response = MagicMock()
    response.usage.prompt_tokens = 10
    response.usage.completion_tokens = 5
    response.usage.total_tokens = 15

    with tracer.trace("openai.request") as span:
        # The base URL the openai integration records for each request.
        span._set_ctx_item(BASE_URL, "https://api.openai.com/v1")
        span._set_attribute("openai.response.model", "gpt-4o-mini")
        integration._set_apm_shadow_tags(span, [], {}, response=response, operation="chat")

    assert span.get_tag("_dd.llmobs.span_kind") == "llm"
    assert span.get_tag("_dd.llmobs.model_name") == "gpt-4o-mini"
    assert span.get_tag("_dd.llmobs.model_provider") == "openai"
    assert span.get_metric("_dd.llmobs.enabled") == 0
    assert span.get_metric("_dd.llmobs.input_tokens") == 10
    assert span.get_metric("_dd.llmobs.output_tokens") == 5
    assert span.get_metric("_dd.llmobs.total_tokens") == 15


def test_shadow_tags_chat_completion_with_cache_tokens(tracer):
    """Verify cache-token shadow metrics propagate from openai usage to APM span."""
    from unittest.mock import MagicMock

    from ddtrace.contrib.internal.openai._constants import BASE_URL
    from ddtrace.llmobs._integrations.openai import OpenAIIntegration

    integration = OpenAIIntegration(MagicMock())

    response = MagicMock()
    response.usage.prompt_tokens = 50
    response.usage.completion_tokens = 10
    response.usage.total_tokens = 60
    response.usage.prompt_tokens_details.cached_tokens = 12
    response.usage.prompt_tokens_details.cache_write_tokens = 34
    # responses-API style fallback: input_tokens_details.cached_tokens
    response.usage.input_tokens_details.cached_tokens = 12
    response.usage.input_tokens_details.cache_write_tokens = 34

    with tracer.trace("openai.request") as span:
        # The base URL the openai integration records for each request.
        span._set_ctx_item(BASE_URL, "https://api.openai.com/v1")
        span._set_attribute("openai.response.model", "gpt-4o-mini")
        integration._set_apm_shadow_tags(span, [], {}, response=response, operation="chat")

    assert span.get_metric("_dd.llmobs.cache_read_input_tokens") == 12
    assert span.get_metric("_dd.llmobs.cache_write_input_tokens") == 34


class TestLLMObsOpenAIOpenRouter:
    """OpenRouter cost capture through the OpenAI-compatible client.

    OpenRouter returns the billed cost on ``usage.cost`` (plus a ``usage.cost_details`` breakdown)
    in every response. The integration should surface it on the span's ``total_cost`` metric, adding
    ``input_cost``/``output_cost`` only when the upstream breakdown reconciles with the billed total.
    """

    def test_chat_completion_openrouter_cost(self, openai, openai_llmobs, test_spans):
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_openrouter.yaml"):
            client = openai.OpenAI(base_url="https://openrouter.ai/api/v1")
            client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": "What is the capital of France?"}],
            )
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        metrics = get_llmobs_metrics(spans[0])
        # total_cost is OpenRouter's billed cost, captured directly rather than estimated from tokens.
        assert "total_cost" in metrics
        assert metrics["total_cost"] > 0
        # input_cost/output_cost are present only when they sum to total_cost; if present, verify that.
        if "input_cost" in metrics or "output_cost" in metrics:
            assert round((metrics["input_cost"] + metrics["output_cost"]) * 1e9) == round(metrics["total_cost"] * 1e9)

    def test_chat_completion_openrouter_byok_cost(self, openai, openai_llmobs, test_spans):
        """OpenRouter BYOK upstream cost is surfaced on the span's cost metrics.

        With BYOK, OpenRouter bills ``usage.cost=0`` and reports the real provider cost under
        ``usage.cost_details.upstream_inference_cost`` (flagged by ``usage.is_byok=True``). The
        integration should surface that upstream cost as ``total_cost`` rather than the billed 0.
        """
        with get_openai_vcr(subdirectory_name="v1").use_cassette("chat_completion_openrouter_byok.yaml"):
            client = openai.OpenAI(base_url="https://openrouter.ai/api/v1")
            resp = client.chat.completions.create(
                model="openai/gpt-4o-mini",
                messages=[{"role": "user", "content": "What is the capital of France?"}],
            )

        assert _get_attr(resp.usage, "is_byok", None) is True
        assert _get_attr(resp.usage, "cost", None) == 0
        cost_details = _get_attr(resp.usage, "cost_details", {})
        assert _get_attr(cost_details, "upstream_inference_cost", 0) > 0
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 1
        metrics = get_llmobs_metrics(spans[0])
        # BYOK bills cost=0; the upstream inference cost must still be surfaced as a non-zero total_cost.
        assert metrics["total_cost"] > 0
        if "input_cost" in metrics or "output_cost" in metrics:
            assert round((metrics["input_cost"] + metrics["output_cost"]) * 1e9) == round(metrics["total_cost"] * 1e9)
