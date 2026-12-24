from types import SimpleNamespace
from unittest.mock import ANY
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

import claude_agent_sdk
from claude_agent_sdk import SystemMessage
import pytest

from ddtrace.contrib.internal.claude_agent_sdk.utils import extract_partial_message_usage
from ddtrace.contrib.internal.claude_agent_sdk.utils import llmobs_enabled
from ddtrace.internal.utils.version import parse_version
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import PROPAGATED_SESSION_ID_KEY
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_span_links
from ddtrace.llmobs._utils import safe_json
from tests.contrib.claude_agent_sdk.utils import EXPECTED_ASSISTANT_USAGE
from tests.contrib.claude_agent_sdk.utils import EXPECTED_QUERY_USAGE
from tests.contrib.claude_agent_sdk.utils import EXPECTED_RESULT_METADATA
from tests.contrib.claude_agent_sdk.utils import EXPECTED_SYSTEM_MESSAGE_DATA
from tests.contrib.claude_agent_sdk.utils import MOCK_ASSISTANT_MESSAGE_ERROR
from tests.contrib.claude_agent_sdk.utils import MOCK_ASSISTANT_MESSAGE_ERROR_TEXT
from tests.contrib.claude_agent_sdk.utils import MOCK_ASSISTANT_MESSAGE_ERROR_TYPE
from tests.contrib.claude_agent_sdk.utils import MOCK_ASSISTANT_USAGE
from tests.contrib.claude_agent_sdk.utils import MOCK_BASH_TOOL_ID
from tests.contrib.claude_agent_sdk.utils import MOCK_BASH_TOOL_INPUT
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_CACHE_WRITE_1H
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_CACHE_WRITE_5M
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_CONTEXT_WINDOW
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_FINAL_TEXT
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_RESULT
from tests.contrib.claude_agent_sdk.utils import MOCK_CLI_ORDER_THINKING_TOKENS
from tests.contrib.claude_agent_sdk.utils import MOCK_COMPACTION_STATUS_VALUE
from tests.contrib.claude_agent_sdk.utils import MOCK_FINAL_ASSISTANT_TEXT
from tests.contrib.claude_agent_sdk.utils import MOCK_GREP_TOOL_ID
from tests.contrib.claude_agent_sdk.utils import MOCK_GREP_TOOL_INPUT
from tests.contrib.claude_agent_sdk.utils import MOCK_MODEL
from tests.contrib.claude_agent_sdk.utils import MOCK_PARTIAL_SPLIT_TOOL_USE_ID
from tests.contrib.claude_agent_sdk.utils import MOCK_READ_TOOL_ID
from tests.contrib.claude_agent_sdk.utils import MOCK_RESULT_MESSAGE
from tests.contrib.claude_agent_sdk.utils import MOCK_STRUCTURED_OUTPUT
from tests.contrib.claude_agent_sdk.utils import MOCK_SUBAGENT_CHILD_OUTPUT_TOKENS
from tests.contrib.claude_agent_sdk.utils import MOCK_SUBAGENT_MAIN_OUTPUT_TOKENS
from tests.contrib.claude_agent_sdk.utils import MOCK_SYSTEM_MESSAGE
from tests.contrib.claude_agent_sdk.utils import MOCK_TOOL_ERROR_MESSAGE
from tests.contrib.claude_agent_sdk.utils import create_mock_assistant_message
from tests.contrib.claude_agent_sdk.utils import create_mock_assistant_message_with_tool_use
from tests.contrib.claude_agent_sdk.utils import create_mock_result_message
from tests.contrib.claude_agent_sdk.utils import create_mock_user_message_with_tool_result
from tests.contrib.claude_agent_sdk.utils import expected_agent_manifest
from tests.llmobs._utils import _assert_span_link
from tests.llmobs._utils import assert_llmobs_span_data


CLAUDE_AGENT_SDK_VERSION = parse_version(claude_agent_sdk.__version__)

COMMON_TAGS = {"ml_app": "unnamed-ml-app", "service": "tests.llmobs", "integration": "claude_agent_sdk"}


class TestLLMObsClaudeAgentSdk:
    async def test_llmobs_query_extracts_content_and_usage(
        self, claude_agent_sdk, mock_internal_client, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "What is 2+2? Reply with just the number."
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )
        # The LLM Observability UI filters out span links from parent to direct
        # child. Confirm no agent → llm span link is emitted, since the agent
        # span is the llm span's ancestor.
        llm1_links = get_llmobs_span_links(llm_span) or []
        assert not any(link["span_id"] == str(agent_span.span_id) for link in llm1_links), (
            "Unexpected span link from the agent to the first LLM span"
        )

    async def test_llmobs_query_with_options(
        self, claude_agent_sdk, mock_internal_client, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "Test prompt with options"
        options = claude_agent_sdk.ClaudeAgentOptions(max_turns=3)

        async for _ in claude_agent_sdk.query(prompt=prompt, options=options):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={
                "max_turns": 3,
                "stop_reason": "end_turn",
                "_dd": {"agent_manifest": expected_agent_manifest(max_iterations=3)},
            },
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )

    async def test_llmobs_query_with_structured_output(
        self, claude_agent_sdk, mock_internal_client_structured_output, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "What is 2+2? Return as JSON."
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                    {"content": safe_json(MOCK_STRUCTURED_OUTPUT), "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )

    async def test_llmobs_query_error_no_output(
        self, claude_agent_sdk, mock_internal_client_error, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "This will fail"

        with pytest.raises(ValueError):
            async for _ in claude_agent_sdk.query(prompt=prompt):
                pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        assert agent_span.error == 1
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name="unknown",
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=[{"content": "", "role": ""}],
            error={"type": "builtins.ValueError", "message": "Connection failed", "stack": ANY},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json([{"content": ""}]),
            error={"type": "builtins.ValueError", "message": "Connection failed", "stack": ANY},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json([{"content": ""}]),
            metadata={"_dd": {"agent_manifest": {"framework": "Claude Agent SDK"}}},
            metrics={},
            tags=COMMON_TAGS,
            error={"type": "builtins.ValueError", "message": "Connection failed", "stack": ANY},
        )

    async def test_llmobs_assistant_message_error_marks_llm_span_as_error(
        self, claude_agent_sdk, mock_internal_client_assistant_message_error, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "Hello"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=[{"content": "", "role": ""}],
            error={"type": MOCK_ASSISTANT_MESSAGE_ERROR, "message": MOCK_ASSISTANT_MESSAGE_ERROR, "stack": ANY},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json([{"content": ""}]),
            error={"type": MOCK_ASSISTANT_MESSAGE_ERROR, "message": MOCK_ASSISTANT_MESSAGE_ERROR, "stack": ANY},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            error={"type": MOCK_ASSISTANT_MESSAGE_ERROR, "message": MOCK_ASSISTANT_MESSAGE_ERROR, "stack": ANY},
            tags=COMMON_TAGS,
        )

    async def test_llmobs_assistant_message_error_uses_content_text_as_message(
        self, claude_agent_sdk, mock_internal_client_assistant_message_error_text, claude_agent_sdk_llmobs, test_spans
    ):
        """When the SDK reports a coarse error category (e.g. "unknown") but the descriptive
        API error lives in the assistant message content, the error message should be the
        content text rather than the category literal, while the error type stays the
        category reported by the SDK.
        """
        prompt = "Hello"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]
        expected_error = {
            "type": MOCK_ASSISTANT_MESSAGE_ERROR_TYPE,
            "message": MOCK_ASSISTANT_MESSAGE_ERROR_TEXT,
            "stack": ANY,
        }

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=[{"content": MOCK_ASSISTANT_MESSAGE_ERROR_TEXT, "role": "assistant"}],
            error=expected_error,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json([{"content": MOCK_ASSISTANT_MESSAGE_ERROR_TEXT, "role": "assistant"}]),
            error=expected_error,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": MOCK_ASSISTANT_MESSAGE_ERROR_TEXT, "role": "assistant"},
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            error=expected_error,
            tags=COMMON_TAGS,
        )

    async def test_llmobs_client_query_captures_prompt(self, mock_client, claude_agent_sdk_llmobs, test_spans):
        prompt = "Hello from client!"

        await mock_client.query(prompt=prompt)
        async for _ in mock_client.receive_messages():
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={
                **({"stop_reason": "end_turn"} if CLAUDE_AGENT_SDK_VERSION >= (0, 1, 49) else {}),
                "_dd": {"agent_manifest": expected_agent_manifest()},
            },
            metrics={
                "input_tokens": 14599,
                "output_tokens": 5,
                "total_tokens": 14604,
                "cache_write_input_tokens": 12742,
                "cache_read_input_tokens": 1854,
            },
            tags=COMMON_TAGS,
        )

    async def test_llmobs_query_with_read_tool_use(
        self, claude_agent_sdk, mock_internal_client_tool_use, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "Read the file at /etc/hostname"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 4
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")
        tool_span = next(s for s in spans if "tool" in s.name)

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "Read",
                        "arguments": {"file_path": "/etc/hostname"},
                        "tool_id": MOCK_READ_TOOL_ID,
                        "type": "tool_use",
                    }
                ],
            }
        ]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            input_value=safe_json({"file_path": "/etc/hostname"}),
            output_value="",
            metadata={"tool_id": MOCK_READ_TOOL_ID},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {
                        "content": "",
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "name": "Read",
                                "arguments": {"file_path": "/etc/hostname"},
                                "tool_id": MOCK_READ_TOOL_ID,
                                "type": "tool_use",
                            }
                        ],
                    },
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )
        _assert_span_link(llm_span, tool_span, "output", "input")

    async def test_llmobs_query_with_bash_tool_use(
        self, claude_agent_sdk, mock_internal_client_bash_tool, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "Run 'echo hello' using the Bash tool"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 4
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")
        tool_span = next(s for s in spans if "tool" in s.name)

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "Bash",
                        "arguments": MOCK_BASH_TOOL_INPUT,
                        "tool_id": MOCK_BASH_TOOL_ID,
                        "type": "tool_use",
                    }
                ],
            }
        ]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            input_value=safe_json(MOCK_BASH_TOOL_INPUT),
            output_value="",
            metadata={"tool_id": MOCK_BASH_TOOL_ID},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {
                        "content": "",
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "name": "Bash",
                                "arguments": MOCK_BASH_TOOL_INPUT,
                                "tool_id": MOCK_BASH_TOOL_ID,
                                "type": "tool_use",
                            }
                        ],
                    },
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )
        _assert_span_link(llm_span, tool_span, "output", "input")

    async def test_llmobs_query_with_grep_tool_use(
        self, claude_agent_sdk, mock_internal_client_grep_tool, claude_agent_sdk_llmobs, test_spans
    ):
        prompt = "Use the Grep tool to search for 'def test_' in the tests directory"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 4
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")
        tool_span = next(s for s in spans if "tool" in s.name)

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "Grep",
                        "arguments": MOCK_GREP_TOOL_INPUT,
                        "tool_id": MOCK_GREP_TOOL_ID,
                        "type": "tool_use",
                    }
                ],
            }
        ]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            input_value=safe_json(MOCK_GREP_TOOL_INPUT),
            output_value="",
            metadata={"tool_id": MOCK_GREP_TOOL_ID},
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {
                        "content": "",
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "name": "Grep",
                                "arguments": MOCK_GREP_TOOL_INPUT,
                                "tool_id": MOCK_GREP_TOOL_ID,
                                "type": "tool_use",
                            }
                        ],
                    },
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )
        _assert_span_link(llm_span, tool_span, "output", "input")

    async def test_llmobs_query_with_async_iterable_prompt(
        self, claude_agent_sdk, mock_internal_client, claude_agent_sdk_llmobs, test_spans
    ):
        async def prompt_generator():
            yield {"type": "user", "message": {"role": "user", "content": "Hello"}}
            yield {"type": "user", "message": {"role": "user", "content": "What is 2+2?"}}

        async for _ in claude_agent_sdk.query(prompt=prompt_generator()):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": "Hello", "role": "user"}, {"content": "What is 2+2?", "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={"stop_reason": "end_turn", "_dd": {"agent_manifest": expected_agent_manifest()}},
            metrics=EXPECTED_QUERY_USAGE,
            tags=COMMON_TAGS,
        )

    async def test_llmobs_client_query_with_async_iterable_prompt(
        self, mock_client, claude_agent_sdk_llmobs, test_spans
    ):
        async def prompt_generator():
            yield {"type": "user", "message": {"role": "user", "content": "Hello"}}
            yield {"type": "user", "message": {"role": "user", "content": "What is 2+2?"}}

        await mock_client.query(prompt=prompt_generator())
        async for _ in mock_client.receive_messages():
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        agent_span = spans[0]
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": "Hello", "role": "user"}, {"content": "What is 2+2?", "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json(input_msgs),
            output_value=safe_json(
                [
                    {"content": "4", "role": "assistant"},
                ]
            ),
            metadata={
                **({"stop_reason": "end_turn"} if CLAUDE_AGENT_SDK_VERSION >= (0, 1, 49) else {}),
                "_dd": {"agent_manifest": expected_agent_manifest()},
            },
            metrics={
                "input_tokens": 14599,
                "output_tokens": 5,
                "total_tokens": 14604,
                "cache_write_input_tokens": 12742,
                "cache_read_input_tokens": 1854,
            },
            tags=COMMON_TAGS,
        )

    async def test_llmobs_multi_turn_produces_two_step_spans(
        self, claude_agent_sdk, mock_internal_client_tool_use_with_followup, claude_agent_sdk_llmobs, test_spans
    ):
        """Multi-turn with a tool call produces two step spans, one per inference cycle.
        Step 1 contains an llm span and a tool span; step 2 contains only an llm span.
        """
        prompt = "Read /etc/hostname and tell me the hostname."
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        # 2 step spans + 2 llm spans + 1 tool span + 1 agent span = 6 spans
        assert len(spans) == 6
        agent_span = spans[0]
        step_spans = [s for s in spans if s.name == "claude_agent_sdk.step"]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        tool_span = next(s for s in spans if "tool" in s.name)

        assert len(step_spans) == 2
        assert len(llm_spans) == 2

        # Both step spans are children of the agent span
        for step_span in step_spans:
            assert step_span.parent_id == agent_span.span_id

        # Both llm spans are children of their respective step spans
        assert llm_spans[0].parent_id == step_spans[0].span_id
        assert llm_spans[1].parent_id == step_spans[1].span_id

        # Tool span is a child of step 1 (same level as the llm span)
        assert tool_span.parent_id == step_spans[0].span_id

        tags = COMMON_TAGS
        turn1_input = [{"content": prompt, "role": "user"}]
        turn1_output = [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "Read",
                        "arguments": {"file_path": "/etc/hostname"},
                        "tool_id": MOCK_READ_TOOL_ID,
                        "type": "tool_use",
                    }
                ],
            }
        ]
        turn2_input = [
            {"content": prompt, "role": "user"},
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "Read",
                        "arguments": {"file_path": "/etc/hostname"},
                        "tool_id": MOCK_READ_TOOL_ID,
                        "type": "tool_use",
                    }
                ],
            },
            {
                "content": "",
                "role": "user",
                "tool_results": [{"result": "myhost.local", "tool_id": MOCK_READ_TOOL_ID, "type": "tool_result"}],
            },
        ]
        turn2_output = [{"content": MOCK_FINAL_ASSISTANT_TEXT, "role": "assistant"}]

        # llm span for step 1
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_spans[0]),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=turn1_input,
            output_messages=turn1_output,
            tags=tags,
        )

        # tool span
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            input_value=safe_json({"file_path": "/etc/hostname"}),
            output_value="myhost.local",
            metadata={"tool_id": MOCK_READ_TOOL_ID},
            tags=tags,
        )

        # step span for step 1 (container: llm + tool)
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_spans[0]),
            span_kind="step",
            input_value=safe_json(turn1_input),
            output_value=safe_json(turn1_output),
            tags=tags,
        )

        # llm span for step 2
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_spans[1]),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=turn2_input,
            output_messages=turn2_output,
            tags=tags,
        )

        # step span for step 2
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_spans[1]),
            span_kind="step",
            input_value=safe_json(turn2_input),
            output_value=safe_json(turn2_output),
            tags=tags,
        )

        # agent span
        assert_llmobs_span_data(_get_llmobs_data_metastruct(agent_span), span_kind="agent")

        _assert_span_link(llm_spans[0], tool_span, "output", "input")
        _assert_span_link(tool_span, llm_spans[1], "output", "input")
        _assert_span_link(step_spans[0], step_spans[1], "output", "input")

    async def test_llmobs_llm_span_includes_token_usage(
        self, claude_agent_sdk, mock_internal_client_with_usage, claude_agent_sdk_llmobs, test_spans
    ):
        """LLM span should include token metrics when AssistantMessage has usage data."""
        prompt = "What is 2+2?"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        assert len(spans) == 3
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [{"content": "4", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            metrics=EXPECTED_ASSISTANT_USAGE,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            metrics=EXPECTED_ASSISTANT_USAGE,
            tags=COMMON_TAGS,
        )

    @pytest.mark.parametrize(
        "partial_client_fixture",
        [
            # AssistantMessage.usage carries only the pre-generation message_start snapshot
            # (output_tokens=1); the message_delta corrects it to the true per-turn output.
            "mock_internal_client_partial_messages",
            # Pre-0.1.49 SDK: AssistantMessage has no usage at all, so the whole usage block
            # is synthesized from the stream (input/cache from message_start, output from delta).
            "mock_internal_client_partial_messages_no_assistant_usage",
        ],
    )
    async def test_llmobs_partial_messages_correct_output_tokens(
        self, request, claude_agent_sdk, claude_agent_sdk_llmobs, test_spans, partial_client_fixture
    ):
        """The llm/step spans carry the TRUE per-turn output tokens from the message_delta
        stream (not the pre-generation message_start snapshot), and the forced-on
        StreamEvent/status chunks never leak to the caller's stream. The two parametrized
        fixtures cover both usage sources — a snapshot AssistantMessage.usage and none at all —
        which must resolve to the same corrected per-turn usage.
        """
        request.getfixturevalue(partial_client_fixture)

        prompt = "What is 2+2?"
        caller_msgs = []
        async for msg in claude_agent_sdk.query(prompt=prompt):
            caller_msgs.append(msg)

        caller_type_names = [type(m).__name__ for m in caller_msgs]

        # The integration force-enables include_partial_messages, so it must filter the
        # extra StreamEvent and SystemMessage(status) chunks back out — the caller sees
        # only what it would have without the flag (just the init SystemMessage survives).
        assert "StreamEvent" not in caller_type_names
        system_subtypes = [getattr(m, "subtype", None) for m in caller_msgs if type(m).__name__ == "SystemMessage"]
        assert system_subtypes == ["init"]

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")
        step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")

        # Snapshot output was 1; true per-turn output from the delta is 120. Input (10)
        # and total (10 + 120) are derived from the corrected output.
        expected_metrics = {"input_tokens": 10, "output_tokens": 120, "total_tokens": 130}

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [{"content": "The answer is 4.", "role": "assistant"}]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            metrics=expected_metrics,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(step_span),
            span_kind="step",
            input_value=safe_json(input_msgs),
            output_value=safe_json(output_msgs),
            metrics=expected_metrics,
            tags=COMMON_TAGS,
        )

    async def test_llmobs_partial_messages_split_text_tool(
        self,
        claude_agent_sdk,
        mock_internal_client_partial_messages_split_text_tool,
        claude_agent_sdk_llmobs,
        test_spans,
    ):
        """On older SDKs one model message (a text block plus a tool_use block) arrives as two
        message_id-less AssistantMessages. They must join by the streaming message_start id into a
        single llm span carrying the whole message's tokens, matching the >= 0.1.49 behavior.
        """
        prompt = "Run 'echo alpha' using the Bash tool"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        # Two model turns: the split text+tool_use message and the final text message.
        assert len(llm_spans) == 2
        first_llm_span = llm_spans[0]
        tool_span = next(s for s in spans if "tool" in s.name)

        # The whole first message's token count lands on the single merged llm span, rather than
        # being lost because its text and tool_use halves arrived as separate message_id-less chunks.
        expected_metrics = {"input_tokens": 10, "output_tokens": 120, "total_tokens": 130}

        input_msgs = [{"content": prompt, "role": "user"}]
        output_msgs = [
            {"content": "I'll run the command.", "role": "assistant"},
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "Bash",
                        "arguments": {"command": "echo alpha"},
                        "tool_id": MOCK_PARTIAL_SPLIT_TOOL_USE_ID,
                        "type": "tool_use",
                    }
                ],
            },
        ]

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(first_llm_span),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            input_messages=input_msgs,
            output_messages=output_msgs,
            metrics=expected_metrics,
            tags=COMMON_TAGS,
        )
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            input_value=safe_json({"command": "echo alpha"}),
            output_value="alpha",
            metadata={"tool_id": MOCK_PARTIAL_SPLIT_TOOL_USE_ID},
            tags=COMMON_TAGS,
        )

    async def test_llmobs_tool_error_marks_tool_span_as_error(
        self, claude_agent_sdk, mock_internal_client_tool_error, claude_agent_sdk_llmobs, test_spans
    ):
        """ToolResultBlock with is_error=True should mark the tool span as an error."""
        prompt = "Read the file at /etc/hostname"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        step_spans = [s for s in spans if s.name == "claude_agent_sdk.step"]
        tool_span = next(s for s in spans if "tool" in s.name)

        assert tool_span.error == 1

        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(tool_span),
            span_kind="tool",
            input_value=safe_json({"file_path": "/etc/hostname"}),
            output_value=MOCK_TOOL_ERROR_MESSAGE,
            metadata={"tool_id": MOCK_READ_TOOL_ID},
            error={"type": "ToolError", "message": MOCK_TOOL_ERROR_MESSAGE, "stack": ANY},
            tags=COMMON_TAGS,
        )
        assert len(step_spans) == 2
        _assert_span_link(llm_spans[0], tool_span, "output", "input")
        _assert_span_link(tool_span, llm_spans[-1], "output", "input")
        _assert_span_link(step_spans[0], step_spans[1], "output", "input")

    async def test_llmobs_parallel_tool_use_links_all_tools_to_assistant(
        self,
        claude_agent_sdk,
        mock_internal_client_parallel_tool_use,
        claude_agent_sdk_llmobs,
        test_spans,
    ):
        """Parallel tool calls in a single AssistantMessage produce sibling tool spans.

        Every parallel tool span gets a link from the same llm span
        (``llm#1 → tool#k``), every parallel tool span links to the next llm
        span (``tool#k → llm#2``), and no tool span links to any other tool
        span (parallel tools are siblings, not a chain).
        """
        prompt = "Run three Bash commands in parallel."
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        # Sort by start time so step#1 is unambiguously the first step span.
        llm_spans = sorted([s for s in spans if s.name == "claude_agent_sdk.llm"], key=lambda s: s.start_ns)
        step_spans = sorted([s for s in spans if s.name == "claude_agent_sdk.step"], key=lambda s: s.start_ns)
        tool_spans = [s for s in spans if "tool" in s.name]

        # Sequence is: assistant(3 parallel ToolUseBlocks) → user(3 ToolResultBlocks)
        # → final assistant(text) → result. Expect 2 step spans, 2 llm spans, 3 tool spans.
        assert len(llm_spans) == 2
        assert len(step_spans) == 2
        assert len(tool_spans) == 3
        assert {s.name for s in tool_spans} == {"claude_agent_sdk.tool.Bash"}

        # Fan-out: each tool gets one incoming link from llm#1.
        for tool_span in tool_spans:
            _assert_span_link(llm_spans[0], tool_span, "output", "input")

        # Fan-in: llm#2 has one incoming link from each parallel tool.
        for tool_span in tool_spans:
            _assert_span_link(tool_span, llm_spans[1], "output", "input")

        # No tool → tool link: parallel tools are siblings, not chained.
        for tool_span in tool_spans:
            for link in get_llmobs_span_links(tool_span) or []:
                assert link["span_id"] not in {str(s.span_id) for s in tool_spans}, (
                    f"Tool span {tool_span.span_id} unexpectedly links to another tool span "
                    f"({link['span_id']}); parallel tools should be siblings, not chained."
                )

        # Step-to-step link is still emitted alongside the fan-out.
        _assert_span_link(step_spans[0], step_spans[1], "output", "input")

    async def test_llmobs_back_to_back_assistant_messages_link_llm_to_llm_directly(
        self,
        claude_agent_sdk,
        mock_internal_client_double_assistant_no_tools,
        claude_agent_sdk_llmobs,
        test_spans,
    ):
        """Two text-only AssistantMessages back-to-back keep the llm spans connected.

        Normal multi-turn flow has a tool span between consecutive llm spans, so the
        chain is ``llm#1 → tool → llm#2``. If a step has no tools (e.g. two
        AssistantMessages with only text), there's nothing to link through, so the
        integration links ``llm#1 → llm#2`` directly to preserve the chain.
        """
        prompt = "Test back-to-back assistant messages."
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        step_spans = [s for s in spans if s.name == "claude_agent_sdk.step"]

        assert len(llm_spans) == 2
        assert len(step_spans) == 2

        # Direct llm-to-llm link (no tool spans between them).
        _assert_span_link(llm_spans[0], llm_spans[1], "output", "input")
        # Step-to-step link is still emitted alongside the bridge.
        _assert_span_link(step_spans[0], step_spans[1], "output", "input")

    async def test_llmobs_dedupes_assistant_messages_sharing_message_id(
        self,
        claude_agent_sdk,
        mock_internal_client_dedupe_same_message_id,
        claude_agent_sdk_llmobs,
        test_spans,
    ):
        """Two AssistantMessage chunks that share a message_id are one model turn."""
        prompt = "What is 2+2?"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        step_spans = [s for s in spans if s.name == "claude_agent_sdk.step"]

        # One merged turn → one llm span and one step span (not two of each).
        assert len(llm_spans) == 1
        assert len(step_spans) == 1

        # Usage is counted exactly once even though both chunks carried it.
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_spans[0]),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            metrics=EXPECTED_ASSISTANT_USAGE,
            tags=COMMON_TAGS,
        )

        # Both chunks' text is preserved on the merged span's output.
        output = safe_json(_get_llmobs_data_metastruct(llm_spans[0]))
        assert "Let me think." in output
        assert "The answer is 4." in output

    async def test_llmobs_dedupes_assistant_messages_with_tool_use_split(
        self,
        claude_agent_sdk,
        mock_internal_client_dedupe_tool_split,
        claude_agent_sdk_llmobs,
        test_spans,
    ):
        """A turn split into text + tool_use chunks (same message_id) is one llm span.

        Turn A arrives as a text chunk and a tool_use chunk sharing one message_id,
        then turn B answers. We expect two llm spans total (one per turn, not one per
        chunk), the tool span linked from the single merged turn-A llm span, and
        turn A's usage counted once.
        """
        prompt = "What is my hostname?"
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        step_spans = [s for s in spans if s.name == "claude_agent_sdk.step"]
        tool_spans = [s for s in spans if s.name.startswith("claude_agent_sdk.tool")]

        assert len(llm_spans) == 2
        assert len(step_spans) == 2
        assert len(tool_spans) == 1

        # Turn A's usage is counted once on its single merged llm span.
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(llm_spans[0]),
            span_kind="llm",
            model_name=MOCK_MODEL,
            model_provider="anthropic",
            metrics=EXPECTED_ASSISTANT_USAGE,
            tags=COMMON_TAGS,
        )

        # The tool span links from the merged turn-A llm span and into turn B's llm span.
        _assert_span_link(llm_spans[0], tool_spans[0], "output", "input")
        _assert_span_link(tool_spans[0], llm_spans[1], "output", "input")

    async def test_llmobs_client_sequential_queries(self, mock_client, claude_agent_sdk_llmobs, test_spans):
        """Two sequential ClaudeSDKClient.query() + receive_response() calls produce two
        separate root agent spans. Regression test for spans nesting under a prior
        unfinished agent span when receive_response() early-returns after ResultMessage.
        """
        for prompt in ("Q1", "Q2"):
            await mock_client.query(prompt=prompt)
            async for _ in mock_client.receive_response():
                pass

        traces = test_spans.pop_traces()
        assert len(traces) == 2
        agent_spans = [trace[0] for trace in traces]
        assert all(s.name == "claude_agent_sdk.ClaudeSDKClient.query" for s in agent_spans)
        assert all(s.parent_id is None for s in agent_spans)
        assert agent_spans[0].trace_id != agent_spans[1].trace_id

    async def test_llmobs_query_custom_transport_does_not_filter_partials(
        self, claude_agent_sdk, mock_internal_client_custom_transport_noise, claude_agent_sdk_llmobs
    ):
        """A caller-supplied transport is built independently of options, so we neither force
        include_partial_messages nor filter the stream. Any status/partial events the transport
        surfaces must reach the caller untouched — enabling ddtrace must not swallow them here.
        """
        messages = []
        async for msg in claude_agent_sdk.query(prompt="What is 2+2?", transport=MagicMock()):
            messages.append(msg)

        # the status SystemMessage the transport emitted is NOT filtered out
        assert any(type(m).__name__ == "SystemMessage" and getattr(m, "subtype", None) == "status" for m in messages)

    async def test_llmobs_client_receive_without_query_filters_forced_partials(
        self, mock_client_forced_partial_noise, claude_agent_sdk_llmobs
    ):
        """connect(prompt=...) then receive_response() never calls query(), so the stream is
        untraced — but __init__ forced include_partial_messages on. We must still strip the events
        we injected (StreamEvent, status SystemMessage) so the caller's stream is unchanged.
        """
        client = mock_client_forced_partial_noise
        assert getattr(client, "_dd_forced_partial", False) is True

        messages = [msg async for msg in client.receive_response()]
        types = [type(m).__name__ for m in messages]

        # the events we injected are stripped back out
        assert "StreamEvent" not in types
        assert not any(
            t == "SystemMessage" and getattr(m, "subtype", None) == "status" for t, m in zip(types, messages)
        )
        # the caller's real content still comes through
        assert "AssistantMessage" in types
        assert "ResultMessage" in types

    @pytest.mark.skipif(
        CLAUDE_AGENT_SDK_VERSION < (0, 1, 1),
        reason="ClaudeSDKClient custom transport is unsupported prior to 0.1.1",
    )
    async def test_llmobs_client_custom_transport_does_not_force_partials(
        self, claude_agent_sdk, claude_agent_sdk_llmobs
    ):
        """ClaudeSDKClient(transport=custom_transport) builds the transport independently of
        options, so __init__ must not force include_partial_messages — otherwise the receive
        path would filter status/StreamEvent chunks the transport emits on its own. A plain
        client (no transport) still forces them.
        """
        client_custom = claude_agent_sdk.ClaudeSDKClient(transport=MagicMock())
        assert getattr(client_custom, "_dd_forced_partial", None) is False

        client_default = claude_agent_sdk.ClaudeSDKClient()
        assert getattr(client_default, "_dd_forced_partial", None) is True

    async def test_llmobs_explicit_optout_is_respected(self, claude_agent_sdk, claude_agent_sdk_llmobs):
        """A caller who explicitly sets include_partial_messages=False deliberately opted out, so we
        must not force it back on — the flag stays False and we don't filter their stream.
        """
        options = claude_agent_sdk.ClaudeAgentOptions(include_partial_messages=False)
        client = claude_agent_sdk.ClaudeSDKClient(options=options)
        assert getattr(client, "_dd_forced_partial", None) is False
        assert client.options.include_partial_messages is False

    async def test_llmobs_explicit_optin_is_not_forced(self, claude_agent_sdk, claude_agent_sdk_llmobs):
        """A caller who set include_partial_messages=True already opted in, so we leave the flag (and
        their stream) alone rather than forcing/filtering.
        """
        options = claude_agent_sdk.ClaudeAgentOptions(include_partial_messages=True)
        client = claude_agent_sdk.ClaudeSDKClient(options=options)
        assert getattr(client, "_dd_forced_partial", None) is False
        assert client.options.include_partial_messages is True

    async def test_llmobs_reused_options_still_forced(self, claude_agent_sdk, claude_agent_sdk_llmobs):
        """Reusing one options object across clients: forcing the flag in place on the first client
        leaves the value True, but the second client must still register as forced (and therefore
        filter its injected events) — the explicit marker, not the live value, tells our own flag
        apart from a caller opt-in.
        """
        options = claude_agent_sdk.ClaudeAgentOptions()
        first = claude_agent_sdk.ClaudeSDKClient(options=options)
        assert getattr(first, "_dd_forced_partial", None) is True
        assert options.include_partial_messages is True  # forced in place

        second = claude_agent_sdk.ClaudeSDKClient(options=options)
        assert getattr(second, "_dd_forced_partial", None) is True

    async def test_llmobs_user_span_opened_while_iterating_parents_under_step(
        self, claude_agent_sdk, mock_internal_client_tool_use_with_followup, claude_agent_sdk_llmobs, test_spans
    ):
        """The llm and tool spans stay open while the turn streams but are never activated, so an
        LLMObs span the caller opens between messages parents under the step, not under them.
        """
        async for msg in claude_agent_sdk.query(prompt="Read /etc/hostname and tell me the hostname."):
            with LLMObs.task(name="user_task_%s" % type(msg).__name__):
                pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        step_spans = sorted((s for s in spans if s.name == "claude_agent_sdk.step"), key=lambda s: s.start_ns)
        assert len(step_spans) == 2

        def llmobs_parent(name):
            return [
                int(_get_llmobs_data_metastruct(s)["parent_id"])
                for s in spans
                if _get_llmobs_data_metastruct(s).get("name") == name
            ]

        # One user span per assistant turn, each under its step while that turn's llm span is open.
        assert llmobs_parent("user_task_AssistantMessage") == [s.span_id for s in step_spans]
        # The tool result opens the second turn.
        assert llmobs_parent("user_task_UserMessage") == [step_spans[1].span_id]

    async def test_llmobs_disabled_does_not_force_partials(
        self, claude_agent_sdk, mock_internal_client_partial_messages
    ):
        """The accurate per-turn output tokens the partial stream exists to mine are an LLMObs
        concern, so when LLM Observability is disabled (APM-only) we must not force
        include_partial_messages — the client leaves the flag alone and the query() path neither
        forces nor filters, so any partial events reach the caller untouched.
        """
        assert llmobs_enabled() is False

        # client path: __init__ must not flip the flag on
        client = claude_agent_sdk.ClaudeSDKClient()
        assert getattr(client, "_dd_forced_partial", None) is False

        # query path: not forced → not filtered, so the sequence's own partial events pass through
        messages = []
        async for msg in claude_agent_sdk.query(prompt="What is 2+2?"):
            messages.append(msg)
        type_names = [type(m).__name__ for m in messages]
        assert "StreamEvent" in type_names
        assert any(
            t == "SystemMessage" and getattr(m, "subtype", None) == "status" for t, m in zip(type_names, messages)
        )

    def test_llmobs_enabled_follows_llmobs_enabled_attribute(self, claude_agent_sdk, claude_agent_sdk_llmobs):
        """Forcing partials must agree with LLMObs.enabled even when it is set directly, since span
        tagging reads that same flag.
        """
        assert llmobs_enabled() is True
        LLMObs.enabled = False
        try:
            assert llmobs_enabled() is False
            client = claude_agent_sdk.ClaudeSDKClient()
            assert getattr(client, "_dd_forced_partial", None) is False
        finally:
            LLMObs.enabled = True

    async def test_llmobs_forced_partials_passes_through_non_requesting_status(
        self, claude_agent_sdk, mock_internal_client_partial_messages_status_passthrough, claude_agent_sdk_llmobs
    ):
        """Forcing partial streaming filters only our own noise — the "requesting" ping and the
        StreamEvents. Other status SystemMessages (e.g. compaction results) are caller-visible and
        not gated on partial streaming, so they must survive the filter and reach the caller.
        """
        messages = []
        async for msg in claude_agent_sdk.query(prompt="What is 2+2?"):
            messages.append(msg)

        status_values = [
            m.data.get("status")
            for m in messages
            if type(m).__name__ == "SystemMessage" and getattr(m, "subtype", None) == "status"
        ]
        # our "requesting" ping and the StreamEvents are filtered; the compaction status is not
        assert "requesting" not in status_values
        assert MOCK_COMPACTION_STATUS_VALUE in status_values
        assert "StreamEvent" not in [type(m).__name__ for m in messages]

    async def test_llmobs_interleaved_subagent_stream_events_do_not_clobber_output_tokens(
        self, claude_agent_sdk, mock_internal_client_subagent_interleaved, claude_agent_sdk_llmobs, test_spans
    ):
        """A main agent and a subagent stream concurrently: both message_starts arrive before
        either id-less message_delta. A single shared cursor would attribute both deltas to the
        last message_start, losing one turn's output. Scoping the cursor by parent_tool_use_id
        keeps each turn's true output on its own llm span.
        """
        async for _ in claude_agent_sdk.query(prompt="Delegate to a subagent"):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        llm_spans = [s for s in spans if s.name == "claude_agent_sdk.llm"]
        assert len(llm_spans) == 2

        # Map each llm span's corrected output tokens by its assistant content so the assertion
        # doesn't depend on flush order.
        outputs_by_content = {}
        for span in llm_spans:
            data = _get_llmobs_data_metastruct(span)
            content = data["meta"]["output"]["messages"][0]["content"]
            outputs_by_content[content] = data["metrics"]["output_tokens"]

        assert outputs_by_content["Main agent finished."] == MOCK_SUBAGENT_MAIN_OUTPUT_TOKENS
        assert outputs_by_content["Subagent finished."] == MOCK_SUBAGENT_CHILD_OUTPUT_TOKENS

    async def test_llmobs_cli_message_order(
        self, claude_agent_sdk, mock_internal_client_cli_order, claude_agent_sdk_llmobs, test_spans
    ):
        """The stream a current CLI produces: SystemMessages after init, an omitted (empty) thinking
        block, a result that repeats the final text, and usage with the cache TTL split and thinking
        tokens.

        The manifest keeps the init frame's tools and MCP servers, no control message reaches the
        output, the final answer appears once, and the usage keeps the TTL split and thinking tokens.
        """
        prompt = "Brief me on Denver."
        async for _ in claude_agent_sdk.query(prompt=prompt):
            pass

        spans = [s for trace in test_spans.pop_traces() for s in trace]
        agent_span = spans[0]
        llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")

        final_output = [{"content": MOCK_CLI_ORDER_FINAL_TEXT, "role": "assistant"}]
        assert _get_llmobs_data_metastruct(llm_span)["meta"]["output"]["messages"] == final_output

        cache_write = MOCK_CLI_ORDER_CACHE_WRITE_1H + MOCK_CLI_ORDER_CACHE_WRITE_5M
        input_tokens = 6 + cache_write + 1000
        assert_llmobs_span_data(
            _get_llmobs_data_metastruct(agent_span),
            span_kind="agent",
            input_value=safe_json([{"content": prompt, "role": "user"}]),
            output_value=safe_json(final_output),
            metadata={
                "stop_reason": "end_turn",
                "_dd": {
                    "agent_manifest": {
                        "framework": "Claude Agent SDK",
                        "model": MOCK_MODEL,
                        "tools": [{"name": "Read"}, {"name": "mcp__weather__get_forecast"}],
                        "dependencies": {"mcp_servers": [{"name": "weather", "status": "connected"}]},
                        "agent_settings": {"permission_mode": "default"},
                    }
                },
            },
            metrics={
                "input_tokens": input_tokens,
                "output_tokens": 300,
                "total_tokens": input_tokens + 300,
                "cache_write_input_tokens": cache_write,
                "ephemeral_1h_input_tokens": MOCK_CLI_ORDER_CACHE_WRITE_1H,
                "ephemeral_5m_input_tokens": MOCK_CLI_ORDER_CACHE_WRITE_5M,
                "cache_read_input_tokens": 1000,
                "reasoning_output_tokens": MOCK_CLI_ORDER_THINKING_TOKENS,
            },
            tags=COMMON_TAGS,
        )


@pytest.mark.parametrize(
    "messages,expected",
    [
        ([{"content": "It is sunny.", "role": "assistant"}], True),
        # The final text split across several TextBlocks, joined without and with newlines.
        ([{"content": "It is ", "role": "assistant"}, {"content": "sunny.", "role": "assistant"}], True),
        ([{"content": "It is", "role": "assistant"}, {"content": "sunny.", "role": "assistant"}], False),
        ([{"content": "Line one", "role": "assistant"}, {"content": "line two", "role": "assistant"}], False),
        # A user message ends the trailing assistant run, so earlier text does not count.
        ([{"content": "It is sunny.", "role": "assistant"}, {"content": "thanks", "role": "user"}], False),
        ([{"content": "Something else.", "role": "assistant"}], False),
        ([], False),
    ],
)
def test_ends_with_assistant_text(messages, expected):
    from ddtrace.llmobs._integrations.claude_agent_sdk import _ends_with_assistant_text

    assert _ends_with_assistant_text(messages, "It is sunny.") is expected


def test_ends_with_assistant_text_newline_join():
    from ddtrace.llmobs._integrations.claude_agent_sdk import _ends_with_assistant_text

    messages = [{"content": "Line one", "role": "assistant"}, {"content": "line two", "role": "assistant"}]
    assert _ends_with_assistant_text(messages, "Line one\nline two") is True


def _context_snapshot(used: str, total: str):
    """A /context response in the old SDK's UserMessage form, which every supported SDK version can build."""
    return [
        claude_agent_sdk.UserMessage(
            content=(
                f"**Tokens:** {used} / {total} (5%)\n\n### Estimated usage by category\n"
                f"| Category | Tokens | Percentage |\n|---|---|---|\n| System prompt | {used} | 5% |\n"
            )
        )
    ]


def _context_snapshot_without_headline(used: str):
    """A /context response whose output has the usage table but no **Tokens:** headline."""
    return [
        claude_agent_sdk.UserMessage(
            content=(
                "### Estimated usage by category\n"
                f"| Category | Tokens | Percentage |\n|---|---|---|\n| System prompt | {used} | 5% |\n"
            )
        )
    ]


def test_context_window_prefers_context_text():
    """The /context headline wins over model_usage: the CLI measures its usage table against that window, which can be
    smaller than the model's window.
    """
    from ddtrace.llmobs._integrations.claude_agent_sdk import ClaudeAgentSdkIntegration

    integration = ClaudeAgentSdkIntegration(MagicMock())
    context_window = integration._extract_model_context_window([MOCK_CLI_ORDER_RESULT], MOCK_MODEL)
    assert context_window == MOCK_CLI_ORDER_CONTEXT_WINDOW

    metadata = integration._extract_metadata({"_dd_context": _context_snapshot("20k", "400k")}, context_window)

    context_delta = metadata["_dd"]["context_delta"]
    assert context_delta["context_window_size"] == 400_000
    assert context_delta["last_usage_pct"] == 5.0


def test_context_window_falls_back_to_sdk_model_usage():
    """Without a /context headline, the model's window from model_usage gives the usage percentages a denominator."""
    from ddtrace.llmobs._integrations.claude_agent_sdk import ClaudeAgentSdkIntegration

    integration = ClaudeAgentSdkIntegration(MagicMock())
    context_window = integration._extract_model_context_window([MOCK_CLI_ORDER_RESULT], MOCK_MODEL)

    metadata = integration._extract_metadata({"_dd_context": _context_snapshot_without_headline("20k")}, context_window)

    context_delta = metadata["_dd"]["context_delta"]
    assert context_delta["context_window_size"] == MOCK_CLI_ORDER_CONTEXT_WINDOW
    assert context_delta["last_usage_pct"] == 2.0


@pytest.mark.parametrize(
    "model_usage",
    [
        None,
        # Only other models are listed, so the agent's own window is unknown.
        {"claude-haiku-4-5": {"contextWindow": 200_000}, "claude-opus-4-1": {"contextWindow": 200_000}},
    ],
)
def test_context_window_unknown_model_usage_uses_context_text(model_usage):
    from ddtrace.llmobs._integrations.claude_agent_sdk import ClaudeAgentSdkIntegration

    integration = ClaudeAgentSdkIntegration(MagicMock())
    result = create_mock_result_message()
    result.model_usage = model_usage
    context_window = integration._extract_model_context_window([result], MOCK_MODEL)
    assert context_window is None

    metadata = integration._extract_metadata({"_dd_context": _context_snapshot("20k", "400k")}, context_window)

    assert metadata["_dd"]["context_delta"]["context_window_size"] == 400_000


def test_partial_message_usage_keeps_cache_split_and_thinking_tokens():
    """Older SDKs build LLM span usage from stream events alone, so the events must keep the TTL breakdown
    and the thinking tokens.
    """
    cache_creation = {"ephemeral_1h_input_tokens": 7, "ephemeral_5m_input_tokens": 3}
    start = extract_partial_message_usage(
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "usage": {"input_tokens": 1, "cache_creation_input_tokens": 10, "cache_creation": cache_creation},
            },
        }
    )
    assert start == ("msg_1", {"input_tokens": 1, "cache_creation_input_tokens": 10, "cache_creation": cache_creation})

    delta = extract_partial_message_usage(
        {"type": "message_delta", "usage": {"output_tokens": 40, "output_tokens_details": {"thinking_tokens": 25}}}
    )
    assert delta == (None, {"output_tokens": 40, "output_tokens_details": {"thinking_tokens": 25}})


def test_shadow_tags_llm_with_cache_tokens(tracer):
    """Verify cache-token shadow metrics propagate from claude_agent_sdk usage to APM span."""
    from ddtrace.llmobs._integrations.claude_agent_sdk import ClaudeAgentSdkIntegration

    integration = ClaudeAgentSdkIntegration(MagicMock())

    response = MagicMock()
    response.model = "claude-sonnet-4-5-20250929"
    response.usage = {
        "input_tokens": 12,
        "output_tokens": 8,
        "cache_creation_input_tokens": 5,
        "cache_read_input_tokens": 3,
    }

    with tracer.trace("claude_agent_sdk.request") as span:
        integration._set_apm_shadow_tags(span, [], {}, response=response, operation="llm")

    assert span.get_tag("_dd.llmobs.span_kind") == "llm"
    assert span.get_tag("_dd.llmobs.model_name") == "claude-sonnet-4-5-20250929"
    assert span.get_tag("_dd.llmobs.model_provider") == "anthropic"
    assert span.get_metric("_dd.llmobs.enabled") == 0
    # input_tokens is the sum of base + cache_creation + cache_read in this integration
    assert span.get_metric("_dd.llmobs.input_tokens") == 12 + 5 + 3
    assert span.get_metric("_dd.llmobs.output_tokens") == 8
    assert span.get_metric("_dd.llmobs.cache_read_input_tokens") == 3
    assert span.get_metric("_dd.llmobs.cache_write_input_tokens") == 5


def _mock_query_stream(response_sequence):
    """Patch the SDK's internal client so query() yields the given messages."""

    async def mock_process_query(self, prompt, options, transport=None):
        for msg in response_sequence:
            yield msg

    return mock_patch("claude_agent_sdk._internal.client.InternalClient.process_query", mock_process_query)


def _agent_span_data(test_spans):
    spans = [s for trace in test_spans.pop_traces() for s in trace]
    return _get_llmobs_data_metastruct(spans[0]), spans


def _options(**fields):
    """ClaudeAgentOptions with fields set after construction, so the test runs on SDKs that predate some of them."""
    options = claude_agent_sdk.ClaudeAgentOptions()
    for name, value in fields.items():
        setattr(options, name, value)
    return options


async def test_llmobs_manifest_reports_the_agent_options(
    claude_agent_sdk, mock_internal_client, claude_agent_sdk_llmobs, test_spans
):
    """The system prompt, generation settings, permissions and subagents the caller configured reach the manifest."""
    options = _options(
        system_prompt="Brief me on the weather.",
        max_turns=4,
        effort="high",
        thinking={"type": "enabled", "budget_tokens": 1024},
        fallback_model="claude-haiku-4-5",
        output_format={"type": "json_schema", "schema": {"type": "object"}},
        permission_mode="acceptEdits",
        allowed_tools=["Read", "mcp__weather__get_forecast"],
        disallowed_tools=["Bash"],
        max_budget_usd=1.5,
        agents={"researcher": SimpleNamespace(description="Finds local news.", prompt="Search the news.")},
    )
    async for _ in claude_agent_sdk.query(prompt="Brief me on Denver.", options=options):
        pass

    agent_data, _ = _agent_span_data(test_spans)
    manifest = agent_data["meta"]["metadata"]["_dd"]["agent_manifest"]
    assert manifest["instructions"] == "Brief me on the weather."
    assert manifest["max_iterations"] == 4
    assert manifest["model_settings"] == {
        "effort": "high",
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "fallback_model": "claude-haiku-4-5",
        "output_format": "json_schema",
    }
    assert manifest["agent_settings"] == {
        "permission_mode": "acceptEdits",
        "allowed_tools": ["Read", "mcp__weather__get_forecast"],
        "disallowed_tools": ["Bash"],
        "max_budget_usd": 1.5,
    }
    assert manifest["handoffs"] == [{"agent_name": "researcher", "handoff_description": "Finds local news."}]


async def test_llmobs_manifest_reports_the_subagents_the_cli_lists(
    claude_agent_sdk, claude_agent_sdk_llmobs, test_spans
):
    """Without subagents in the options, the manifest lists those the init message reports."""
    init = SystemMessage(
        subtype="init", data={**EXPECTED_SYSTEM_MESSAGE_DATA, "agents": ["general-purpose", "Explore"]}
    )
    with _mock_query_stream([init, create_mock_assistant_message("4"), MOCK_RESULT_MESSAGE]):
        async for _ in claude_agent_sdk.query(prompt="What is 2+2?"):
            pass

    agent_data, _ = _agent_span_data(test_spans)
    manifest = agent_data["meta"]["metadata"]["_dd"]["agent_manifest"]
    assert manifest["handoffs"] == [{"agent_name": "general-purpose"}, {"agent_name": "Explore"}]


async def test_llmobs_client_query_reports_the_client_options(mock_client, claude_agent_sdk_llmobs, test_spans):
    """A client's options live on the client, not in query()'s arguments, and still reach the agent span."""
    mock_client.options.max_turns = 5
    mock_client.options.system_prompt = "Answer in one word."

    await mock_client.query(prompt="Hello from client!")
    async for _ in mock_client.receive_messages():
        pass

    agent_data, _ = _agent_span_data(test_spans)
    metadata = agent_data["meta"]["metadata"]
    assert metadata["max_turns"] == 5
    assert metadata["_dd"]["agent_manifest"]["max_iterations"] == 5
    assert metadata["_dd"]["agent_manifest"]["instructions"] == "Answer in one word."


def test_instructions_keep_only_the_callers_text_of_a_preset_prompt():
    from ddtrace.llmobs._integrations.claude_agent_sdk import ClaudeAgentSdkIntegration

    extract = ClaudeAgentSdkIntegration._extract_instructions
    assert extract("Be brief.") == "Be brief."
    assert extract({"type": "preset", "preset": "claude_code", "append": "Be brief."}) == "Be brief."
    assert extract({"type": "preset", "preset": "claude_code"}) == ""
    assert extract(None) == ""


async def test_llmobs_agent_span_reports_the_run_result(
    claude_agent_sdk, mock_internal_client, claude_agent_sdk_llmobs, test_spans
):
    async for _ in claude_agent_sdk.query(prompt="What is 2+2?"):
        pass

    agent_data, _ = _agent_span_data(test_spans)
    metadata = agent_data["meta"]["metadata"]
    assert {key: metadata.get(key) for key in EXPECTED_RESULT_METADATA} == EXPECTED_RESULT_METADATA


async def test_llmobs_agent_span_reports_how_the_run_ended_and_denied_tools(
    claude_agent_sdk, claude_agent_sdk_llmobs, test_spans
):
    result = create_mock_result_message(subtype="error_max_turns", is_error=True, num_turns=4)
    result.terminal_reason = "max_turns"
    result.permission_denials = [
        {"tool_name": "Bash", "tool_use_id": "toolu_denied", "tool_input": {"command": "rm -rf /tmp/x"}}
    ]
    with _mock_query_stream([MOCK_SYSTEM_MESSAGE, create_mock_assistant_message("Stopping."), result]):
        async for _ in claude_agent_sdk.query(prompt="Clean up."):
            pass

    agent_data, _ = _agent_span_data(test_spans)
    metadata = agent_data["meta"]["metadata"]
    assert metadata["result_subtype"] == "error_max_turns"
    assert metadata["terminal_reason"] == "max_turns"
    assert metadata["num_turns"] == 4
    # The denied tool's input is not reported.
    assert metadata["permission_denials"] == [{"tool_name": "Bash", "tool_use_id": "toolu_denied"}]


async def test_llmobs_llm_span_reports_how_the_turn_ended(claude_agent_sdk, claude_agent_sdk_llmobs, test_spans):
    assistant = create_mock_assistant_message(
        "4", usage={**MOCK_ASSISTANT_USAGE, "service_tier": "standard", "inference_geo": "us"}
    )
    assistant.stop_reason = "end_turn"
    with _mock_query_stream([MOCK_SYSTEM_MESSAGE, assistant, MOCK_RESULT_MESSAGE]):
        async for _ in claude_agent_sdk.query(prompt="What is 2+2?"):
            pass

    _, spans = _agent_span_data(test_spans)
    llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")
    step_span = next(s for s in spans if s.name == "claude_agent_sdk.step")
    assert _get_llmobs_data_metastruct(llm_span)["meta"]["metadata"] == {
        "stop_reason": "end_turn",
        "service_tier": "standard",
        "inference_geo": "us",
    }
    assert not _get_llmobs_data_metastruct(step_span)["meta"].get("metadata")


async def test_llmobs_mcp_tool_span_reports_its_server(claude_agent_sdk, claude_agent_sdk_llmobs, test_spans):
    tool_use = create_mock_assistant_message_with_tool_use(
        [
            ("mcp__weather__get_forecast", {"city": "Denver"}, "toolu_forecast"),
            ("Read", {"file_path": "/a"}, "toolu_read"),
        ]
    )
    tool_results = create_mock_user_message_with_tool_result([("toolu_forecast", "Sunny"), ("toolu_read", "a")])
    with _mock_query_stream([MOCK_SYSTEM_MESSAGE, tool_use, tool_results, MOCK_RESULT_MESSAGE]):
        async for _ in claude_agent_sdk.query(prompt="Weather in Denver?"):
            pass

    _, spans = _agent_span_data(test_spans)
    metadata_by_tool = {
        s.name: _get_llmobs_data_metastruct(s)["meta"]["metadata"]
        for s in spans
        if s.name.startswith("claude_agent_sdk.tool.")
    }
    assert metadata_by_tool == {
        "claude_agent_sdk.tool.mcp__weather__get_forecast": {"tool_id": "toolu_forecast", "mcp_server": "weather"},
        "claude_agent_sdk.tool.Read": {"tool_id": "toolu_read"},
    }


@pytest.mark.parametrize(
    "tool_name, expected",
    [
        ("mcp__weather__get_forecast", "weather"),
        ("mcp__google-news__search__by_topic", "google-news"),
        ("mcp__weather", ""),
        ("Read", ""),
        ("", ""),
    ],
)
def test_mcp_server_of_tool(tool_name, expected):
    from ddtrace.llmobs._integrations.claude_agent_sdk import _mcp_server_of_tool

    assert _mcp_server_of_tool(tool_name) == expected


async def test_llmobs_cli_session_is_the_session_when_none_is_set(
    claude_agent_sdk, mock_internal_client_tool_use, claude_agent_sdk_llmobs, test_spans
):
    """Without a session of the caller's, every span of the run joins the CLI's session."""
    async for _ in claude_agent_sdk.query(prompt="Read /etc/hostname"):
        pass

    agent_data, spans = _agent_span_data(test_spans)
    assert {s.name: _get_llmobs_data_metastruct(s).get("session_id") for s in spans} == {
        s.name: "test-session-id" for s in spans
    }
    assert "cli_session_id" not in agent_data["meta"]["metadata"]


async def test_llmobs_callers_session_takes_precedence_over_the_cli_session(
    claude_agent_sdk, mock_internal_client_tool_use, claude_agent_sdk_llmobs, test_spans
):
    """A session the caller set is kept; the CLI's session is still reported on the agent span."""
    with claude_agent_sdk_llmobs.workflow("chat turn", session_id="user-chat-42"):
        async for _ in claude_agent_sdk.query(prompt="Read /etc/hostname"):
            pass

    spans = [s for trace in test_spans.pop_traces() for s in trace]
    sdk_spans = [s for s in spans if s.name.startswith("claude_agent_sdk.")]
    assert len(sdk_spans) >= 3
    assert {_get_llmobs_data_metastruct(s).get("session_id") for s in sdk_spans} == {"user-chat-42"}
    agent_span = next(s for s in sdk_spans if s.name == "claude_agent_sdk.query")
    assert _get_llmobs_data_metastruct(agent_span)["meta"]["metadata"]["cli_session_id"] == "test-session-id"


async def test_llmobs_cli_session_reaches_spans_started_during_and_after_the_run(
    claude_agent_sdk, mock_internal_client_tool_use, claude_agent_sdk_llmobs, test_spans
):
    """Once the stream reports the CLI session, spans started later in the trace join it, and it propagates."""
    with claude_agent_sdk_llmobs.workflow("chat turn") as wrapper:
        async for message in claude_agent_sdk.query(prompt="Read /etc/hostname"):
            if type(message).__name__ == "AssistantMessage":
                with claude_agent_sdk_llmobs.task("work during the run"):
                    pass
        with claude_agent_sdk_llmobs.task("work after the run"):
            pass
        assert wrapper.context._meta.get(PROPAGATED_SESSION_ID_KEY) == "test-session-id"

    spans = {s.name: s for trace in test_spans.pop_traces() for s in trace}
    for name in ("work during the run", "work after the run", "claude_agent_sdk.query", "claude_agent_sdk.llm"):
        assert _get_llmobs_data_metastruct(spans[name]).get("session_id") == "test-session-id", name
    # The wrapper started before the CLI session existed, and the integration never changes the caller's spans.
    assert not _get_llmobs_data_metastruct(spans["chat turn"]).get("session_id")


async def test_llmobs_cli_session_does_not_replace_the_traces_session(
    claude_agent_sdk, mock_internal_client_tool_use, claude_agent_sdk_llmobs, test_spans
):
    with claude_agent_sdk_llmobs.workflow("chat turn", session_id="user-chat-42") as wrapper:
        async for _ in claude_agent_sdk.query(prompt="Read /etc/hostname"):
            pass
        assert wrapper.context._meta.get(PROPAGATED_SESSION_ID_KEY) == "user-chat-42"
    test_spans.pop_traces()


async def test_llmobs_llm_span_reports_the_service_tier_from_the_stream(
    claude_agent_sdk, mock_internal_client_partial_messages_no_assistant_usage, claude_agent_sdk_llmobs, test_spans
):
    """Without AssistantMessage.usage (SDK < 0.1.49), the turn's usage comes from the stream, service tier included."""
    async for _ in claude_agent_sdk.query(prompt="What is 2+2?"):
        pass

    _, spans = _agent_span_data(test_spans)
    llm_span = next(s for s in spans if s.name == "claude_agent_sdk.llm")
    assert _get_llmobs_data_metastruct(llm_span)["meta"]["metadata"]["service_tier"] == "standard"


async def test_llmobs_failed_run_keeps_the_cli_session(claude_agent_sdk, claude_agent_sdk_llmobs, test_spans):
    """A run that fails after the CLI reported its session still joins that session."""

    async def failing_process_query(self, prompt, options, transport=None):
        yield MOCK_SYSTEM_MESSAGE
        raise RuntimeError("CLI connection lost")

    with mock_patch("claude_agent_sdk._internal.client.InternalClient.process_query", failing_process_query):
        with pytest.raises(RuntimeError):
            async for _ in claude_agent_sdk.query(prompt="What is 2+2?"):
                pass

    agent_data, spans = _agent_span_data(test_spans)
    assert spans[0].error == 1
    assert agent_data.get("session_id") == "test-session-id"
