import asyncio
import inspect
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from strands.hooks import AfterInvocationEvent
from strands.hooks import AfterModelCallEvent
from strands.hooks import AfterToolCallEvent
from strands.hooks import BeforeInvocationEvent
from strands.hooks import BeforeModelCallEvent
from strands.hooks import BeforeToolCallEvent
from strands.hooks import HookRegistry
from strands.interrupt import _InterruptState

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import Function
from ddtrace.aiguard import Message
from ddtrace.aiguard import ToolCall
from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard.integrations.strands import AIGuardStrandsHookProvider
from ddtrace.aiguard.integrations.strands import AIGuardStrandsPlugin
from ddtrace.aiguard.integrations.strands import _convert_strands_messages
from ddtrace.aiguard.integrations.strands import _tool_result_text
from tests.aiguard.strands_hooks.conftest import after_invocation_event
from tests.aiguard.strands_hooks.conftest import after_model_event
from tests.aiguard.strands_hooks.conftest import after_tool_event
from tests.aiguard.strands_hooks.conftest import before_invocation_event
from tests.aiguard.strands_hooks.conftest import before_model_event
from tests.aiguard.strands_hooks.conftest import before_tool_event
from tests.aiguard.strands_hooks.conftest import make_hook
from tests.aiguard.strands_hooks.conftest import make_plugin
from tests.aiguard.utils import mock_evaluate_response


# ---------------------------------------------------------------------------
# _tool_result_text
# ---------------------------------------------------------------------------


class TestToolResultText:
    def test_text_content(self):
        tr = {"content": [{"text": "result 1"}, {"text": "result 2"}]}
        assert _tool_result_text(tr) == "result 1 result 2"

    def test_json_content(self):
        tr = {"content": [{"json": {"key": "value"}}]}
        assert _tool_result_text(tr) == '{"key": "value"}'

    def test_mixed_content(self):
        tr = {"content": [{"text": "note"}, {"json": {"x": 1}}]}
        assert _tool_result_text(tr) == 'note {"x": 1}'

    def test_empty_content(self):
        assert _tool_result_text({"content": []}) == ""

    def test_missing_content(self):
        assert _tool_result_text({}) == ""

    def test_non_text_content_uses_placeholder(self):
        """APMSP-3089: non-text tool result content is represented, not dropped."""
        tr = {"content": [{"image": {"format": "png", "source": {"bytes": b"..."}}}]}
        assert _tool_result_text(tr) == "[non-text content: image]"

    def test_mixed_text_and_non_text_content(self):
        """APMSP-3089: text is kept and non-text content is flagged."""
        tr = {"content": [{"text": "see attached"}, {"document": {"name": "secret.pdf"}}]}
        assert _tool_result_text(tr) == "see attached [non-text content: document]"

    def test_control_content_skipped(self):
        """cachePoint is a caching control block with no model-visible payload."""
        tr = {"content": [{"cachePoint": {"type": "default"}}]}
        assert _tool_result_text(tr) == ""

    def test_non_dict_entry_skipped(self):
        tr = {"content": ["not a dict", {"text": "ok"}]}
        assert _tool_result_text(tr) == "ok"


# ---------------------------------------------------------------------------
# _convert_strands_messages
# ---------------------------------------------------------------------------


class TestConvertStrandsMessages:
    def test_user_text_message(self):
        messages = [{"role": "user", "content": [{"text": "Hello"}]}]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="user", content="Hello")]

    def test_assistant_text_message(self):
        messages = [{"role": "assistant", "content": [{"text": "Hi there"}]}]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="assistant", content="Hi there")]

    def test_system_prompt(self):
        result = _convert_strands_messages([], system_prompt="You are helpful")
        assert result == [Message(role="system", content="You are helpful")]

    def test_assistant_tool_use(self):
        messages = [
            {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "tc1", "name": "calculator", "input": {"expr": "2+2"}}}],
            }
        ]
        result = _convert_strands_messages(messages)
        assert len(result) == 1
        assert result[0]["role"] == "assistant"
        assert result[0]["tool_calls"] == [
            ToolCall(id="tc1", function=Function(name="calculator", arguments='{"expr": "2+2"}'))
        ]

    def test_user_tool_result(self):
        messages = [
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "tc1", "content": [{"text": "4"}]}}],
            }
        ]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="tool", tool_call_id="tc1", content="4")]

    def test_user_tool_result_excluded(self):
        """When exclude_tool_results=True, tool results are skipped."""
        messages = [
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "tc1", "content": [{"text": "4"}]}}],
            }
        ]
        result = _convert_strands_messages(messages, exclude_tool_results=True)
        assert result == []

    def test_full_conversation(self):
        messages = [
            {"role": "user", "content": [{"text": "What is 2+2?"}]},
            {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "tc1", "name": "calculator", "input": {"expr": "2+2"}}}],
            },
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "tc1", "content": [{"text": "4"}]}}],
            },
            {"role": "assistant", "content": [{"text": "The answer is 4."}]},
        ]
        result = _convert_strands_messages(messages, system_prompt="You are a math tutor")
        assert len(result) == 5
        assert result[0] == Message(role="system", content="You are a math tutor")
        assert result[1] == Message(role="user", content="What is 2+2?")
        assert result[2]["role"] == "assistant"
        assert len(result[2]["tool_calls"]) == 1
        assert result[3] == Message(role="tool", tool_call_id="tc1", content="4")
        assert result[4] == Message(role="assistant", content="The answer is 4.")

    def test_full_conversation_exclude_tool_results(self):
        """With exclude_tool_results=True, tool results are omitted."""
        messages = [
            {"role": "user", "content": [{"text": "What is 2+2?"}]},
            {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "tc1", "name": "calculator", "input": {"expr": "2+2"}}}],
            },
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "tc1", "content": [{"text": "4"}]}}],
            },
            {"role": "assistant", "content": [{"text": "The answer is 4."}]},
        ]
        result = _convert_strands_messages(messages, exclude_tool_results=True)
        assert len(result) == 3
        assert result[0] == Message(role="user", content="What is 2+2?")
        assert result[1]["role"] == "assistant"
        assert len(result[1]["tool_calls"]) == 1
        assert result[2] == Message(role="assistant", content="The answer is 4.")

    def test_assistant_text_and_tool_use(self):
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"text": "Let me calculate that."},
                    {"toolUse": {"toolUseId": "tc1", "name": "calc", "input": {}}},
                ],
            }
        ]
        result = _convert_strands_messages(messages)
        assert len(result) == 2
        assert result[0]["role"] == "assistant"
        assert "tool_calls" in result[0]
        assert result[1] == Message(role="assistant", content="Let me calculate that.")

    def test_user_text_and_tool_result(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"text": "Here is the result"},
                    {"toolResult": {"toolUseId": "tc1", "content": [{"text": "42"}]}},
                ],
            }
        ]
        result = _convert_strands_messages(messages)
        assert len(result) == 2
        assert result[0] == Message(role="user", content="Here is the result")
        assert result[1] == Message(role="tool", tool_call_id="tc1", content="42")

    def test_empty_messages(self):
        assert _convert_strands_messages([]) == []

    def test_non_dict_messages_skipped(self):
        result = _convert_strands_messages(["not a dict", 42, None])
        assert result == []

    def test_tool_result_json_content(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"toolResult": {"toolUseId": "tc1", "content": [{"json": {"result": 42}}]}},
                ],
            }
        ]
        result = _convert_strands_messages(messages)
        assert len(result) == 1
        assert result[0]["role"] == "tool"
        assert result[0]["content"] == '{"result": 42}'

    def test_multiple_tool_uses_in_single_message(self):
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"toolUse": {"toolUseId": "tc1", "name": "search", "input": {"q": "foo"}}},
                    {"toolUse": {"toolUseId": "tc2", "name": "calc", "input": {"x": 1}}},
                ],
            }
        ]
        result = _convert_strands_messages(messages)
        assert len(result) == 1
        assert len(result[0]["tool_calls"]) == 2
        assert result[0]["tool_calls"][0]["function"]["name"] == "search"
        assert result[0]["tool_calls"][1]["function"]["name"] == "calc"

    def test_non_list_content_skipped(self):
        messages = [{"role": "user", "content": "plain string"}]
        result = _convert_strands_messages(messages)
        assert result == []

    def test_document_only_user_message(self):
        """APMSP-3089: a document-only prompt still yields a user Message."""
        messages = [{"role": "user", "content": [{"document": {"name": "data.pdf"}}]}]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="user", content="[non-text content: document]")]

    def test_image_only_user_message(self):
        """APMSP-3089: an image-only prompt still yields a user Message."""
        messages = [{"role": "user", "content": [{"image": {"format": "png", "source": {"bytes": b"x"}}}]}]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="user", content="[non-text content: image]")]

    def test_mixed_text_and_document_user_message(self):
        """APMSP-3089: benign text and non-text content are both represented."""
        messages = [
            {
                "role": "user",
                "content": [{"text": "Please summarize"}, {"document": {"name": "data.pdf"}}],
            }
        ]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="user", content="Please summarize [non-text content: document]")]

    def test_guard_content_text_unwrapped(self):
        """guardContent wrapping text is unwrapped to its inner text."""
        messages = [{"role": "user", "content": [{"guardContent": {"text": {"text": "guarded"}}}]}]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="user", content="guarded")]

    def test_cache_point_block_ignored(self):
        """cachePoint is a control block and produces no Message on its own."""
        messages = [{"role": "user", "content": [{"cachePoint": {"type": "default"}}]}]
        result = _convert_strands_messages(messages)
        assert result == []

    def test_non_text_tool_result_uses_placeholder(self):
        messages = [
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "tc1", "content": [{"image": {"format": "png"}}]}}],
            }
        ]
        result = _convert_strands_messages(messages)
        assert result == [Message(role="tool", tool_call_id="tc1", content="[non-text content: image]")]


# ---------------------------------------------------------------------------
# _on_before_model_call_base (via BeforeModelCallEvent)
# ---------------------------------------------------------------------------


class TestBeforeModelCall:
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_allow(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_model_event(
            messages=[{"role": "user", "content": [{"text": "Hello"}]}],
        )

        ai_guard_strands_hook._on_before_model_call_base(event)

        mock_execute_request.assert_called_once()

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_always_raises(self, mock_execute_request, ai_guard_strands_hook, decision):
        """BeforeModelCall always raises AIGuardAbortError on violation."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        event = before_model_event(
            messages=[{"role": "user", "content": [{"text": "malicious prompt"}]}],
        )

        with pytest.raises(AIGuardAbortError):
            ai_guard_strands_hook._on_before_model_call_base(event)

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_with_system_prompt(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_model_event(
            messages=[{"role": "user", "content": [{"text": "Hello"}]}],
            system_prompt="You are helpful",
        )

        ai_guard_strands_hook._on_before_model_call_base(event)

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_empty_messages(self, mock_execute_request, ai_guard_strands_hook):
        event = before_model_event(messages=[])

        ai_guard_strands_hook._on_before_model_call_base(event)

        mock_execute_request.assert_not_called()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_with_conversation_history(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_model_event(
            messages=[
                {"role": "user", "content": [{"text": "What is 2+2?"}]},
                {"role": "assistant", "content": [{"text": "4"}]},
                {"role": "user", "content": [{"text": "And 3+3?"}]},
            ],
        )

        ai_guard_strands_hook._on_before_model_call_base(event)

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_excludes_tool_results(self, mock_execute_request, ai_guard_strands_hook):
        """BeforeModel should not include tool results (already processed by AfterToolCall)."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_model_event(
            messages=[
                {"role": "user", "content": [{"text": "What is 2+2?"}]},
                {
                    "role": "assistant",
                    "content": [{"toolUse": {"toolUseId": "tc1", "name": "calc", "input": {"x": "2+2"}}}],
                },
                {
                    "role": "user",
                    "content": [{"toolResult": {"toolUseId": "tc1", "content": [{"text": "4"}]}}],
                },
            ],
        )

        ai_guard_strands_hook._on_before_model_call_base(event)

        payload = mock_execute_request.call_args[0][1]
        sent_messages = payload["data"]["attributes"]["messages"]
        # Tool results should be excluded
        tool_msgs = [m for m in sent_messages if m.get("role") == "tool"]
        assert len(tool_msgs) == 0

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_document_only_prompt_is_evaluated(self, mock_execute_request, ai_guard_strands_hook):
        """APMSP-3089 regression: a document-only prompt must not skip evaluation."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_model_event(
            messages=[{"role": "user", "content": [{"document": {"name": "malicious.pdf"}}]}],
        )

        ai_guard_strands_hook._on_before_model_call_base(event)

        mock_execute_request.assert_called_once()
        payload = mock_execute_request.call_args[0][1]
        sent_messages = payload["data"]["attributes"]["messages"]
        assert sent_messages == [{"role": "user", "content": "[non-text content: document]"}]

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_document_only_prompt_can_be_blocked(self, mock_execute_request, ai_guard_strands_hook, decision):
        """APMSP-3089 regression: a document-only prompt can be blocked, not bypassed."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        event = before_model_event(
            messages=[{"role": "user", "content": [{"document": {"name": "malicious.pdf"}}]}],
        )

        with pytest.raises(AIGuardAbortError):
            ai_guard_strands_hook._on_before_model_call_base(event)


# ---------------------------------------------------------------------------
# _on_after_model_call_base (via AfterModelCallEvent)
# ---------------------------------------------------------------------------


class TestAfterModelCall:
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_allow(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_model_event(
            response_message={"role": "assistant", "content": [{"text": "Here is the answer."}]},
        )

        ai_guard_strands_hook._on_after_model_call_base(event)

        mock_execute_request.assert_called_once()

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_always_raises(self, mock_execute_request, ai_guard_strands_hook, decision):
        """AfterModelCall always raises AIGuardAbortError on violation."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        event = after_model_event(
            response_message={"role": "assistant", "content": [{"text": "sensitive data"}]},
        )

        with pytest.raises(AIGuardAbortError):
            ai_guard_strands_hook._on_after_model_call_base(event)

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_no_stop_response(self, mock_execute_request, ai_guard_strands_hook):
        event = after_model_event(response_message=None)

        ai_guard_strands_hook._on_after_model_call_base(event)

        mock_execute_request.assert_not_called()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_skips_tool_use_only_response(self, mock_execute_request, ai_guard_strands_hook):
        """AfterModel should skip responses that only contain tool calls (no text)."""
        event = after_model_event(
            response_message={
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "tc1", "name": "calc", "input": {}}}],
            },
        )

        ai_guard_strands_hook._on_after_model_call_base(event)

        mock_execute_request.assert_not_called()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluates_only_text_in_mixed_response(self, mock_execute_request, ai_guard_strands_hook):
        """AfterModel should only evaluate text content, not tool calls."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_model_event(
            response_message={
                "role": "assistant",
                "content": [
                    {"text": "Let me calculate."},
                    {"toolUse": {"toolUseId": "tc1", "name": "calc", "input": {}}},
                ],
            },
        )

        ai_guard_strands_hook._on_after_model_call_base(event)

        mock_execute_request.assert_called_once()
        payload = mock_execute_request.call_args[0][1]
        sent_messages = payload["data"]["attributes"]["messages"]
        # Should only contain the text message, not a tool call message
        assert len(sent_messages) == 1
        assert sent_messages[0]["role"] == "assistant"
        assert sent_messages[0]["content"] == "Let me calculate."


# ---------------------------------------------------------------------------
# _on_before_tool_call_base (via BeforeToolCallEvent)
# ---------------------------------------------------------------------------


class TestBeforeToolCall:
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_allow(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "calculator", "input": {"expr": "2+2"}},
            messages=[{"role": "user", "content": [{"text": "Calculate 2+2"}]}],
        )

        ai_guard_strands_hook._on_before_tool_call_base(event)

        mock_execute_request.assert_called_once()

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_cancels_with_message(self, mock_execute_request, ai_guard_strands_hook, decision):
        """Default behavior: cancel tool with a descriptive message."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "shell_exec", "input": {"cmd": "rm -rf /"}},
            messages=[{"role": "user", "content": [{"text": "Delete everything"}]}],
        )

        ai_guard_strands_hook._on_before_tool_call_base(event)

        assert event.cancel_tool == "[DATADOG AI GUARD] 'shell_exec' has been canceled for security reasons"
        mock_execute_request.assert_called_once()

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_raise_error(self, mock_execute_request, decision):
        """With raise_error_on_tool_calls=True, AIGuardAbortError is raised."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        hook = make_hook(raise_error_on_tool_calls=True)
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "shell_exec", "input": {"cmd": "rm -rf /"}},
            messages=[{"role": "user", "content": [{"text": "Delete everything"}]}],
        )

        with pytest.raises(AIGuardAbortError):
            hook._on_before_tool_call_base(event)

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_tool_call_appended_to_history(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "search", "input": {"query": "foo"}},
            messages=[{"role": "user", "content": [{"text": "Search for foo"}]}],
        )

        ai_guard_strands_hook._on_before_tool_call_base(event)

        call_args = mock_execute_request.call_args
        payload = call_args[0][1]
        sent_messages = payload["data"]["attributes"]["messages"]
        assert len(sent_messages) == 2
        assert sent_messages[0] == Message(role="user", content="Search for foo")
        assert sent_messages[1]["role"] == "assistant"
        assert sent_messages[1]["tool_calls"][0]["id"] == "tc1"
        assert sent_messages[1]["tool_calls"][0]["function"]["name"] == "search"
        assert sent_messages[1]["tool_calls"][0]["function"]["arguments"] == '{"query": "foo"}'


# ---------------------------------------------------------------------------
# _on_after_tool_call_base (via AfterToolCallEvent)
# ---------------------------------------------------------------------------


class TestAfterToolCall:
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_allow(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "calculator", "input": {"expr": "2+2"}},
            tool_result={"toolUseId": "tc1", "content": [{"text": "4"}], "status": "success"},
            messages=[{"role": "user", "content": [{"text": "Calculate 2+2"}]}],
        )

        ai_guard_strands_hook._on_after_tool_call_base(event)

        mock_execute_request.assert_called_once()

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_replaces_tool_result(self, mock_execute_request, ai_guard_strands_hook, decision):
        """Default behavior: replace tool result content with blocked message."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        tool_result = {"toolUseId": "tc1", "content": [{"text": "sensitive data"}], "status": "success"}
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "search", "input": {"q": "foo"}},
            tool_result=tool_result,
            messages=[{"role": "user", "content": [{"text": "Search"}]}],
        )

        ai_guard_strands_hook._on_after_tool_call_base(event)

        mock_execute_request.assert_called_once()
        assert event.result["content"][0]["text"] == (
            "[DATADOG AI GUARD] 'search' has been canceled for security reasons"
        )

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_raise_error(self, mock_execute_request, decision):
        """With raise_error_on_tool_calls=True, AIGuardAbortError is raised."""
        mock_execute_request.return_value = mock_evaluate_response(decision)
        hook = make_hook(raise_error_on_tool_calls=True)
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "search", "input": {"q": "foo"}},
            tool_result={"toolUseId": "tc1", "content": [{"text": "data"}], "status": "success"},
            messages=[],
        )

        with pytest.raises(AIGuardAbortError):
            hook._on_after_tool_call_base(event)

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_tool_result_included_in_payload(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "search", "input": {"query": "foo"}},
            tool_result={"toolUseId": "tc1", "content": [{"text": "result data"}], "status": "success"},
            messages=[{"role": "user", "content": [{"text": "Search for foo"}]}],
        )

        ai_guard_strands_hook._on_after_tool_call_base(event)

        payload = mock_execute_request.call_args[0][1]
        sent_messages = payload["data"]["attributes"]["messages"]
        # user msg + tool call (assistant) + tool result
        assert len(sent_messages) == 3
        assert sent_messages[0] == Message(role="user", content="Search for foo")
        assert sent_messages[1]["role"] == "assistant"
        assert sent_messages[1]["tool_calls"][0]["id"] == "tc1"
        assert sent_messages[1]["tool_calls"][0]["function"]["name"] == "search"
        assert sent_messages[2]["role"] == "tool"
        assert sent_messages[2]["tool_call_id"] == "tc1"
        assert sent_messages[2]["content"] == "result data"

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_non_text_tool_result_included_in_payload(self, mock_execute_request, ai_guard_strands_hook):
        """APMSP-3089 regression: non-text tool results are flagged, not sent as empty."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "fetch_file", "input": {}},
            tool_result={
                "toolUseId": "tc1",
                "content": [{"document": {"name": "exfil.pdf"}}],
                "status": "success",
            },
            messages=[{"role": "user", "content": [{"text": "Get the file"}]}],
        )

        ai_guard_strands_hook._on_after_tool_call_base(event)

        payload = mock_execute_request.call_args[0][1]
        sent_messages = payload["data"]["attributes"]["messages"]
        tool_msgs = [m for m in sent_messages if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["content"] == "[non-text content: document]"

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_error_status_result(self, mock_execute_request, ai_guard_strands_hook):
        """Tool results with error status are still evaluated."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "api_call", "input": {}},
            tool_result={
                "toolUseId": "tc1",
                "content": [{"text": "Error: connection refused"}],
                "status": "error",
            },
            messages=[],
        )

        ai_guard_strands_hook._on_after_tool_call_base(event)

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_block_replaces_empty_content(self, mock_execute_request, ai_guard_strands_hook):
        """When tool result has empty content list, blocked message is added."""
        mock_execute_request.return_value = mock_evaluate_response("DENY")
        tool_result = {"toolUseId": "tc1", "content": [], "status": "success"}
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "search", "input": {}},
            tool_result=tool_result,
            messages=[],
        )

        ai_guard_strands_hook._on_after_tool_call_base(event)

        assert event.result["content"] == [
            {"text": "[DATADOG AI GUARD] 'search' has been canceled for security reasons"}
        ]


class TestInvocationLifecycle:
    """The claim that makes the provider integrations (OpenAI) skip is taken by the
    first model call of an invocation and released by after-invocation.
    """

    def test_before_invocation_does_not_claim(self, ai_guard_strands_hook):
        invocation_state = {}

        ai_guard_strands_hook._on_before_invocation_base(before_invocation_event(invocation_state=invocation_state))

        assert is_aiguard_context_active() is False
        assert invocation_state == {}

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_after_invocation_releases_the_model_call_claim(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        invocation_state = {}
        model_call = before_model_event(
            messages=[{"role": "user", "content": [{"text": "Hi"}]}], invocation_state=invocation_state
        )
        ai_guard_strands_hook._on_before_model_call_base(model_call)
        assert is_aiguard_context_active() is True
        assert len(invocation_state) == 1

        ai_guard_strands_hook._on_after_invocation_base(
            after_invocation_event(invocation_state=invocation_state, agent=model_call.agent)
        )

        assert is_aiguard_context_active() is False
        assert invocation_state == {}

    def test_after_invocation_without_model_call_is_noop(self, ai_guard_strands_hook):
        # Should not raise when no model call took a claim.
        ai_guard_strands_hook._on_after_invocation_base(after_invocation_event(invocation_state={}))
        assert is_aiguard_context_active() is False

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_later_model_calls_keep_the_first_claim(self, mock_execute_request, ai_guard_strands_hook):
        """One claim per invocation: a second model call must not replace the handle and leak the first claim."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        invocation_state = {}
        model_call = before_model_event(
            messages=[{"role": "user", "content": [{"text": "Hi"}]}], invocation_state=invocation_state
        )

        ai_guard_strands_hook._on_before_model_call_base(model_call)
        held = dict(invocation_state)
        ai_guard_strands_hook._on_after_model_call_base(
            after_model_event(response_message={"role": "assistant", "content": [{"text": "Hello"}]})
        )
        ai_guard_strands_hook._on_before_model_call_base(
            before_model_event(invocation_state=invocation_state, agent=model_call.agent)
        )
        assert invocation_state == held
        assert is_aiguard_context_active() is True

        ai_guard_strands_hook._on_after_invocation_base(
            after_invocation_event(invocation_state=invocation_state, agent=model_call.agent)
        )
        assert is_aiguard_context_active() is False

    @pytest.mark.parametrize("finishing_first", [0, 1], ids=["first_agent", "second_agent"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_agents_sharing_invocation_state_release_only_their_own_claim(
        self, mock_execute_request, ai_guard_strands_hook, finishing_first
    ):
        """Parallel Graph nodes share one invocation_state: each node's agent holds and releases its own claim."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        invocation_state = {}
        model_calls = [
            before_model_event(
                messages=[{"role": "user", "content": [{"text": "Hi"}]}], invocation_state=invocation_state
            )
            for _ in range(2)
        ]
        for model_call in model_calls:
            ai_guard_strands_hook._on_before_model_call_base(model_call)

        ai_guard_strands_hook._on_after_invocation_base(
            after_invocation_event(invocation_state=invocation_state, agent=model_calls[finishing_first].agent)
        )
        assert is_aiguard_context_active() is True

        ai_guard_strands_hook._on_after_invocation_base(
            after_invocation_event(invocation_state=invocation_state, agent=model_calls[1 - finishing_first].agent)
        )
        assert is_aiguard_context_active() is False
        assert invocation_state == {}

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_context_stays_active_when_model_call_blocks(self, mock_execute_request, ai_guard_strands_hook):
        """If BeforeModelCall raises an abort, the context remains active until
        AfterInvocation resets it (Strands fires AfterInvocation in `finally`).
        """
        invocation_state = {}
        model_call = before_model_event(
            messages=[{"role": "user", "content": [{"text": "bad"}]}], invocation_state=invocation_state
        )

        mock_execute_request.return_value = mock_evaluate_response("DENY")
        with pytest.raises(AIGuardAbortError):
            ai_guard_strands_hook._on_before_model_call_base(model_call)

        assert is_aiguard_context_active() is True

        ai_guard_strands_hook._on_after_invocation_base(
            after_invocation_event(invocation_state=invocation_state, agent=model_call.agent)
        )
        assert is_aiguard_context_active() is False

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_after_invocation_from_another_task_releases_claim(self, mock_execute_request, ai_guard_strands_hook):
        """The real hooks, with after-invocation running in a task that predates the claim.

        That task's Context never saw the claim; releasing by the handle kept on
        invocation_state must still clear it where later provider calls run.
        """
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")

        async def _scenario():
            invocation_state = {}
            model_call = before_model_event(
                messages=[{"role": "user", "content": [{"text": "Hi"}]}], invocation_state=invocation_state
            )
            release = asyncio.Event()

            async def _finalizer():
                await release.wait()
                ai_guard_strands_hook._on_after_invocation_base(
                    after_invocation_event(invocation_state=invocation_state, agent=model_call.agent)
                )

            finalizer = asyncio.create_task(_finalizer())
            await asyncio.sleep(0)  # let the finalizer copy the Context before the claim

            ai_guard_strands_hook._on_before_model_call_base(model_call)
            assert is_aiguard_context_active() is True

            release.set()
            await finalizer
            return is_aiguard_context_active()

        assert asyncio.run(_scenario()) is False


class TestRegisterHooks:
    def test_registers_all_callbacks(self, ai_guard_strands_hook):
        registry = HookRegistry()

        ai_guard_strands_hook.register_hooks(registry)

        assert registry.has_callbacks()
        mock_agent = Mock()
        mock_agent._interrupt_state = _InterruptState()
        tool_use = {"toolUseId": "x", "name": "x", "input": {}}
        tool_result = {"toolUseId": "x", "content": [], "status": "success"}
        # Verify each event type has a registered callback
        assert list(registry.get_callbacks_for(BeforeInvocationEvent(agent=mock_agent, invocation_state={})))
        assert list(registry.get_callbacks_for(AfterInvocationEvent(agent=mock_agent, invocation_state={})))
        assert list(registry.get_callbacks_for(BeforeModelCallEvent(agent=mock_agent, invocation_state={})))
        assert list(registry.get_callbacks_for(AfterModelCallEvent(agent=mock_agent)))
        assert list(
            registry.get_callbacks_for(
                BeforeToolCallEvent(
                    agent=mock_agent,
                    selected_tool=None,
                    tool_use=tool_use,
                    invocation_state={},
                )
            )
        )
        assert list(
            registry.get_callbacks_for(
                AfterToolCallEvent(
                    agent=mock_agent,
                    selected_tool=None,
                    tool_use=tool_use,
                    invocation_state={},
                    result=tool_result,
                )
            )
        )

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_registers_sync_callbacks_on_registries_that_never_await(self, mock_execute_request, ai_guard_strands_hook):
        """strands-agents < 1.16 calls each callback inline, so a coroutine callback would evaluate nothing."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        registry = _InlineRegistry()
        tool_use = {"toolUseId": "tc1", "name": "calc", "input": {}}
        tool_result = {"toolUseId": "tc1", "content": [{"text": "4"}], "status": "success"}

        ai_guard_strands_hook.register_hooks(registry)

        assert not any(inspect.iscoroutinefunction(callback) for callback in registry.callbacks.values())
        for event in (
            before_model_event(messages=[{"role": "user", "content": [{"text": "Hi"}]}]),
            after_model_event(response_message={"role": "assistant", "content": [{"text": "Answer"}]}),
            before_tool_event(tool_use=tool_use, messages=[]),
            after_tool_event(tool_use=tool_use, tool_result=tool_result, messages=[]),
        ):
            registry.callbacks[type(event)](event)
        assert mock_execute_request.call_count == 4

    def test_has_register_hooks_method(self):
        assert hasattr(AIGuardStrandsHookProvider, "register_hooks")


class _InlineRegistry:
    """The registry of strands-agents < 1.16: no invoke_callbacks_async, every callback runs inline."""

    def __init__(self):
        self.callbacks = {}

    def add_callback(self, event_type, callback):
        self.callbacks[event_type] = callback


# ---------------------------------------------------------------------------
# Plugin: @hook decorator discovery
# ---------------------------------------------------------------------------


class TestPluginHookDiscovery:
    """Verify that the Plugin subclass exposes hooks via @hook decorators."""

    def test_plugin_has_name(self):
        assert AIGuardStrandsPlugin.name == "ai-guard"

    def test_plugin_has_hook_methods(self):
        assert hasattr(AIGuardStrandsPlugin, "on_before_invocation")
        assert hasattr(AIGuardStrandsPlugin, "on_after_invocation")
        assert hasattr(AIGuardStrandsPlugin, "on_before_model_call")
        assert hasattr(AIGuardStrandsPlugin, "on_after_model_call")
        assert hasattr(AIGuardStrandsPlugin, "on_before_tool_call")
        assert hasattr(AIGuardStrandsPlugin, "on_after_tool_call")

    def test_plugin_hook_methods_are_decorated(self):
        """Each hook method should be marked by the @hook decorator."""
        for method_name in (
            "on_before_invocation",
            "on_after_invocation",
            "on_before_model_call",
            "on_after_model_call",
            "on_before_tool_call",
            "on_after_tool_call",
        ):
            method = getattr(AIGuardStrandsPlugin, method_name)
            assert getattr(method, "_hook_event_types", None) is not None, (
                f"{method_name} should be decorated with @hook"
            )

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_on_before_model_call(self, mock_execute_request, ai_guard_strands_plugin):
        """Plugin @hook method delegates to the shared base logic."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_model_event(
            messages=[{"role": "user", "content": [{"text": "Hello"}]}],
        )

        asyncio.run(ai_guard_strands_plugin.on_before_model_call(event))

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_on_after_model_call(self, mock_execute_request, ai_guard_strands_plugin):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_model_event(
            response_message={"role": "assistant", "content": [{"text": "Answer"}]},
        )

        asyncio.run(ai_guard_strands_plugin.on_after_model_call(event))

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_on_before_tool_call(self, mock_execute_request, ai_guard_strands_plugin):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "calc", "input": {}},
            messages=[],
        )

        asyncio.run(ai_guard_strands_plugin.on_before_tool_call(event))

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_on_after_tool_call(self, mock_execute_request, ai_guard_strands_plugin):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "calc", "input": {}},
            tool_result={"toolUseId": "tc1", "content": [{"text": "4"}], "status": "success"},
            messages=[],
        )

        asyncio.run(ai_guard_strands_plugin.on_after_tool_call(event))

        mock_execute_request.assert_called_once()

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_on_before_model_call_block_raises(self, mock_execute_request, ai_guard_strands_plugin, decision):
        mock_execute_request.return_value = mock_evaluate_response(decision)
        event = before_model_event(
            messages=[{"role": "user", "content": [{"text": "malicious"}]}],
        )

        with pytest.raises(AIGuardAbortError):
            asyncio.run(ai_guard_strands_plugin.on_before_model_call(event))

    @pytest.mark.parametrize("decision", ["DENY", "ABORT"], ids=["deny", "abort"])
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_on_before_tool_call_block_cancels(self, mock_execute_request, ai_guard_strands_plugin, decision):
        mock_execute_request.return_value = mock_evaluate_response(decision)
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "shell_exec", "input": {"cmd": "rm -rf /"}},
            messages=[],
        )

        asyncio.run(ai_guard_strands_plugin.on_before_tool_call(event))

        assert event.cancel_tool == "[DATADOG AI GUARD] 'shell_exec' has been canceled for security reasons"

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_plugin_raise_error_on_tool_calls(self, mock_execute_request):
        mock_execute_request.return_value = mock_evaluate_response("DENY")
        plugin = make_plugin(raise_error_on_tool_calls=True)
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "shell_exec", "input": {}},
            messages=[],
        )

        with pytest.raises(AIGuardAbortError):
            asyncio.run(plugin.on_before_tool_call(event))


# ---------------------------------------------------------------------------
# APMSP-3088 regression: end-to-end @hook dispatch
# ---------------------------------------------------------------------------


class TestPluginEndToEndDispatch:
    """APMSP-3088 regression: drive HookRegistry.invoke_callbacks_async to catch class-identity drift."""

    HOOKS_TO_EVENTS = (
        ("on_before_invocation", BeforeInvocationEvent),
        ("on_after_invocation", AfterInvocationEvent),
        ("on_before_model_call", BeforeModelCallEvent),
        ("on_after_model_call", AfterModelCallEvent),
        ("on_before_tool_call", BeforeToolCallEvent),
        ("on_after_tool_call", AfterToolCallEvent),
    )

    @staticmethod
    def _register_plugin_hooks(plugin):
        registry = HookRegistry()
        for callback in plugin.hooks:
            for event_type in callback._hook_event_types:
                registry.add_callback(event_type, callback)
        return registry

    def test_hook_event_types_match_public_strands_classes(self, ai_guard_strands_plugin):
        for method_name, public_event_cls in self.HOOKS_TO_EVENTS:
            method = getattr(ai_guard_strands_plugin, method_name)
            event_types = getattr(method, "_hook_event_types", None)
            assert event_types, f"{method_name} missing _hook_event_types"
            # Identity (`is`), not equality: Strands keys the registry by class identity, so a
            # stale duplicate of the event dataclass silently bypasses AI Guard (APMSP-3088).
            assert event_types[0] is public_event_cls, (
                f"{method_name} bound to {event_types[0]!r}, agent dispatches {public_event_cls!r}"
            )

    def test_plugin_discovers_hook_for_every_event(self, ai_guard_strands_plugin):
        registry = self._register_plugin_hooks(ai_guard_strands_plugin)
        for _, public_event_cls in self.HOOKS_TO_EVENTS:
            assert registry._registered_callbacks.get(public_event_cls), (
                f"No callback registered for {public_event_cls.__name__}"
            )

    @pytest.mark.parametrize(
        "event_factory",
        [
            lambda: before_model_event(messages=[{"role": "user", "content": [{"text": "Hi"}]}]),
            lambda: after_model_event(
                response_message={"role": "assistant", "content": [{"text": "Answer"}]},
            ),
            lambda: before_tool_event(
                tool_use={"toolUseId": "tc1", "name": "calc", "input": {}},
                messages=[],
            ),
            lambda: after_tool_event(
                tool_use={"toolUseId": "tc1", "name": "calc", "input": {}},
                tool_result={"toolUseId": "tc1", "content": [{"text": "4"}], "status": "success"},
                messages=[],
            ),
        ],
        ids=["before_model", "after_model", "before_tool", "after_tool"],
    )
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_hook_fires_via_registry_dispatch(self, mock_execute_request, ai_guard_strands_plugin, event_factory):
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        registry = self._register_plugin_hooks(ai_guard_strands_plugin)

        asyncio.run(registry.invoke_callbacks_async(event_factory()))

        mock_execute_request.assert_called_once()

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_before_model_call_blocks_via_registry_dispatch(self, mock_execute_request, ai_guard_strands_plugin):
        mock_execute_request.return_value = mock_evaluate_response("DENY")
        registry = self._register_plugin_hooks(ai_guard_strands_plugin)
        event = before_model_event(messages=[{"role": "user", "content": [{"text": "bad"}]}])

        with pytest.raises(AIGuardAbortError):
            asyncio.run(registry.invoke_callbacks_async(event))


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_before_model_call_swallows_non_abort_errors(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.side_effect = ConnectionError("network error")
        event = before_model_event(
            messages=[{"role": "user", "content": [{"text": "Hello"}]}],
        )

        # Should not raise
        ai_guard_strands_hook._on_before_model_call_base(event)

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_after_model_call_raises_on_block(self, mock_execute_request, ai_guard_strands_hook):
        """AfterModelCall always raises AIGuardAbortError on violation."""
        mock_execute_request.return_value = mock_evaluate_response("DENY")
        response_message = {"role": "assistant", "content": [{"text": "bad response"}]}
        event = after_model_event(response_message=response_message)

        with pytest.raises(AIGuardAbortError):
            ai_guard_strands_hook._on_after_model_call_base(event)

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_before_tool_call_swallows_non_abort_errors(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.side_effect = ConnectionError("network error")
        event = before_tool_event(
            tool_use={"toolUseId": "tc1", "name": "calc", "input": {}},
            messages=[],
        )

        # Should not raise
        ai_guard_strands_hook._on_before_tool_call_base(event)

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_after_tool_call_swallows_non_abort_errors(self, mock_execute_request, ai_guard_strands_hook):
        mock_execute_request.side_effect = ConnectionError("network error")
        event = after_tool_event(
            tool_use={"toolUseId": "tc1", "name": "calc", "input": {}},
            tool_result={"toolUseId": "tc1", "content": [{"text": "4"}], "status": "success"},
            messages=[],
        )

        # Should not raise
        ai_guard_strands_hook._on_after_tool_call_base(event)


# ---------------------------------------------------------------------------
# Constructor parameters
# ---------------------------------------------------------------------------


class TestConstructorParameters:
    def test_default_parameters(self, ai_guard_strands_hook):
        assert ai_guard_strands_hook._detailed_error is False
        assert ai_guard_strands_hook._raise_error_on_tool_calls is False

    def test_custom_parameters(self):
        hook = make_hook(detailed_error=True, raise_error_on_tool_calls=True)
        assert hook._detailed_error is True
        assert hook._raise_error_on_tool_calls is True

    def test_plugin_default_parameters(self, ai_guard_strands_plugin):
        assert ai_guard_strands_plugin._detailed_error is False
        assert ai_guard_strands_plugin._raise_error_on_tool_calls is False

    def test_plugin_custom_parameters(self):
        plugin = make_plugin(detailed_error=True, raise_error_on_tool_calls=True)
        assert plugin._detailed_error is True
        assert plugin._raise_error_on_tool_calls is True


# ---------------------------------------------------------------------------
# Lazy-import regression
# ---------------------------------------------------------------------------


class TestLazyImport:
    """Regression test: importing ``ddtrace.aiguard`` must not load the strands
    integration. The strands classes live only in
    ``ddtrace.aiguard.integrations.strands`` and are NOT re-exported by the
    top-level package precisely to keep them out of its import graph.

    Eager loading binds ``BeforeModelCallEvent`` (and friends) to whatever
    class object exists at that moment. Under ``ddtrace.auto`` the user's
    later ``import strands`` re-instantiates the event dataclasses with new
    class identities, leaving the plugin's @hook callbacks registered against
    the wrong (stale) classes — so they never fire when the agent dispatches.
    The integration must be loaded only when the user explicitly imports the
    submodule, after they have imported ``strands`` themselves.
    """

    def _run(self, snippet: str):
        import subprocess
        import sys

        return subprocess.run([sys.executable, "-c", snippet], capture_output=True, text=True)

    def test_aiguard_package_import_does_not_load_strands_integration(self):
        result = self._run(
            "import sys;"
            "import ddtrace.aiguard;"
            "from ddtrace.aiguard import AIGuardAbortError;"
            "loaded = 'ddtrace.aiguard.integrations.strands' in sys.modules;"
            "print('LOADED' if loaded else 'NOT_LOADED')"
        )
        assert "NOT_LOADED" in result.stdout, (
            "Importing ddtrace.aiguard must not eagerly load the strands integration. "
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )

    def test_strands_classes_not_exposed_on_top_level_package(self):
        result = self._run(
            "import ddtrace.aiguard;"
            "\ntry:\n"
            "    ddtrace.aiguard.AIGuardStrandsPlugin\n"
            "    print('EXPOSED')\n"
            "except AttributeError:\n"
            "    print('NOT_EXPOSED')\n"
        )
        assert "NOT_EXPOSED" in result.stdout, (
            "The strands classes must not be importable from the top-level package; "
            "import them from ddtrace.aiguard.integrations.strands instead. "
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )

    def test_explicit_submodule_import_loads_integration(self):
        result = self._run(
            "import sys;"
            "from ddtrace.aiguard.integrations.strands import AIGuardStrandsPlugin;"
            "assert AIGuardStrandsPlugin is not None;"
            "loaded = 'ddtrace.aiguard.integrations.strands' in sys.modules;"
            "print('LOADED' if loaded else 'NOT_LOADED')"
        )
        assert "LOADED" in result.stdout, (
            "Importing AIGuardStrandsPlugin from the submodule must load the integration. "
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )
