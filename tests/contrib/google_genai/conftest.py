from collections.abc import Iterator
import os
from typing import Any
from unittest import mock
from unittest.mock import Mock
from unittest.mock import patch as mock_patch

import pytest

from ddtrace.contrib.internal.google_genai.patch import patch
from ddtrace.contrib.internal.google_genai.patch import unpatch
from ddtrace.llmobs import LLMObs
from tests.contrib.google_genai.utils import MOCK_EMBED_CONTENT_RESPONSE
from tests.contrib.google_genai.utils import MOCK_GENERATE_CONTENT_RESPONSE
from tests.contrib.google_genai.utils import MOCK_GENERATE_CONTENT_RESPONSE_STREAM
from tests.contrib.google_genai.utils import MOCK_GENERATE_CONTENT_RESPONSE_STREAM_FINAL_CHUNK_WITHOUT_CANDIDATES
from tests.contrib.google_genai.utils import MOCK_GENERATE_CONTENT_RESPONSE_STREAM_FINAL_CHUNK_WITHOUT_PARTS
from tests.contrib.google_genai.utils import MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING
from tests.contrib.google_genai.utils import MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING_STREAM
from tests.contrib.google_genai.utils import MOCK_TOOL_CALL_RESPONSE
from tests.contrib.google_genai.utils import MOCK_TOOL_CALL_RESPONSE_STREAM
from tests.contrib.google_genai.utils import MOCK_TOOL_FINAL_RESPONSE
from tests.contrib.google_genai.utils import MOCK_TOOL_FINAL_RESPONSE_STREAM
from tests.utils import override_global_config


@pytest.fixture
def genai_llmobs(monkeypatch):
    LLMObs.disable()
    with override_global_config(
        {
            "_llmobs_ml_app": "<ml-app-name>",
            "_dd_api_key": "<not-a-real-key>",
        }
    ):
        LLMObs.enable(integrations_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        LLMObs._instance._llmobs_span_writer = mock.MagicMock()
        yield LLMObs
    LLMObs.disable()


@pytest.fixture(params=["google_genai", "vertex_ai"], ids=["google_genai", "vertex_ai"])
def genai_client(request, genai):
    """
    In order to test clients which face both gemini and vertexai, we provide this fixture which
    parametrizes the test case to run both cases.
    """
    if request.param == "vertex_ai":
        return genai.Client(
            vertexai=True,
            project=os.environ.get("GOOGLE_CLOUD_PROJECT", "dummy-project"),
            location=os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1"),
        )
    return genai.Client()


@pytest.fixture
def genai_client_vcr(genai):
    return genai.Client(http_options={"base_url": "http://127.0.0.1:9126/vcr/genai", "api_version": "v1beta"})


@pytest.fixture
def genai():
    # tests require that these environment variables are set (especially for remote CI testing)
    os.environ["GOOGLE_CLOUD_LOCATION"] = "<not-a-real-location>"
    os.environ["GOOGLE_CLOUD_PROJECT"] = "<not-a-real-project>"
    os.environ["GOOGLE_API_KEY"] = "<not-a-real-key>"

    patch()
    from google import genai

    yield genai
    unpatch()


@pytest.fixture
def mock_generate_content(genai):
    def _fake_generate_content(self, *, model: str, contents, config=None):
        return MOCK_GENERATE_CONTENT_RESPONSE

    with mock_patch.object(genai.models.Models, "_generate_content", _fake_generate_content):
        yield


@pytest.fixture
def mock_generate_content_with_reasoning(genai):
    def _fake_generate_content(self, *, model: str, contents, config=None):
        return MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING

    with mock_patch.object(genai.models.Models, "_generate_content", _fake_generate_content):
        yield


@pytest.fixture
def mock_async_generate_content(genai):
    async def _fake_async_generate_content(self, *, model: str, contents, config=None):
        return MOCK_GENERATE_CONTENT_RESPONSE

    with mock_patch.object(genai.models.AsyncModels, "_generate_content", _fake_async_generate_content):
        yield


@pytest.fixture
def mock_generate_content_stream(genai):
    def _fake_stream(self, *, model: str, contents, config=None) -> Iterator[Any]:
        for chunk in MOCK_GENERATE_CONTENT_RESPONSE_STREAM:
            yield chunk

    with mock_patch.object(genai.models.Models, "_generate_content_stream", _fake_stream):
        yield


@pytest.fixture(
    params=[
        MOCK_GENERATE_CONTENT_RESPONSE_STREAM_FINAL_CHUNK_WITHOUT_PARTS,
        MOCK_GENERATE_CONTENT_RESPONSE_STREAM_FINAL_CHUNK_WITHOUT_CANDIDATES,
    ],
    ids=["without_parts", "without_candidates"],
)
def mock_generate_content_stream_final_chunk_without_parts(genai, request):
    def _fake_stream(self, *, model: str, contents, config=None) -> Iterator[Any]:
        for chunk in request.param:
            yield chunk

    with mock_patch.object(genai.models.Models, "_generate_content_stream", _fake_stream):
        yield


@pytest.fixture
def mock_async_generate_content_stream(genai):
    async def _fake_async_stream(self, *, model: str, contents, config=None):
        async def _async_iterator():
            for chunk in MOCK_GENERATE_CONTENT_RESPONSE_STREAM:
                yield chunk

        return _async_iterator()

    with mock_patch.object(genai.models.AsyncModels, "_generate_content_stream", _fake_async_stream):
        yield


@pytest.fixture
def mock_generate_content_stream_with_reasoning(genai):
    def _fake_stream(self, *, model: str, contents, config=None) -> Iterator[Any]:
        for chunk in MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING_STREAM:
            yield chunk

    with mock_patch.object(genai.models.Models, "_generate_content_stream", _fake_stream):
        yield


@pytest.fixture
def mock_async_generate_content_stream_with_reasoning(genai):
    async def _fake_async_stream(self, *, model: str, contents, config=None):
        async def _async_iterator():
            for chunk in MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING_STREAM:
                yield chunk

        return _async_iterator()

    with mock_patch.object(genai.models.AsyncModels, "_generate_content_stream", _fake_async_stream):
        yield


@pytest.fixture
def mock_generate_content_with_tools(genai):
    call_count = 0

    def _fake_generate_content_with_tools(self, *, model: str, contents, config=None):
        nonlocal call_count
        call_count += 1

        if call_count == 1:
            return MOCK_TOOL_CALL_RESPONSE
        return MOCK_TOOL_FINAL_RESPONSE

    with mock_patch.object(genai.models.Models, "_generate_content", _fake_generate_content_with_tools):
        yield


@pytest.fixture
def mock_generate_content_stream_with_tools(genai):
    call_count = 0

    def _fake_generate_content_stream_with_tools(self, *, model: str, contents, config=None):
        nonlocal call_count
        call_count += 1

        if call_count == 1:
            for chunk in MOCK_TOOL_CALL_RESPONSE_STREAM:
                yield chunk
        else:
            for chunk in MOCK_TOOL_FINAL_RESPONSE_STREAM:
                yield chunk

    with mock_patch.object(genai.models.Models, "_generate_content_stream", _fake_generate_content_stream_with_tools):
        yield


@pytest.fixture
def mock_async_generate_content_with_tools(genai):
    call_count = 0

    async def _fake_async_generate_content_with_tools(self, *, model: str, contents, config=None):
        nonlocal call_count
        call_count += 1

        if call_count == 1:
            return MOCK_TOOL_CALL_RESPONSE
        return MOCK_TOOL_FINAL_RESPONSE

    with mock_patch.object(genai.models.AsyncModels, "_generate_content", _fake_async_generate_content_with_tools):
        yield


@pytest.fixture
def mock_async_generate_content_stream_with_tools(genai):
    call_count = 0

    async def _fake_async_generate_content_stream_with_tools(self, *, model: str, contents, config=None):
        nonlocal call_count
        call_count += 1

        async def _async_iterator():
            if call_count == 1:
                for chunk in MOCK_TOOL_CALL_RESPONSE_STREAM:
                    yield chunk
            else:
                for chunk in MOCK_TOOL_FINAL_RESPONSE_STREAM:
                    yield chunk

        return _async_iterator()

    with mock_patch.object(
        genai.models.AsyncModels, "_generate_content_stream", _fake_async_generate_content_stream_with_tools
    ):
        yield


@pytest.fixture
def mock_embed_content(genai):
    """
    Since embed_content does not wrap a private helper like _generate_content,
    we patch the request method to avoid API calls and the _from_response method
    to return a correct response object.
    """

    def _fake_from_response(response, kwargs):
        return MOCK_EMBED_CONTENT_RESPONSE

    def _fake_request(self, method, path, request_dict, http_options):
        mock_response = Mock()
        mock_response.headers = {}
        mock_response.body = "{}"
        return mock_response

    with (
        mock_patch.object(genai.types.EmbedContentResponse, "_from_response", _fake_from_response),
        mock_patch.object(genai._api_client.BaseApiClient, "request", _fake_request),
    ):
        yield


@pytest.fixture
def mock_async_embed_content(genai):
    def _fake_from_response(response, kwargs):
        return MOCK_EMBED_CONTENT_RESPONSE

    async def _fake_async_request(self, method, path, request_dict, http_options):
        mock_response = Mock()
        mock_response.headers = {}
        mock_response.body = "{}"
        return mock_response

    with (
        mock_patch.object(genai.types.EmbedContentResponse, "_from_response", _fake_from_response),
        mock_patch.object(genai._api_client.BaseApiClient, "async_request", _fake_async_request),
    ):
        yield
