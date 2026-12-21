from typing import Any
from typing import Optional

from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_TYPE
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.llmobs._constants import CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_1H_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_5M_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import PROPAGATED_SESSION_ID_KEY
from ddtrace.llmobs._constants import REASONING_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._integrations.utils import anthropic_cache_write_split
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import add_span_link
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import ToolCall
from ddtrace.llmobs.types import ToolResult


log = get_logger(__name__)

CLAUDE_OPTIONS_KEYS = ("max_turns", "max_thinking_tokens", "max_budget_usd")
# ClaudeAgentOptions fields that shape how the model generates, reported as the manifest's model_settings.
_MODEL_SETTINGS_OPTIONS = ("effort", "thinking", "max_thinking_tokens", "fallback_model")
# ResultMessage fields reported on the agent span: what the run cost, how long it took and how it ended.
_RESULT_METADATA_FIELDS = ("total_cost_usd", "duration_ms", "duration_api_ms", "num_turns")
# Per-turn values the API reports in the message usage, reported on the llm span.
_USAGE_METADATA_KEYS = ("service_tier", "inference_geo", "speed")
_MCP_TOOL_PREFIX = "mcp__"
_CONTEXT_EXCLUDED_SECTIONS = {"Free space", "Autocompact buffer"}


def _system_message_subtype(msg: Any, data: dict[str, Any]) -> str:
    """Return a SystemMessage's subtype. Old SDK versions only carry it inside data."""
    return _get_attr(msg, "subtype", None) or data.get("subtype") or ""


def _mcp_server_of_tool(tool_name: str) -> str:
    """Return the MCP server of a tool the CLI names mcp__<server>__<tool>, or "" for other tools."""
    if not tool_name.startswith(_MCP_TOOL_PREFIX):
        return ""
    server, separator, _ = tool_name[len(_MCP_TOOL_PREFIX) :].partition("__")
    return server if separator else ""


def _last_result_message(response: Any) -> Any:
    if not isinstance(response, list):
        return None
    return next((msg for msg in reversed(response) if type(msg).__name__ == "ResultMessage"), None)


def _ends_with_assistant_text(messages: list[Message], text: str) -> bool:
    """Whether the trailing assistant messages already hold text, as one message or split across several."""
    trailing: list[str] = []
    for message in reversed(messages):
        if message.get("role") != "assistant":
            break
        content = message.get("content") or ""
        if content:
            trailing.insert(0, content)
    return text in trailing or text in ("".join(trailing), "\n".join(trailing))


class ClaudeAgentSdkIntegration(BaseLLMIntegration):
    _integration_name = "claude_agent_sdk"
    # The span links are chosen in ddtrace/contrib/internal/claude_agent_sdk/_streaming.py,
    # because they are driven by SDK stream events (AssistantMessage / UserMessage / etc.)
    # processed in the per-invocation ClaudeAgentSdkAsyncStreamHandler, which passes them
    # as (span_id, trace_id) pairs in kwargs["span_links"].

    def _set_base_span_tags(self, span: _LLMObsSpan, **kwargs: Any) -> None:
        """claude_agent_sdk spans carry no provider or model tags at start."""

    def _llmobs_span_kind(self, operation_id: str, span: _LLMObsSpan, **kwargs: Any) -> Optional[str]:
        # Known at start for agent attribution.
        return "agent" if kwargs.get("operation") in ("query", "request") else None

    def _llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        for span_id, trace_id in kwargs.get("span_links") or ():
            add_span_link(span, span_id, trace_id, "output", "input")
        if operation in ("tool", "llm", "step"):
            # The agent span reports the CLI session in its metadata when the user's session takes precedence.
            self._set_cli_session(span, kwargs.get("cli_session_id"))
        if operation == "tool":
            self._llmobs_set_tool_tags(span, kwargs)
        elif operation in ("llm", "step"):
            self._llmobs_set_llm_tags(span, response, kwargs, kind=operation)
        else:
            self._llmobs_set_agent_tags(span, args, kwargs, response)

    _APM_SHADOW_SPAN_KIND_BY_OPERATION = {"tool": "tool", "step": "step", "llm": "llm"}

    def _set_apm_shadow_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        span_kind = self._APM_SHADOW_SPAN_KIND_BY_OPERATION.get(operation, "agent")
        metrics: dict[str, int] = {}
        model_name = None
        model_provider = None
        if span_kind == "llm":
            model_provider = "anthropic"
            if response is not None:
                model_name = _get_attr(response, "model", None)
                if _get_attr(response, "usage", None):
                    metrics = self._extract_usage(response)
        self._apply_shadow_metrics(
            span,
            metrics,
            span_kind,
            model_name=model_name,
            model_provider=model_provider,
        )

    def _extract_llm_input_messages(self, kwargs: dict[str, Any]) -> list[Message]:
        """Return the input of an llm or step span: the prompt followed by the conversation so far.

        kwargs["history"] holds the (role, SDK content) turns that followed the prompt.
        """
        messages = self._extract_input_messages(kwargs.get("prompt") or "", kwargs.get("prompt_values"))
        for role, content in kwargs.get("history") or ():
            messages.extend(self.parse_content_blocks(role, content))
        return messages

    def _llmobs_set_llm_tags(
        self, span: _LLMObsSpan, response: Optional[Any], kwargs: Optional[dict[str, Any]] = None, kind: str = "llm"
    ) -> None:
        model = (_get_attr(response, "model", "") or "") if response is not None else ""
        output_messages: list[Message] = []
        metrics: dict[str, int] = {}
        metadata: dict[str, Any] = {}
        if response is not None and kind == "llm":
            metadata = self._extract_turn_metadata(response)
        if response is not None:
            content = _get_attr(response, "content", []) or []
            output_messages = self.parse_content_blocks("assistant", content)
            if _get_attr(response, "usage", None):
                metrics = self._extract_usage(response)
            error_type, error_message = self._extract_assistant_error(response)
            if error_type:
                span.error = 1
                span.set_tag(ERROR_TYPE, error_type)
                span.set_tag(ERROR_MSG, error_message)
        input_messages = self._extract_llm_input_messages(kwargs or {})
        _annotate_llmobs_span_data(
            span,
            kind=kind,
            model_name=model if kind == "llm" else None,
            model_provider="anthropic" if kind == "llm" else None,
            input_messages=input_messages or None,
            output_messages=output_messages or [Message(content="")],
            metadata=metadata or None,
            metrics=metrics or None,
        )

    def _extract_turn_metadata(self, response: Any) -> dict[str, Any]:
        """Return how one model turn ended and where it was served, as the API reported it."""
        metadata: dict[str, Any] = {}
        stop_reason = _get_attr(response, "stop_reason", None)
        if stop_reason:
            metadata["stop_reason"] = stop_reason
        usage = _get_attr(response, "usage", None)
        if isinstance(usage, dict):
            for key in _USAGE_METADATA_KEYS:
                value = usage.get(key)
                if isinstance(value, str) and value:
                    metadata[key] = value
        return metadata

    def _llmobs_set_tool_tags(self, span: _LLMObsSpan, kwargs: dict[str, Any]) -> None:
        tool_input = kwargs.get("tool_input", {})
        tool_output = kwargs.get("tool_output", "")
        tool_id = kwargs.get("tool_id", "")
        metadata: dict[str, Any] = {"tool_id": tool_id}
        mcp_server = _mcp_server_of_tool(kwargs.get("tool_name") or "")
        if mcp_server:
            metadata["mcp_server"] = mcp_server

        _annotate_llmobs_span_data(
            span, kind="tool", input_value=tool_input, output_value=tool_output, metadata=metadata
        )

    def _llmobs_set_agent_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
    ) -> None:
        prompt = get_argument_value(args, kwargs, 0, "prompt", optional=True) or ""
        model = span.get_tag("claude_agent_sdk.request.model") or ""

        metadata = self._extract_metadata(kwargs, self._extract_model_context_window(response, model))

        prompt_wrapper = kwargs.get("prompt_wrapper")
        input_messages = self._extract_input_messages(
            prompt, list(prompt_wrapper.captured_values) if prompt_wrapper is not None else None
        )

        output_messages: list[Message] = [Message(content="")]
        metrics: dict[str, int] = {}
        init_system_message: dict[str, Any] = {}
        if not span.error and response is not None:
            output_messages, metrics, init_system_message, stop_reason, assistant_error = self._extract_output_data(
                response
            )
            if stop_reason:
                metadata["stop_reason"] = stop_reason
            metadata.update(self._extract_result_metadata(response))
            error_type, error_message = assistant_error
            if error_type:
                span.error = 1
                span.set_tag(ERROR_TYPE, error_type)
                span.set_tag(ERROR_MSG, error_message)

        # Also for a failed run: the CLI may have reported its session before the failure.
        cli_session_id = self._set_cli_session(span, self._extract_cli_session_id(response))
        if cli_session_id:
            metadata["cli_session_id"] = cli_session_id

        agent_manifest = self._build_agent_manifest(model, metadata, init_system_message, kwargs.get("options"))

        _annotate_llmobs_span_data(
            span,
            kind="agent",
            model_name=model,
            input_value=input_messages,
            metadata=metadata,
            output_value=output_messages,
            metrics=metrics,
            agent_manifest=agent_manifest,
        )

    def _build_agent_manifest(
        self, model: str, metadata: dict[str, Any], init_system_message: dict[str, Any], options: Any = None
    ) -> dict[str, Any]:
        manifest: dict[str, Any] = {}
        manifest["framework"] = "Claude Agent SDK"
        if model:
            manifest["model"] = model
        instructions = self._extract_instructions(_get_attr(options, "system_prompt", None))
        if instructions:
            manifest["instructions"] = instructions
        model_settings = self._extract_model_settings(options)
        if model_settings:
            manifest["model_settings"] = model_settings
        agent_settings = self._extract_agent_settings(options, init_system_message)
        if agent_settings:
            manifest["agent_settings"] = agent_settings
        handoffs = self._extract_subagents(options, init_system_message)
        if handoffs:
            manifest["handoffs"] = handoffs
        if init_system_message:
            tools = init_system_message.get("tools", []) or []
            manifest["tools"] = [{"name": tool} for tool in tools]
        if init_system_message:
            mcp_servers = init_system_message.get("mcp_servers", []) or []
            manifest["dependencies"] = {"mcp_servers": mcp_servers}
        if "max_turns" in metadata:
            manifest["max_iterations"] = metadata["max_turns"]
        return manifest

    @staticmethod
    def _extract_instructions(system_prompt: Any) -> str:
        """Return the caller's system prompt.

        A preset ({"type": "preset", "preset": "claude_code", "append": ...}) is Claude Code's own prompt, which the
        CLI builds and ddtrace never sees, so only the text the caller appends to it is reported.
        """
        if isinstance(system_prompt, str):
            return system_prompt
        if isinstance(system_prompt, dict):
            append = system_prompt.get("append")
            return append if isinstance(append, str) else ""
        return ""

    @staticmethod
    def _extract_model_settings(options: Any) -> dict[str, Any]:
        settings: dict[str, Any] = {}
        for key in _MODEL_SETTINGS_OPTIONS:
            value = _get_attr(options, key, None)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool) and value:
                settings[key] = value
            elif isinstance(value, dict) and value:
                # thinking is a small config dict such as {"type": "enabled", "budget_tokens": 1024}.
                settings[key] = {k: v for k, v in value.items() if isinstance(v, (str, int, float, bool))}
        output_format = _get_attr(options, "output_format", None)
        # Only the kind of output is recorded; the JSON schema itself can be large.
        if isinstance(output_format, dict) and isinstance(output_format.get("type"), str):
            settings["output_format"] = output_format["type"]
        return settings

    @staticmethod
    def _extract_agent_settings(options: Any, init_system_message: dict[str, Any]) -> dict[str, Any]:
        """Return the permission settings that decide which tools the agent may run, and its spending limit."""
        settings: dict[str, Any] = {}
        permission_mode = _get_attr(options, "permission_mode", None) or init_system_message.get("permissionMode")
        if isinstance(permission_mode, str) and permission_mode:
            settings["permission_mode"] = permission_mode
        for key in ("allowed_tools", "disallowed_tools"):
            tools = _get_attr(options, key, None)
            if isinstance(tools, (list, tuple)) and tools:
                settings[key] = [str(tool) for tool in tools]
        max_budget_usd = _get_attr(options, "max_budget_usd", None)
        if isinstance(max_budget_usd, (int, float)) and not isinstance(max_budget_usd, bool):
            settings["max_budget_usd"] = max_budget_usd
        return settings

    @staticmethod
    def _extract_subagents(options: Any, init_system_message: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the subagents the agent can hand work to: the caller's own, else those the CLI reported."""
        agents = _get_attr(options, "agents", None)
        if isinstance(agents, dict) and agents:
            handoffs: list[dict[str, Any]] = []
            for name, definition in agents.items():
                handoff: dict[str, Any] = {"agent_name": str(name)}
                description = _get_attr(definition, "description", None)
                if isinstance(description, str) and description:
                    handoff["handoff_description"] = description
                handoffs.append(handoff)
            return handoffs
        init_agents = init_system_message.get("agents")
        if isinstance(init_agents, list):
            return [{"agent_name": name} for name in init_agents if isinstance(name, str) and name]
        return []

    @staticmethod
    def adopt_cli_session(span: _LLMObsSpan, cli_session_id: str) -> None:
        """Put the run in the CLI's session as soon as the stream reports it, unless it has a session already.

        The agent span takes the session, so spans started under it from then on inherit it. The trace takes it as
        its default session too, if it has none, so other spans of the trace started later fall back to it and it
        propagates to downstream services.
        """
        if not _get_llmobs_data_metastruct(span) or get_llmobs_session_id(span):
            return
        _annotate_llmobs_span_data(span, session_id=cli_session_id)
        if span.context._meta.get(PROPAGATED_SESSION_ID_KEY) is None:
            span.context._meta[PROPAGATED_SESSION_ID_KEY] = cli_session_id

    @staticmethod
    def _set_cli_session(span: _LLMObsSpan, cli_session_id: Any) -> Optional[str]:
        """Use the CLI's session as the span's session unless one is already set on it or inherited.

        Returns the CLI session id when a different session took precedence, so it can still be reported.
        """
        if not isinstance(cli_session_id, str) or not cli_session_id:
            return None
        session_id = get_llmobs_session_id(span)
        if not session_id:
            _annotate_llmobs_span_data(span, session_id=cli_session_id)
            return None
        return cli_session_id if session_id != cli_session_id else None

    @staticmethod
    def _extract_cli_session_id(response: Any) -> Optional[str]:
        """Return the CLI session of a run from the first message reporting it (SystemMessages carry it in data)."""
        if not isinstance(response, list):
            return None
        for msg in response:
            session_id = _get_attr(msg, "session_id", None)
            if not session_id:
                data = _get_attr(msg, "data", None)
                session_id = data.get("session_id") if isinstance(data, dict) else None
            if isinstance(session_id, str) and session_id:
                return session_id
        return None

    def _extract_result_metadata(self, response: Any) -> dict[str, Any]:
        """Return what the CLI reported about the run in its ResultMessage: cost, timing, turns and how it ended."""
        metadata: dict[str, Any] = {}
        result = _last_result_message(response)
        if result is None:
            return metadata
        for key in _RESULT_METADATA_FIELDS:
            value = _get_attr(result, key, None)
            if value is not None and value != "" and not isinstance(value, bool):
                metadata[key] = value
        subtype = _get_attr(result, "subtype", None)
        if isinstance(subtype, str) and subtype:
            metadata["result_subtype"] = subtype
        terminal_reason = _get_attr(result, "terminal_reason", None)
        if isinstance(terminal_reason, str) and terminal_reason:
            metadata["terminal_reason"] = terminal_reason
        denials = _get_attr(result, "permission_denials", None)
        if isinstance(denials, list) and denials:
            # The denied tool's input is left out: it is whatever the model asked the tool to do.
            metadata["permission_denials"] = [
                {"tool_name": denial.get("tool_name"), "tool_use_id": denial.get("tool_use_id")}
                for denial in denials
                if isinstance(denial, dict)
            ]
        return metadata

    def _extract_input_messages(self, prompt: Any, prompt_values: Optional[list[Any]]) -> list[Message]:
        """Return the prompt as messages.

        prompt_values holds the messages captured from an AsyncIterable prompt, or None for a
        string prompt.
        """
        if prompt_values is not None:
            messages = []
            for captured_msg in prompt_values:
                if isinstance(captured_msg, dict) and "message" in captured_msg:
                    message = captured_msg.get("message", {}) or {}
                    content = message.get("content", "") or ""
                    role = message.get("role", "user") or "user"
                    messages.append(Message(content=content, role=role))
                else:
                    messages.append(Message(content=safe_json(captured_msg) or "", role="user"))
            return messages

        if isinstance(prompt, str):
            return [Message(content=prompt, role="user")]

        return [Message(content="", role="user")]

    def parse_content_blocks(self, role: str, content: Any) -> list[Message]:
        """Parses content which can be a string or a list of content blocks
        (TextBlock, ToolUseBlock, etc.) into a list of messages.
        """
        if not self.llmobs_enabled:
            return []
        messages: list[Message] = []

        if isinstance(content, str):
            messages.append(Message(content=content, role=role))
            return messages

        if not isinstance(content, list):
            return messages

        for block in content:
            block_type = type(block).__name__
            if block_type == "TextBlock":
                text = _get_attr(block, "text", "") or ""
                messages.append(Message(content=str(text), role=role))
            elif block_type == "ThinkingBlock":
                # Models that omit thinking text (display "omitted") send an empty block that carries only a
                # signature. Reporting it would show a blank reply.
                thinking = _get_attr(block, "thinking", "") or ""
                if thinking:
                    messages.append(Message(content=str(thinking), role=role))
            elif block_type == "ToolUseBlock":
                tool_name = _get_attr(block, "name", "unknown_tool")
                tool_id = _get_attr(block, "id", "")
                tool_input = _get_attr(block, "input", {})
                tool_call = ToolCall(
                    name=str(tool_name),
                    arguments=tool_input if isinstance(tool_input, dict) else {},
                    tool_id=str(tool_id),
                    type="tool_use",
                )
                messages.append(Message(content="", role=role, tool_calls=[tool_call]))
            elif block_type == "ToolResultBlock":
                tool_use_id = _get_attr(block, "tool_use_id", "")
                result_content = _get_attr(block, "content", "")
                if isinstance(result_content, str):
                    formatted_result = result_content
                else:
                    formatted_result = safe_json(result_content) or str(result_content)
                tool_result = ToolResult(
                    result=formatted_result,
                    tool_id=str(tool_use_id),
                    type="tool_result",
                )
                messages.append(Message(content="", role=role, tool_results=[tool_result]))

        return messages

    def _extract_output_data(
        self, response: Any
    ) -> tuple[list[Message], dict[str, int], dict[str, Any], str, tuple[str, str]]:
        """Extract output data from response, including output messages, usage metrics, init system message,
        stop reason, and assistant error as a (error_type, error_message) tuple.
        """
        output_messages: list[Message] = []
        metrics: dict[str, int] = {}
        init_system_message: dict[str, Any] = {}
        stop_reason: str = ""
        assistant_error: tuple[str, str] = ("", "")

        if not response or not isinstance(response, list):
            return [Message(content="")], metrics, init_system_message, stop_reason, assistant_error

        for msg in response:
            msg_type = type(msg).__name__
            if msg_type == "AssistantMessage":
                content = _get_attr(msg, "content", []) or []
                output_messages.extend(self.parse_content_blocks("assistant", content))
                if not assistant_error[0]:
                    assistant_error = self._extract_assistant_error(msg)
            elif msg_type == "SystemMessage":
                # SystemMessages are control frames from the CLI to the SDK (init, status, thinking_tokens, ...)
                # that the model never sees, so none of them belong in the output. Only the init frame describes
                # the agent; the CLI sends other frames after it, which must not replace it.
                data = _get_attr(msg, "data", {}) or {}
                if isinstance(data, dict) and _system_message_subtype(msg, data) == "init":
                    init_system_message = data
            elif msg_type == "UserMessage":
                content = _get_attr(msg, "content", "") or ""
                output_messages.extend(self.parse_content_blocks("user", content))
            elif msg_type == "ResultMessage":
                if not stop_reason:
                    stop_reason = _get_attr(msg, "stop_reason", "") or ""
                if not metrics:
                    metrics = self._extract_usage(msg)
                result = _get_attr(msg, "result", "") or ""
                # result repeats the final assistant text, which is already in the output.
                if result and not _ends_with_assistant_text(output_messages, str(result)):
                    output_messages.append(Message(content=str(result), role="assistant"))
                structured_output = _get_attr(msg, "structured_output", None)
                if structured_output is not None:
                    output_messages.append(
                        Message(content=safe_json(structured_output) or str(structured_output), role="assistant")
                    )

        return output_messages or [Message(content="")], metrics, init_system_message, stop_reason, assistant_error

    def _extract_assistant_error(self, msg: Any) -> tuple[str, str]:
        """Return (error_type, error_message) for an AssistantMessage carrying an error.

        The SDK's ``AssistantMessage.error`` is a coarse category literal (e.g. "unknown",
        "invalid_request", "rate_limit") with no structured payload — the descriptive
        message, such as the raw ``API Error: {...}`` text returned by the API, lives in
        the message's ``TextBlock`` content instead. We keep the category as the error type
        and surface that content text as the error message, falling back to the category
        when no text content is present.
        """
        error = _get_attr(msg, "error", None)
        if not error:
            return "", ""
        error_type = str(error)
        content = _get_attr(msg, "content", []) or []
        text_parts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if type(block).__name__ == "TextBlock":
                    text = _get_attr(block, "text", "") or ""
                    if text:
                        text_parts.append(str(text))
        error_message = "\n".join(text_parts) or error_type
        return error_type, error_message

    def _extract_usage(self, message: Any) -> dict[str, int]:
        metrics: dict[str, int] = {}
        usage = _get_attr(message, "usage", None) or {}
        if usage and isinstance(usage, dict):
            input_tokens = usage.get("input_tokens") or 0
            output_tokens = usage.get("output_tokens") or 0
            cache_creation = usage.get("cache_creation_input_tokens") or 0
            cache_read = usage.get("cache_read_input_tokens") or 0

            if input_tokens:
                metrics[INPUT_TOKENS_METRIC_KEY] = input_tokens + cache_creation + cache_read
            if output_tokens:
                metrics[OUTPUT_TOKENS_METRIC_KEY] = output_tokens
            if input_tokens and output_tokens:
                metrics[TOTAL_TOKENS_METRIC_KEY] = metrics[INPUT_TOKENS_METRIC_KEY] + metrics[OUTPUT_TOKENS_METRIC_KEY]
            if cache_creation:
                metrics[CACHE_WRITE_INPUT_TOKENS_METRIC_KEY] = cache_creation
                # The TTL split lets 1h cache writes be priced at their own rate instead of the 5m rate.
                cache_creation_1h, cache_creation_5m = anthropic_cache_write_split(usage, cache_creation)
                metrics[CACHE_WRITE_1H_INPUT_TOKENS_METRIC_KEY] = cache_creation_1h
                metrics[CACHE_WRITE_5M_INPUT_TOKENS_METRIC_KEY] = cache_creation_5m
            if cache_read:
                metrics[CACHE_READ_INPUT_TOKENS_METRIC_KEY] = cache_read
            output_tokens_details = usage.get("output_tokens_details") or {}
            thinking_tokens = (
                output_tokens_details.get("thinking_tokens") if isinstance(output_tokens_details, dict) else None
            )
            if thinking_tokens:
                metrics[REASONING_OUTPUT_TOKENS_METRIC_KEY] = thinking_tokens
        return metrics

    def _extract_metadata(self, kwargs: dict[str, Any], context_window: Optional[int] = None) -> dict[str, Any]:
        metadata = {}
        options = kwargs.get("options")
        for key in CLAUDE_OPTIONS_KEYS:
            if hasattr(options, key) and getattr(options, key):
                metadata[key] = getattr(options, key)
        self._format_context(metadata, kwargs, context_window)
        return metadata

    def _extract_model_context_window(self, response: Any, model: str) -> Optional[int]:
        """Return the context window the SDK reports for the agent's model in ResultMessage.model_usage.

        This is the model's window, used only when the /context output has no window size.

        model_usage is keyed by model and can list other models the CLI used (for example a subagent's),
        so the agent's own model is preferred and an ambiguous report yields None.
        """
        if not response or not isinstance(response, list):
            return None
        for msg in reversed(response):
            if type(msg).__name__ != "ResultMessage":
                continue
            model_usage = _get_attr(msg, "model_usage", None)
            if not model_usage or not isinstance(model_usage, dict):
                return None
            entry = model_usage.get(model) if model else None
            if entry is None and len(model_usage) == 1:
                entry = next(iter(model_usage.values()))
            context_window = entry.get("contextWindow") if isinstance(entry, dict) else None
            return context_window if isinstance(context_window, int) and context_window > 0 else None
        return None

    def _format_context(
        self, metadata: dict[str, Any], kwargs: dict[str, Any], context_window: Optional[int] = None
    ) -> None:
        after_context = kwargs.get("_dd_context")
        before_context = kwargs.get("_dd_before_context")

        context_delta = self._parse_context_delta(before_context, after_context, context_window)
        if context_delta is not None:
            metadata.setdefault("_dd", {})["context_delta"] = context_delta

    def _parse_context_delta(
        self,
        before_context: Optional[list[Any]],
        after_context: Optional[list[Any]],
        context_window: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Parse before/after /context message lists into a context_delta dict.

        The window size comes from the /context headline, because the CLI measures the used tokens, free space and
        autocompact buffer in its table against that size. context_window, the model's window from the SDK's
        model_usage, is a fallback for when neither snapshot has a headline; it can be larger than the window the
        CLI runs with. Returns None if no token data could be extracted from either snapshot.
        """
        before = self._parse_snapshot(before_context)
        after = self._parse_snapshot(after_context)

        first_tokens = before.get("used_tokens")
        last_tokens = after.get("used_tokens")
        if first_tokens is None and last_tokens is None:
            return None

        first_tokens = first_tokens or 0
        last_tokens = last_tokens or 0
        context_window = after.get("total_tokens") or before.get("total_tokens") or context_window or 0
        first_pct = round(first_tokens / context_window * 100, 1) if context_window > 0 else 0.0
        last_pct = round(last_tokens / context_window * 100, 1) if context_window > 0 else 0.0

        delta: dict[str, Any] = {
            "first_input_tokens": first_tokens,
            "last_input_tokens": last_tokens,
            "delta_tokens": last_tokens - first_tokens,
            "context_window_size": context_window,
            "first_usage_pct": first_pct,
            "last_usage_pct": last_pct,
        }
        if before["sections"]:
            delta["first_sections"] = before["sections"]
        if after["sections"]:
            delta["last_sections"] = after["sections"]
        return delta

    def _parse_snapshot(self, messages: Any) -> dict[str, Any]:
        """Parse a list of /context messages into a snapshot dict with sections and token counts."""
        snapshot: dict[str, Any] = {"sections": [], "used_tokens": None, "total_tokens": None}
        if not messages or not isinstance(messages, list):
            return snapshot
        try:
            content = self._extract_context_text(messages)
            if not content:
                return snapshot
            snapshot["total_tokens"] = self._parse_context_window_size(content)
            snapshot["sections"] = self._parse_context_sections(content)
            snapshot["used_tokens"] = sum(s["tokens"] for s in snapshot["sections"]) or None
            # pct is stored as % of used tokens
            for s in snapshot["sections"]:
                s["pct"] = round(s["tokens"] / snapshot["used_tokens"] * 100, 1) if snapshot["used_tokens"] else 0.0
        except Exception:
            log.warning("Error parsing context snapshot", exc_info=True)
        return snapshot

    def _extract_context_text(self, messages: list[Any]) -> Optional[str]:
        """Return the text content of the /context response, or None.

        Handles two SDK formats:
        - New (>= 0.1.x): AssistantMessage with list[TextBlock] content
        - Old (0.0.x):    UserMessage with str content
        """
        for msg in messages:
            msg_type = type(msg).__name__
            if msg_type == "AssistantMessage":
                blocks = _get_attr(msg, "content", []) or []
                content = "\n".join(_get_attr(b, "text", "") for b in blocks if type(b).__name__ == "TextBlock")
                if content:
                    return content
            elif msg_type == "UserMessage":
                content = _get_attr(msg, "content", "")
                if content and isinstance(content, str):
                    return content
        return None

    def _parse_context_window_size(self, content: str) -> Optional[int]:
        """Parse the context window size from the **Tokens:** X / Y (Z%) headline."""
        for line in content.split("\n"):
            if "**Tokens:**" not in line:
                continue
            try:
                tokens_part = line.split("**Tokens:**")[1].split("(")[0].strip()
                if "/" in tokens_part:
                    _, total_str = [t.strip() for t in tokens_part.split("/")]
                    return self._parse_tok(total_str)
            except (IndexError, ValueError, TypeError):
                pass
        return None

    def _parse_context_sections(self, content: str) -> list[dict[str, Any]]:
        """Parse the ### Estimated usage by category table into a list of {name, tokens} dicts.

        Excludes overhead rows (Free space, Autocompact buffer) and deferred sections.
        """
        sections = []
        in_table = False
        for line in content.split("\n"):
            if "### Estimated usage by category" in line:
                in_table = True
                continue
            if in_table and line.startswith("###"):
                break
            if not in_table or "|" not in line:
                continue
            if not line.strip().replace("|", "").replace("-", "").strip():
                continue  # separator row
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 4 or not parts[1] or not parts[3]:
                continue
            name, token_str, pct_str = parts[1], parts[2], parts[3]
            if name == "Category" or pct_str == "Percentage":
                continue  # header row
            if name in _CONTEXT_EXCLUDED_SECTIONS or "(deferred)" in name:
                continue
            try:
                tokens = self._parse_tok(token_str)
            except (ValueError, TypeError):
                tokens = 0
            sections.append({"name": name, "tokens": tokens})
        return sections

    def _parse_tok(self, s: str) -> int:
        """Parse a token count string with optional k/m suffix (e.g. '14.8k', '1.0M', '200000')."""
        s = s.strip()
        if s.lower().endswith("k"):
            return round(float(s[:-1]) * 1_000)
        if s.lower().endswith("m"):
            return round(float(s[:-1]) * 1_000_000)
        return int(float(s))
