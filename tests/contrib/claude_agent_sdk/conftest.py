import os
from unittest import mock
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

import pytest

from ddtrace.contrib.internal.claude_agent_sdk.patch import patch
from ddtrace.contrib.internal.claude_agent_sdk.patch import unpatch
from ddtrace.llmobs import LLMObs
from tests.contrib.claude_agent_sdk.utils import MOCK_ASSISTANT_MESSAGE_ERROR_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_ASSISTANT_MESSAGE_ERROR_TEXT_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_BASH_TOOL_RESPONSE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_CLIENT_RAW_MESSAGES
from tests.contrib.claude_agent_sdk.utils import MOCK_CLIENT_RAW_MESSAGES_WITH_PARTIAL_NOISE
from tests.contrib.claude_agent_sdk.utils import MOCK_CUSTOM_TRANSPORT_NOISE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_DEDUPE_ASSISTANT_SAME_MESSAGE_ID_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_DEDUPE_TOOL_SPLIT_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_DOUBLE_ASSISTANT_NO_TOOLS_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_GREP_TOOL_RESPONSE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_PARALLEL_TOOL_USE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_PARTIAL_MESSAGES_NO_ASSISTANT_USAGE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_PARTIAL_MESSAGES_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_PARTIAL_MESSAGES_SPLIT_TEXT_TOOL_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_PARTIAL_MESSAGES_STATUS_PASSTHROUGH_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_QUERY_RESPONSE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_QUERY_RESPONSE_SEQUENCE_WITH_USAGE
from tests.contrib.claude_agent_sdk.utils import MOCK_STRUCTURED_OUTPUT_RESPONSE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_SUBAGENT_INTERLEAVED_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_TOOL_ERROR_RESPONSE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_TOOL_USE_RESPONSE_SEQUENCE
from tests.contrib.claude_agent_sdk.utils import MOCK_TOOL_USE_WITH_FOLLOWUP_SEQUENCE
from tests.utils import override_env
from tests.utils import override_global_config


@pytest.fixture
def claude_agent_sdk_llmobs(tracer, monkeypatch):
    LLMObs.disable()
    with override_global_config(
        {
            "_llmobs_ml_app": "unnamed-ml-app",
            "_dd_api_key": "<not-a-real-key>",
            "service": "tests.llmobs",
        }
    ):
        LLMObs.enable(_tracer=tracer, integrations_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        LLMObs._instance._llmobs_span_writer = mock.MagicMock()
        yield LLMObs
    LLMObs.disable()


@pytest.fixture
def claude_agent_sdk():
    with override_env(
        dict(
            ANTHROPIC_API_KEY=os.getenv("ANTHROPIC_API_KEY", "<not-a-real-key>"),
        )
    ):
        patch()
        import claude_agent_sdk

        yield claude_agent_sdk
        unpatch()


def _create_mock_internal_client(response_sequence):
    async def mock_process_query(self, prompt, options, transport=None):
        # consume async iterable prompt
        if hasattr(prompt, "__aiter__"):
            async for _ in prompt:
                pass

        for msg in response_sequence:
            yield msg

    return mock_patch(
        "claude_agent_sdk._internal.client.InternalClient.process_query",
        mock_process_query,
    )


@pytest.fixture
def mock_internal_client(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_QUERY_RESPONSE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_cli_order(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_CLI_ORDER_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_double_assistant_no_tools(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_DOUBLE_ASSISTANT_NO_TOOLS_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_dedupe_same_message_id(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_DEDUPE_ASSISTANT_SAME_MESSAGE_ID_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_dedupe_tool_split(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_DEDUPE_TOOL_SPLIT_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_tool_use(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_TOOL_USE_RESPONSE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_parallel_tool_use(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_PARALLEL_TOOL_USE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_bash_tool(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_BASH_TOOL_RESPONSE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_grep_tool(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_GREP_TOOL_RESPONSE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_structured_output(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_STRUCTURED_OUTPUT_RESPONSE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_tool_use_with_followup(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_TOOL_USE_WITH_FOLLOWUP_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_tool_error(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_TOOL_ERROR_RESPONSE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_with_usage(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_QUERY_RESPONSE_SEQUENCE_WITH_USAGE):
        yield


@pytest.fixture
def mock_internal_client_partial_messages(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_PARTIAL_MESSAGES_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_partial_messages_no_assistant_usage(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_PARTIAL_MESSAGES_NO_ASSISTANT_USAGE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_partial_messages_split_text_tool(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_PARTIAL_MESSAGES_SPLIT_TEXT_TOOL_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_partial_messages_status_passthrough(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_PARTIAL_MESSAGES_STATUS_PASSTHROUGH_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_subagent_interleaved(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_SUBAGENT_INTERLEAVED_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_assistant_message_error(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_ASSISTANT_MESSAGE_ERROR_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_assistant_message_error_text(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_ASSISTANT_MESSAGE_ERROR_TEXT_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_custom_transport_noise(claude_agent_sdk):
    with _create_mock_internal_client(MOCK_CUSTOM_TRANSPORT_NOISE_SEQUENCE):
        yield


@pytest.fixture
def mock_internal_client_error(claude_agent_sdk):
    async def mock_process_query_error(self, prompt, options, transport=None):
        raise ValueError("Connection failed")
        yield

    with mock_patch(
        "claude_agent_sdk._internal.client.InternalClient.process_query",
        mock_process_query_error,
    ):
        yield


@pytest.fixture
def mock_client(claude_agent_sdk):
    async def mock_receive_messages():
        for msg in MOCK_CLIENT_RAW_MESSAGES:
            yield msg

    client = claude_agent_sdk.ClaudeSDKClient()

    # mock query that handles receiving messages
    mock_query = MagicMock()
    mock_query.receive_messages = mock_receive_messages
    client._query = mock_query

    # mock transport that handles writing messages
    mock_transport = MagicMock()
    mock_transport.write = AsyncMock(return_value=None)
    client._transport = mock_transport

    return client


@pytest.fixture
def mock_client_forced_partial_noise(claude_agent_sdk, claude_agent_sdk_llmobs):
    """A client whose receive stream carries the partial-streaming events we inject at init.

    Mirrors connect(prompt=...) followed by receive_response(): no query() call is made, so the
    stream is untraced, but __init__ forced include_partial_messages on (_dd_forced_partial=True).

    Depends on claude_agent_sdk_llmobs so LLM Observability is enabled before the client is
    constructed — __init__ only forces partials when llmobs is on.
    """

    async def mock_receive_messages():
        for msg in MOCK_CLIENT_RAW_MESSAGES_WITH_PARTIAL_NOISE:
            yield msg

    client = claude_agent_sdk.ClaudeSDKClient()

    mock_query = MagicMock()
    mock_query.receive_messages = mock_receive_messages
    client._query = mock_query

    mock_transport = MagicMock()
    mock_transport.write = AsyncMock(return_value=None)
    client._transport = mock_transport

    return client


@pytest.fixture
def mock_client_error(claude_agent_sdk):
    client = claude_agent_sdk.ClaudeSDKClient()

    # mock query that handles receiving messages
    client._query = MagicMock()

    # mock transport that handles writing messages
    mock_transport = MagicMock()
    mock_transport.write = AsyncMock(side_effect=ValueError("Mocked transport error for testing"))
    client._transport = mock_transport

    return client
