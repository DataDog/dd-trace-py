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
from ddtrace.llmobs._constants import REASONING_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._integrations.utils import anthropic_cache_write_split
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import add_span_link
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import ToolCall
from ddtrace.llmobs.types import ToolResult


log = get_logger(__name__)

CLAUDE_OPTIONS_KEYS = ("max_turns", "max_thinking_tokens", "max_budget_usd")
_CONTEXT_EXCLUDED_SECTIONS = {"Free space", "Autocompact buffer"}


def _system_message_subtype(msg: Any, data: dict[str, Any]) -> str:
    """Return a SystemMessage's subtype. Old SDK versions only carry it inside data."""
    return _get_attr(msg, "subtype", None) or data.get("subtype") or ""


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
            metrics=metrics or None,
        )

    def _llmobs_set_tool_tags(self, span: _LLMObsSpan, kwargs: dict[str, Any]) -> None:
        tool_input = kwargs.get("tool_input", {})
        tool_output = kwargs.get("tool_output", "")
        tool_id = kwargs.get("tool_id", "")

        _annotate_llmobs_span_data(
            span, kind="tool", input_value=tool_input, output_value=tool_output, metadata={"tool_id": tool_id}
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
            error_type, error_message = assistant_error
            if error_type:
                span.error = 1
                span.set_tag(ERROR_TYPE, error_type)
                span.set_tag(ERROR_MSG, error_message)

        agent_manifest = self._build_agent_manifest(model, metadata, init_system_message)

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
        self, model: str, metadata: dict[str, Any], init_system_message: dict[str, Any]
    ) -> dict[str, Any]:
        manifest: dict[str, Any] = {}
        manifest["framework"] = "Claude Agent SDK"
        if model:
            manifest["model"] = model
        if init_system_message:
            tools = init_system_message.get("tools", []) or []
            manifest["tools"] = [{"name": tool} for tool in tools]
        if init_system_message:
            mcp_servers = init_system_message.get("mcp_servers", []) or []
            manifest["dependencies"] = {"mcp_servers": mcp_servers}
        if "max_turns" in metadata:
            manifest["max_iterations"] = metadata["max_turns"]
        return manifest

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
