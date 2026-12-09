import importlib
import os
import sys
from unittest import mock

import pytest

from ddtrace.contrib.internal.langchain.patch import patch as langchain_core_patch
from ddtrace.contrib.internal.langchain.patch import unpatch as langchain_core_unpatch
from ddtrace.internal.utils.version import parse_version
from ddtrace.llmobs import LLMObs
from tests.utils import override_env
from tests.utils import override_global_config


@pytest.fixture(autouse=True)
def _clear_langchain_openai_http_client_cache():
    # langchain-openai caches HTTP clients by base URL. With httpx2 (openai>=3), a client reused in the next
    # test's event loop fails with "Event loop is closed".
    yield
    # Never import langchain_openai here: it must first be imported after the langchain_core fixture patches it.
    client_utils = sys.modules.get("langchain_openai.chat_models._client_utils")
    for name in ("_cached_sync_httpx_client", "_cached_async_httpx_client"):
        if hasattr(client_utils, name):
            getattr(client_utils, name).cache_clear()


@pytest.fixture
def langchain_llmobs(tracer, monkeypatch):
    """Enable LLMObs with langchain-specific config (instrumented proxy URLs).

    The langchain integration reads ``_llmobs_instrumented_proxy_urls`` to
    decide whether a request goes through an instrumented proxy
    (-> workflow span) or directly to the model (-> llm span).
    """
    LLMObs.disable()
    with override_global_config(
        {
            "_dd_api_key": "<not-a-real-key>",
            "_llmobs_instrumented_proxy_urls": "http://localhost:4000",
        }
    ):
        LLMObs.enable(_tracer=tracer, ml_app="langchain_test", integrations_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        LLMObs._instance._llmobs_span_writer = mock.MagicMock()
        yield LLMObs
    LLMObs.disable()


# scoping this fixture to "module" overcomes issues with patching ABC embeddings/vectorstore classes
# if scoped to each test/function, we will sometimes not patch those classes on __init_subclass__, likely
# due to how and when __init_subclass__ is called, and/or if the subclass being used in tests is cached in
# `sys.modules`. Additionally, changing to "session" will fail snapshot tests.
# Setting this to "module" seems to work the best.
# Additionally, this likely isn't an indication of a bug in our code, but how patching happens during tests.
@pytest.fixture(scope="module")
def langchain_core():
    with override_env(
        dict(
            OPENAI_API_KEY=os.getenv("OPENAI_API_KEY", "<not-a-real-key>"),
            ANTHROPIC_API_KEY=os.getenv("ANTHROPIC_API_KEY", "<not-a-real-key>"),
            GOOGLE_API_KEY=os.getenv("GOOGLE_API_KEY", "<not-a-real-key>"),
        )
    ):
        langchain_core_patch()
        import langchain_core

        yield langchain_core
        langchain_core_unpatch()


def _clear_cached_async_httpx_client():
    # Some langchain-openai versions (1.7.x) share one cached async HTTP client across every model.
    # Each async test runs on its own event loop, so a client kept from an earlier test holds
    # connections bound to a closed loop and fails with "Event loop is closed".
    try:
        client_utils = importlib.import_module("langchain_openai.chat_models._client_utils")
    except ImportError:
        return
    cached = getattr(client_utils, "_cached_async_httpx_client", None)
    if cached is not None:
        cached.cache_clear()


@pytest.fixture
def langchain_openai(langchain_core):
    try:
        import langchain_openai
    except ImportError:
        yield
        return

    _clear_cached_async_httpx_client()
    yield langchain_openai
    _clear_cached_async_httpx_client()


@pytest.fixture
def openai_url() -> str:
    """
    Use the request recording endpoint of the testagent to capture requests to OpenAI
    """
    return "http://localhost:9126/vcr/openai"


@pytest.fixture
def anthropic_url() -> str:
    """
    Use the request recording endpoint of the testagent to capture the requests to Anthropic
    """
    return "http://localhost:9126/vcr/anthropic"


@pytest.fixture
def langchain_cohere(langchain_core):
    try:
        import langchain_cohere

        yield langchain_cohere
    except ImportError:
        yield


@pytest.fixture
def langchain_anthropic(langchain_core):
    try:
        import langchain_anthropic

        yield langchain_anthropic
    except ImportError:
        yield


@pytest.fixture
def langchain_google_genai(langchain_core):
    try:
        import langchain_google_genai

        yield langchain_google_genai
    except ImportError:
        yield


@pytest.fixture
def langchain_in_memory_vectorstore(langchain_core, langchain_openai, openai_url):
    if parse_version(importlib.metadata.version("langchain_core")) < (0, 3, 0):
        pytest.skip("langchain_core <0.3.0 does not support in-memory vectorstores")

    embedding = langchain_openai.OpenAIEmbeddings(base_url=openai_url)
    vectorstore = langchain_core.vectorstores.in_memory.InMemoryVectorStore(embedding=embedding)

    vectorstore.add_documents(
        [
            langchain_core.documents.Document(page_content="The capital of France is Paris."),
            langchain_core.documents.Document(page_content="The capital of Germany is Berlin."),
            langchain_core.documents.Document(page_content="A stop sign has 8 sides."),
        ]
    )

    yield vectorstore
