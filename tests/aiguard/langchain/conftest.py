import importlib
import os
from unittest import mock

import pytest

from ddtrace.aiguard._initialization import load_ai_guard
from ddtrace.contrib.internal.langchain.patch import patch
from ddtrace.contrib.internal.langchain.patch import unpatch
from ddtrace.llmobs import LLMObs
from tests.aiguard.utils import override_ai_guard_config
from tests.utils import override_env
from tests.utils import override_global_config


# `pytest` automatically calls this function once when tests are run.
def pytest_configure():
    with override_ai_guard_config(
        dict(
            _ai_guard_enabled="True",
            _ai_guard_endpoint="https://api.example.com/ai-guard",
            _dd_api_key="test-api-key",
            _dd_app_key="test-application-key",
        )
    ):
        load_ai_guard()


@pytest.fixture
def langchain():
    with override_env(
        dict(
            OPENAI_API_KEY=os.getenv("OPENAI_API_KEY", "<not-a-real-key>"),
            ANTHROPIC_API_KEY=os.getenv("ANTHROPIC_API_KEY", "<not-a-real-key>"),
        )
    ):
        patch()
        import langchain

        yield langchain
        unpatch()


@pytest.fixture
def broken_agent_import(langchain, request):
    if request.param is None:
        return
    original_import = importlib.import_module

    def import_module(name, package=None):
        if name == request.param:
            raise RuntimeError("incompatible optional agent dependency")
        return original_import(name, package)

    unpatch()
    with mock.patch("ddtrace.aiguard.integrations._langchain.importlib.import_module", side_effect=import_module):
        patch()


@pytest.fixture
def langchain_openai(langchain):
    try:
        import langchain_openai
    except ImportError:
        yield
        return
    yield langchain_openai
    # langchain-openai shares one cached httpx.AsyncClient per base_url, whose pooled connections stay
    # bound to this test's event loop; reusing them after pytest-asyncio closes it fails flakily.
    try:
        from langchain_openai.chat_models._client_utils import _cached_async_httpx_client
    except ImportError:
        return
    _cached_async_httpx_client.cache_clear()


@pytest.fixture
def langchain_anthropic(langchain):
    # Only the latest test environment installs langchain-anthropic.
    return pytest.importorskip("langchain_anthropic")


@pytest.fixture
def openai_stream_evaluation(langchain_openai):
    """Patch OpenAI with stream analysis on; the flag must be on first, because patching installs the buffers."""
    from ddtrace.contrib.internal.openai.patch import patch as openai_patch
    from ddtrace.contrib.internal.openai.patch import unpatch as openai_unpatch

    with override_ai_guard_config(dict(_ai_guard_analyze_stream_responses_enabled=True)):
        openai_patch()
        try:
            yield
        finally:
            openai_unpatch()


@pytest.fixture
def openai_patched(langchain_openai):
    """Patch OpenAI as ddtrace-run does, so its integration sees the calls ChatOpenAI makes."""
    from ddtrace.contrib.internal.openai.patch import patch as openai_patch
    from ddtrace.contrib.internal.openai.patch import unpatch as openai_unpatch

    openai_patch()
    try:
        yield
    finally:
        openai_unpatch()


@pytest.fixture
def openai_url() -> str:
    """
    Use the request recording endpoint of the testagent to capture requests to OpenAI
    """
    return "http://localhost:9126/vcr/openai"


@pytest.fixture
def llmobs(tracer):
    """Enable LLM Observability with a mocked span writer; assertions read the tags off the spans."""
    LLMObs.disable()
    with override_global_config({"_dd_api_key": "<not-a-real-key>"}):
        # agentless would swap the tracer's DummyWriter and break test_spans.
        LLMObs.enable(
            _tracer=tracer, ml_app="aiguard_langchain_test", integrations_enabled=False, agentless_enabled=False
        )
        LLMObs._instance._llmobs_span_writer.stop()
        LLMObs._instance._llmobs_span_writer = mock.MagicMock()
        yield LLMObs
    LLMObs.disable()
