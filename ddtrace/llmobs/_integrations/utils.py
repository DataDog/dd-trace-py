import base64
from collections.abc import Iterable
from dataclasses import dataclass
import inspect
import json
import re
from typing import Any
from typing import Optional
from typing import Union

from ddtrace import config
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.internal.utils.formats import safe_load_json
from ddtrace.internal.utils.http import url_origin
from ddtrace.llmobs._constants import AUDIO_FALLBACK_MARKER
from ddtrace.llmobs._constants import DISPATCH_ON_LLM_TOOL_CHOICE
from ddtrace.llmobs._constants import DISPATCH_ON_TOOL_CALL_OUTPUT_USED
from ddtrace.llmobs._constants import FILE_FALLBACK_MARKER
from ddtrace.llmobs._constants import IMAGE_DETECTED_MARKER
from ddtrace.llmobs._constants import IMAGE_FALLBACK_MARKER
from ddtrace.llmobs._constants import IMAGE_TOO_LARGE_MARKER
from ddtrace.llmobs._constants import INPUT_COST_METRIC_KEY
from ddtrace.llmobs._constants import INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import INPUT_TYPE_FILE
from ddtrace.llmobs._constants import INPUT_TYPE_IMAGE
from ddtrace.llmobs._constants import INPUT_TYPE_TEXT
from ddtrace.llmobs._constants import INSTRUMENTATION_METHOD_AUTO
from ddtrace.llmobs._constants import OAI_HANDOFF_TOOL_ARG
from ddtrace.llmobs._constants import OUTPUT_COST_METRIC_KEY
from ddtrace.llmobs._constants import OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import PROMPT_MULTIMODAL
from ddtrace.llmobs._constants import PROMPT_TRACKING_INSTRUMENTATION_METHOD
from ddtrace.llmobs._constants import STORAGE_SEARCH_COUNT_METRIC_KEY
from ddtrace.llmobs._constants import TOTAL_COST_METRIC_KEY
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import WEB_SEARCH_COUNT_METRIC_KEY

# Audio helpers were moved to audio_utils.py to keep this module manageable; the noqa'd names below
# are re-exported so existing ``from ...utils import <helper>`` imports keep working.
from ddtrace.llmobs._integrations.audio_utils import G711_SAMPLE_RATE  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import LLMOBS_AUDIO_INLINE_MAX_BYTES  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import _base64_encoded_len
from ddtrace.llmobs._integrations.audio_utils import audio_mime_type_from_format  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import concat_base64_audio  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import format_audio_part  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import format_audio_part_with_guard  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import g711_to_pcm16  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import g711_variant  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import is_pcm16_audio_mime  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import is_renderable_audio_mime  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import pcm16_to_wav  # noqa: F401
from ddtrace.llmobs._integrations.audio_utils import realtime_audio_format_to_mime as realtime_audio_format_to_mime
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _validate_prompt
from ddtrace.llmobs._utils import get_tool_version_from_llm_span
from ddtrace.llmobs._utils import load_data_value
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs.types import AudioPart
from ddtrace.llmobs.types import ImagePart
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import ToolCall
from ddtrace.llmobs.types import ToolDefinition
from ddtrace.llmobs.types import ToolResult


logger = get_logger(__name__)

# The openai SDK uses `Omit`/`NotGiven` sentinels as defaults for unset request parameters.
# Callers (e.g. PydanticAI) may forward these sentinels explicitly, so filter them out of span
# metadata rather than serializing them to noisy repr strings. Identify them by class name instead
# of importing openai: this shared utils module is provider-agnostic, so it must not depend on a
# specific vendor SDK (which also avoids a circular import while ddtrace is patching openai).
_OPENAI_SENTINEL_TYPE_NAMES = ("Omit", "NotGiven")


def _is_openai_sentinel(value: Any) -> bool:
    return type(value).__name__ in _OPENAI_SENTINEL_TYPE_NAMES


COMMON_METADATA_KEYS = (
    "stream",
    "temperature",
    "top_p",
    "user",
)
OPENAI_METADATA_RESPONSE_KEYS = (
    "background",
    "include",
    "max_output_tokens",
    "max_tool_calls",
    "parallel_tool_calls",
    "previous_response_id",
    "prompt",
    "reasoning",
    "service_tier",
    "store",
    "text",
    "tool_choice",
    "top_logprobs",
    "truncation",
)
OPENAI_METADATA_CHAT_KEYS = (
    "audio",
    "frequency_penalty",
    "function_call",
    "logit_bias",
    "logprobs",
    "max_completion_tokens",
    "max_tokens",
    "modalities",
    "n",
    "parallel_tool_calls",
    "prediction",
    "presence_penalty",
    "reasoning_effort",
    "response_format",
    "seed",
    "service_tier",
    "stop",
    "store",
    "stream_options",
    "tool_choice",
    "top_logprobs",
    "web_search_options",
)
OPENAI_METADATA_COMPLETION_KEYS = (
    "best_of",
    "echo",
    "frequency_penalty",
    "logit_bias",
    "logprobs",
    "max_tokens",
    "n",
    "presence_penalty",
    "seed",
    "stop",
    "stream_options",
    "suffix",
)

LITELLM_METADATA_CHAT_KEYS = (
    "timeout",
    "n",
    "stream_options",
    "stop",
    "max_completion_tokens",
    "max_tokens",
    "modalities",
    "prediction",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "response_format",
    "seed",
    "tool_choice",
    "parallel_tool_calls",
    "logprobs",
    "top_logprobs",
    "deployment_id",
    "reasoning_effort",
    "base_url",
    "api_base",
    "api_version",
    "model_list",
)
LITELLM_METADATA_COMPLETION_KEYS = (
    "best_of",
    "echo",
    "frequency_penalty",
    "logit_bias",
    "logprobs",
    "max_tokens",
    "n",
    "presence_penalty",
    "stop",
    "stream_options",
    "suffix",
    "api_base",
    "api_version",
    "model_list",
    "custom_llm_provider",
)

# ReAct "Action: <tool>" and "Action Input: <input>" markers.
REACT_ACTION_REGEX = re.compile(r"Action\s*(?:\d+\s*)?:")
REACT_ACTION_INPUT_REGEX = re.compile(r"Action\s*(?:\d+\s*)?Input\s*(?:\d+\s*)?:")


def get_llmobs_metrics_tags(integration_name: str, span: Any) -> dict[str, Any]:
    usage: dict[str, Any] = {}

    # check for both prompt / completion or input / output tokens
    input_tokens = span.get_metric("%s.response.usage.prompt_tokens" % integration_name) or span.get_metric(
        "%s.response.usage.input_tokens" % integration_name
    )
    output_tokens = span.get_metric("%s.response.usage.completion_tokens" % integration_name) or span.get_metric(
        "%s.response.usage.output_tokens" % integration_name
    )
    total_tokens = None
    if input_tokens and output_tokens:
        total_tokens = input_tokens + output_tokens
    total_tokens = span.get_metric("%s.response.usage.total_tokens" % integration_name) or total_tokens

    if input_tokens is not None:
        usage[INPUT_TOKENS_METRIC_KEY] = input_tokens
    if output_tokens is not None:
        usage[OUTPUT_TOKENS_METRIC_KEY] = output_tokens
    if total_tokens is not None:
        usage[TOTAL_TOKENS_METRIC_KEY] = total_tokens
    return usage


def parse_llmobs_metric_args(metrics: Any) -> dict[str, Any]:
    usage: dict[str, Any] = {}
    input_tokens = _get_attr(metrics, "prompt_tokens", None)
    output_tokens = _get_attr(metrics, "completion_tokens", None)
    total_tokens = _get_attr(metrics, "total_tokens", None)
    if input_tokens is not None:
        usage[INPUT_TOKENS_METRIC_KEY] = input_tokens
    if output_tokens is not None:
        usage[OUTPUT_TOKENS_METRIC_KEY] = output_tokens
    if total_tokens is not None:
        usage[TOTAL_TOKENS_METRIC_KEY] = total_tokens
    return usage


def get_openrouter_cost_metrics(token_usage: Any) -> dict[str, float]:
    """Extract OpenRouter's returned cost (USD) from an OpenAI-compatible ``usage`` object.

    OpenRouter returns billed cost on ``usage.cost`` (with a ``usage.cost_details`` breakdown) in
    every response. Returns an empty dict for responses without a cost (e.g. other providers).

    BYOK (bring-your-own-key): when the customer calls the provider with their own credentials,
    OpenRouter's billed ``cost`` covers only its own fee (often 0) while the provider inference
    cost is incurred upstream and reported under ``cost_details.upstream_inference_cost``. In that
    case (flagged by ``usage.is_byok``) add the upstream cost so the span reflects the cost the
    customer actually incurred. For non-BYOK responses ``cost`` already includes the provider cost,
    so the upstream figure is not added.
    """
    cost = _get_attr(token_usage, "cost", None)
    if not isinstance(cost, (int, float)):
        return {}
    total_cost = float(cost)
    cost_details = _get_attr(token_usage, "cost_details", {}) or {}
    if _get_attr(token_usage, "is_byok", False):
        upstream_cost = _get_attr(cost_details, "upstream_inference_cost", None)
        if isinstance(upstream_cost, (int, float)):
            total_cost += upstream_cost
    metrics: dict[str, float] = {TOTAL_COST_METRIC_KEY: total_cost}
    input_cost = _get_attr(cost_details, "upstream_inference_prompt_cost", None)
    output_cost = _get_attr(cost_details, "upstream_inference_completions_cost", None)
    if (
        isinstance(input_cost, (int, float))
        and isinstance(output_cost, (int, float))
        and round((input_cost + output_cost) * 1e9) == round(total_cost * 1e9)
    ):
        metrics[INPUT_COST_METRIC_KEY] = float(input_cost)
        metrics[OUTPUT_COST_METRIC_KEY] = float(output_cost)
    return metrics


_OPENAI_SERVER_TOOL_CALL_METRIC_KEYS = {
    "web_search_call": WEB_SEARCH_COUNT_METRIC_KEY,
    "file_search_call": STORAGE_SEARCH_COUNT_METRIC_KEY,
}


def get_openai_server_tool_usage_metrics(resp: Any) -> dict[str, int]:
    """Count the billable server-side tool calls in an OpenAI Responses response.

    Web searches are read from the untyped tool_usage.web_search.num_requests when present, otherwise
    counted from completed search actions (open_page / find_in_page steps are not billed). File searches
    have no usage counter, so each completed file_search_call item counts once. Zero counts are omitted.
    """
    reported_web_searches = _get_attr(
        _get_attr(_get_attr(resp, "tool_usage", None), "web_search", None), "num_requests", None
    )
    if not isinstance(reported_web_searches, int):
        reported_web_searches = None
    output = _get_attr(resp, "output", None)
    if not isinstance(output, list):
        output = []
    metrics: dict[str, int] = {}
    for item in output:
        item_type = _get_attr(item, "type", None)
        metric_key = _OPENAI_SERVER_TOOL_CALL_METRIC_KEYS.get(item_type)
        if metric_key is None or _get_attr(item, "status", None) != "completed":
            continue
        if item_type == "web_search_call":
            if reported_web_searches is not None:
                continue
            # Items without an action (older payloads) are assumed to be searches.
            action_type = _get_attr(_get_attr(item, "action", None), "type", None)
            if action_type is not None and action_type != "search":
                continue
        metrics[metric_key] = metrics.get(metric_key, 0) + 1
    if reported_web_searches:
        metrics[WEB_SEARCH_COUNT_METRIC_KEY] = reported_web_searches
    return metrics


LANGCHAIN_ROLE_MAPPING = {
    "human": "user",
    "ai": "assistant",
    "system": "system",
}


def format_langchain_io(
    messages: Any,
) -> Any:
    """
    Formats input and output messages for serialization to JSON.
    Specifically, makes sure that any schema messages are converted to strings appropriately.
    """
    if isinstance(messages, dict):
        formatted: dict[Any, Any] = {}
        for key, value in messages.items():
            formatted[key] = format_langchain_io(value)
        return formatted
    if isinstance(messages, list):
        return [format_langchain_io(message) for message in messages]
    return get_content_from_langchain_message(messages)


def get_content_from_langchain_message(message: Any) -> Union[str, tuple[str, str]]:
    """
    Attempts to extract the content and role from a message (AIMessage, HumanMessage, SystemMessage) object.
    """
    if isinstance(message, str):
        return message
    try:
        content = getattr(message, "__dict__", {}).get("content", str(message))
        role = getattr(message, "role", LANGCHAIN_ROLE_MAPPING.get(getattr(message, "type"), ""))
        return (role, content) if role else content
    except AttributeError:
        return str(message)


# Fetched page text is replayed on every later turn; an oversized span event drops all input and output.
_ANTHROPIC_WEB_FETCH_TEXT_MAX_CHARS = 4096
# Captures the scheme and host of a URL, without the userinfo between them.
_URL_SCHEME_AND_HOST = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)(?:[^/?#]*@)?([^/?#]*)")


def format_anthropic_document_block(block: Any) -> str:
    """Keep document metadata and text within one limit, without recording binary data."""
    limit = _ANTHROPIC_WEB_FETCH_TEXT_MAX_CHARS
    fields = []
    for key in ("title", "context"):
        value = _get_attr(block, key, None)
        if isinstance(value, str) and value:
            fields.append(f"{key.title()}: {value[:limit]}")
    header = "\n".join(fields)[:limit]

    source = _get_attr(block, "source", {})
    remaining = max(0, limit - len(header) - 1) if header else limit
    text = _anthropic_document_text(source, remaining)
    if text is None:
        label = _anthropic_document_label(source)
        if not label or len(label) > limit - len("[document omitted: ]"):
            label = "unknown"
        text = f"[document omitted: {label}]"
        header = header[: max(0, limit - len(text) - 1)]
    return "\n".join(part for part in (header, text) if part)


def _anthropic_document_label(source: Any) -> Optional[str]:
    """Identify a document whose contents are not recorded: its URL origin, file ID or media type."""
    source_type = _get_attr(source, "type", "")
    if source_type == "url":
        url = _get_attr(source, "url", None)
        if not isinstance(url, str) or len(url) > _ANTHROPIC_WEB_FETCH_TEXT_MAX_CHARS:
            return None
        # The URL parser caches its input process-wide, so never pass it the parts that can hold credentials.
        match = _URL_SCHEME_AND_HOST.match(url)
        return url_origin("".join(match.groups())) if match else None
    label = _get_attr(source, "file_id" if source_type == "file" else "media_type", None)
    return label if isinstance(label, str) else None


def _anthropic_document_text(source: Any, remaining: int) -> Optional[str]:
    source_type = _get_attr(source, "type", "")
    if source_type == "text":
        data = _get_attr(source, "data", "")
        if isinstance(data, str):
            return data[:remaining]
    elif source_type == "content":
        content = _get_attr(source, "content", [])
        if isinstance(content, str):
            return content[:remaining]
        # Do not read one-shot iterables: they belong to the application, which may still need their items.
        if isinstance(content, (list, tuple)):
            parts = []
            for item in content:
                if _get_attr(item, "type", "") != "text":
                    continue
                text = _get_attr(item, "text", "")
                if not isinstance(text, str) or not text:
                    continue
                parts.append(text[:remaining])
                remaining -= len(parts[-1])
                if not remaining:
                    break
            if parts:
                return "".join(parts)

    return None


def _summarize_web_fetch(content: dict[str, Any]) -> dict[str, Any]:
    """Keep what identifies a fetched page; a PDF or other binary source is replaced by a marker."""
    summary = {k: content[k] for k in ("url", "retrieved_at") if content.get(k)}
    document = content.get("content")
    document = document if isinstance(document, dict) else {}
    if document.get("title"):
        summary["title"] = document["title"]
    source = document.get("source")
    if isinstance(source, dict):
        if source.get("type") == "text":
            summary["text"] = str(source.get("data", ""))[:_ANTHROPIC_WEB_FETCH_TEXT_MAX_CHARS]
        else:
            summary["document"] = "[document omitted: {}]".format(source.get("media_type", "unknown"))
    return summary


def format_anthropic_tool_result_content(content: Any) -> str:
    """Flatten the `content` field of an Anthropic `tool_result` block into a string."""
    if isinstance(content, str):
        return content
    elif isinstance(content, dict):
        if content.get("type") == "web_fetch_result":
            return safe_json(_summarize_web_fetch(content)) or ""
        # safe_json returns None on serialization failure; preserve that.
        serialized: str = safe_json(content)
        return serialized
    elif isinstance(content, Iterable):
        formatted_content = []
        sources = []
        for tool_result_block in content:
            if _get_attr(tool_result_block, "type", None) == "web_search_result":
                # Keep only url and title: encrypted_content is a large opaque blob.
                source = {"url": _get_attr(tool_result_block, "url", "")}
                title = _get_attr(tool_result_block, "title", None)
                if title:
                    source["title"] = title
                sources.append(source)
            elif _get_attr(tool_result_block, "text", "") != "":
                formatted_content.append(_get_attr(tool_result_block, "text", ""))
            elif _get_attr(tool_result_block, "type", None) == "image":
                # Store a placeholder for potentially enormous binary image data.
                formatted_content.append(IMAGE_DETECTED_MARKER)
        if sources:
            return safe_json({"sources": sources}) or ""
        return ",".join(formatted_content)
    return str(content)


def get_tool_definitions_from_anthropic_tools(tools: Optional[Any]) -> list[ToolDefinition]:
    """Build tool definitions from an Anthropic `tools` request field.

    Used by the Anthropic SDK integration and by Bedrock `InvokeModel`, which sends
    Anthropic-formatted tool definitions rather than the Converse `toolConfig` shape.
    """
    if not tools:
        return []

    tool_definitions = []
    for tool in tools:
        is_deferred = bool(_get_attr(tool, "defer_loading", False))
        tool_definitions.append(
            ToolDefinition(
                name=tool.get("name", ""),
                description="" if is_deferred else tool.get("description", ""),
                schema={} if is_deferred else tool.get("input_schema", {}),
            )
        )
    return tool_definitions


def anthropic_cache_write_split(usage: Any, cache_write_tokens: int) -> tuple[int, int]:
    """Split an Anthropic usage block's cache write tokens into (1h TTL, 5m TTL) counts.

    The breakdown comes from usage.cache_creation. Cache writes not covered by the breakdown count as 5m TTL
    writes. This covers legacy responses without a breakdown, and streamed responses, where the breakdown comes
    from message_start but the total comes from message_delta and also counts server tool (e.g. web search)
    result writes made later in the agentic loop. The API always writes those with the 5m TTL.
    """
    cache_creation_breakdown = _get_attr(usage, "cache_creation", {}) or {}
    cache_creation_1h_tokens = _get_attr(cache_creation_breakdown, "ephemeral_1h_input_tokens", None) or 0
    cache_creation_5m_tokens = _get_attr(cache_creation_breakdown, "ephemeral_5m_input_tokens", None) or 0
    uncovered_cache_write_tokens = cache_write_tokens - cache_creation_1h_tokens - cache_creation_5m_tokens
    if uncovered_cache_write_tokens > 0:
        cache_creation_5m_tokens += uncovered_cache_write_tokens
    return cache_creation_1h_tokens, cache_creation_5m_tokens


def anthropic_tool_call_from_block(block: Any) -> ToolCall:
    """Build a ToolCall from an Anthropic `tool_use` content block.

    `input` arrives as a dict on complete responses and as an accumulated JSON string
    when reassembled from streaming deltas, so it is normalized to a dict here.
    """
    input_data = _get_attr(block, "input", {})
    if isinstance(input_data, str):
        input_data = safe_load_json(input_data)
    return ToolCall(
        name=str(_get_attr(block, "name", "")),
        arguments=input_data,
        tool_id=str(_get_attr(block, "id", "")),
        type=str(_get_attr(block, "type", "")),
    )


def anthropic_tool_result_from_block(block: Any) -> ToolResult:
    """Build a ToolResult from an Anthropic `tool_result` content block."""
    result = _get_attr(block, "content", {})
    if hasattr(result, "model_dump") and callable(result.model_dump):
        result = result.model_dump()
    return ToolResult(
        result=format_anthropic_tool_result_content(result),
        tool_id=str(_get_attr(block, "tool_use_id", "")),
        type="tool_result",
    )


def get_messages_from_anthropic_content(role: str, content: Any) -> list[Message]:
    """
    Extracts out a list of messages from an Anthropic Messages API `content` field.

    `content` is either a string or a list of content blocks. Each block is a tagged union
    discriminated by `type`, and the payload lives under a different key per type
    (`text`, `thinking`, `input`/`name` for `tool_use`, `content` for `tool_result`).

    Used by both the Anthropic SDK integration and the Bedrock `InvokeModel` integration,
    since Bedrock passes Anthropic-formatted request and response bodies through unchanged.

    For more info, see the Anthropic Messages API spec:
    https://docs.anthropic.com/en/api/messages
    """
    if isinstance(content, str):
        return [Message(content=content, role=str(role))]
    if not isinstance(content, list):
        return []

    output_messages: list[Message] = []
    for block in content:
        block_type = _get_attr(block, "type", "") or ""
        if block_type == "thinking":
            thinking_text = _get_attr(block, "thinking", "")
            output_messages.append(Message(content=str(thinking_text), role="reasoning"))
            continue
        text = _get_attr(block, "text", None)
        message = Message(content=str(text) if text else "", role=str(role))
        # Substring match: Anthropic also emits `server_tool_use`, `mcp_tool_use`,
        # and `web_search_tool_result`, which carry the same payload shape.
        if "tool_use" in block_type:
            message["tool_calls"] = [anthropic_tool_call_from_block(block)]
        if "tool_result" in block_type:
            message["tool_results"] = [anthropic_tool_result_from_block(block)]
        output_messages.append(message)
    return output_messages


def get_messages_from_converse_content(role: str, content: list[dict[str, Any]]) -> list[Message]:
    """
    Extracts out a list of messages from a converse `content` field.

    `content` is a list of `ContentBlock` objects. Each `ContentBlock` object is a union type
    of `text`, `toolUse`, and more content types. We only support extracting out `text`,`toolUse`, and `toolResult`.

    For more info, see `ContentBlock` spec
    https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ContentBlock.html
    """
    if not content or not isinstance(content, list) or not isinstance(content[0], dict):
        return []
    messages: list[Message] = []
    content_blocks = []
    tool_calls_info = []
    tool_messages: list[Message] = []
    unsupported_content_messages: list[Message] = []
    for content_block in content:
        if content_block.get("text") and isinstance(content_block.get("text"), str):
            content_blocks.append(content_block.get("text", ""))
        elif content_block.get("toolUse") and isinstance(content_block.get("toolUse"), dict):
            toolUse = content_block.get("toolUse", {})
            tool_call_info = ToolCall(
                name=str(toolUse.get("name", "")),
                arguments=toolUse.get("input", {}),
                tool_id=str(toolUse.get("toolUseId", "")),
                type="toolUse",
            )
            tool_calls_info.append(tool_call_info)
        elif content_block.get("toolResult") and isinstance(content_block.get("toolResult"), dict):
            tool_message: dict[str, Any] = content_block.get("toolResult", {})
            tool_message_contents: list[dict[str, Any]] = tool_message.get("content", [])
            tool_message_id: str = tool_message.get("toolUseId", "")

            for tool_message_content in tool_message_contents:
                tool_message_content_text: Optional[str] = tool_message_content.get("text")
                tool_message_content_json: Optional[dict[str, Any]] = tool_message_content.get("json")

                tool_result_info = ToolResult(
                    result=tool_message_content_text
                    or (tool_message_content_json and safe_json(tool_message_content_json))
                    or f"[Unsupported content type(s): {','.join(tool_message_content.keys())}]",
                    tool_id=tool_message_id,
                    type="toolResult",
                )
                tool_messages.append(
                    Message(
                        tool_results=[tool_result_info],
                        role="user",
                    )
                )
        elif (
            content_block.get("guardContent")
            and isinstance(content_block["guardContent"], dict)
            and isinstance(content_block["guardContent"].get("text"), dict)
            and isinstance(content_block["guardContent"]["text"].get("text"), str)
        ):
            content_blocks.append(content_block["guardContent"]["text"]["text"])
        else:
            content_type = ",".join(content_block.keys())
            unsupported_content_messages.append(
                Message(content=f"[Unsupported content type: {content_type}]", role=role)
            )
    message: Message = Message()
    if tool_calls_info:
        message["tool_calls"] = tool_calls_info
    if content_blocks:
        message["content"] = " ".join(content_blocks)
        message["role"] = role
    if message:
        messages.append(message)
    if unsupported_content_messages:
        messages.extend(unsupported_content_messages)
    if tool_messages:
        messages.extend(tool_messages)
    return messages


def _openai_finish_reason_metadata(finish_reasons: list[Any]) -> dict[str, Any]:
    """Build metadata for the response-side finish reasons (e.g. "stop", "length", "content_filter").

    Always a single finish_reason string so the key keeps one type and stays a clean facet. A
    request asking for multiple choices comma-joins its reasons in choice order, so an n=2
    request that hit the token limit on its second choice reads as "stop,length".
    """
    reasons = [str(reason) for reason in finish_reasons if reason]
    if not reasons:
        return {}
    return {"finish_reason": ",".join(reasons)}


def openai_set_meta_tags_from_completion(
    span: _LLMObsSpan, kwargs: dict[str, Any], completions: Any, integration_name: str = "openai"
) -> None:
    """Extract prompt/response tags from a completion and set them as temporary "_ml_obs.meta.*" tags."""
    prompt = kwargs.get("prompt", "")
    if isinstance(prompt, str):
        prompt = [prompt]
    parameters = get_metadata_from_kwargs(kwargs, integration_name, "completion")
    output_messages = [Message(content="")]
    if not span.error and completions:
        choices = getattr(completions, "choices", completions)
        output_messages = [Message(content=str(_get_attr(choice, "text", ""))) for choice in choices]
        parameters.update(
            _openai_finish_reason_metadata([_get_attr(choice, "finish_reason", None) for choice in choices])
        )
    _annotate_llmobs_span_data(
        span,
        input_messages=[Message(content=p) for p in prompt],
        metadata=parameters,
        output_messages=output_messages,
    )


def format_image_part(data: Union[bytes, str], mime_type: str) -> ImagePart:
    """Build an ``ImagePart`` from raw image bytes (base64-encoded) or an existing base64 string."""
    content = base64.b64encode(data).decode("utf-8") if isinstance(data, bytes) else data
    return ImagePart(mime_type=mime_type, content=content)


# Measured on the base64 that rides the event. Sized against the DEFAULT 5 MB limit; over
# it, _truncate_span_event blanks the span's whole input AND output. Two gaps shared with the audio
# guard, for the writer-side fix (MLOB-6408): bounds one image not their sum, and ignores
# DD_LLMOBS_EVENT_SIZE_BYTES.
LLMOBS_IMAGE_INLINE_MAX_BYTES = 4 * 1024 * 1024

# Exactly Anthropic's media_type Literal, and what a browser renders inline. Mirrors the audio gate.
_RENDERABLE_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})


def is_renderable_image_mime(mime_type: str) -> bool:
    """True if an inline image of this MIME type is worth capturing (the UI can render it)."""
    return isinstance(mime_type, str) and mime_type.strip().lower() in _RENDERABLE_IMAGE_MIME_TYPES


def _encoded_image_len(data: Union[bytes, str]) -> int:
    """Serialized byte length of an image payload: base64 text as UTF-8, raw bytes once encoded."""
    if not isinstance(data, str):
        return _base64_encoded_len(len(data))
    # Real base64 is ASCII; non-ASCII text would undercount its UTF-8 wire cost up to 4x.
    return len(data) if data.isascii() else len(data.encode("utf-8"))


def format_image_part_with_guard(
    data: Union[bytes, str], mime_type: str, max_bytes: int = LLMOBS_IMAGE_INLINE_MAX_BYTES
) -> Optional[ImagePart]:
    """Build an ImagePart for a renderable inline image within the size budget, else None.

    The caller keeps a text marker on None. Mirrors format_audio_part_with_guard.
    """
    if not is_renderable_image_mime(mime_type):
        return None
    encoded_len = _encoded_image_len(data)
    if encoded_len > max_bytes:
        logger.debug(
            "Image (%d encoded bytes) exceeds inline budget %d; omitting inline image content",
            encoded_len,
            max_bytes,
        )
        return None
    return format_image_part(data, mime_type)


# per-image, not cumulative. N images that each fit can still bust the event limit
# together; a shared per-request budget is tracked under MLOB-6408.
# Distinct from LLMOBS_IMAGE_INLINE_MAX_BYTES above on purpose: this OpenAI data-URL path tracks the
# configured limit, while the Anthropic guard keeps its fixed default. Unifying them would change
# already-shipped Anthropic behavior, so it stays follow-up work under the same ticket.
_IMAGE_INLINE_BUDGET_FRACTION = 0.8

_UNKNOWN_OUTPUT_ITEM_MAX_CHARS = 4096

# Case-insensitive per the data-URL scheme; tolerates extra media-type params (;charset=utf-8) and
# the whitespace some encoders use to wrap base64. A non-base64 payload must fail here.
_BASE64_IMAGE_DATA_URL = re.compile(r"^data:(image/[-\w.+]+)(?:;[\w.=+-]+)*;base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)


def _inline_image_budget() -> int:
    """Bytes of base64 one image may contribute, leaving room for the rest of the event.

    Tracks the configured limit: admitting an image bigger than the active event allowance costs
    the span its whole input and output (_writer._truncate_span_event).
    """
    return int(config._llmobs_event_size_limit * _IMAGE_INLINE_BUDGET_FRACTION)


def _is_data_url(value: Any) -> bool:
    """Whether value carries its payload inline as a data: URL rather than by reference."""
    if not isinstance(value, str):
        return False
    # Scan past leading whitespace rather than slicing: a fixed prefix can cut into the scheme, and
    # lstrip() on a multi-megabyte URL copies the whole payload.
    i = 0
    while i < len(value) and value[i].isspace():
        i += 1
    return value[i : i + 5].lower() == "data:"


def _capture_inline_image(url: Any) -> tuple[Optional[ImagePart], Optional[str]]:
    """Capture a data:image/...;base64,... URL as an ImagePart.

    (part, None) on capture, (None, marker) when the payload must be dropped, and (None, None)
    when url is not a data URL, leaving the caller's own reference text in place.
    """
    if not _is_data_url(url):
        return None, None
    match = _BASE64_IMAGE_DATA_URL.match(url)
    # An unparsable data URL must not reach the caller's reference text, or the whole payload
    # would land in the message content.
    if not match:
        return None, IMAGE_FALLBACK_MARKER
    budget = _inline_image_budget()
    # Reject absurd inputs on the raw span first so we don't copy megabytes we discard; anything
    # plausible is normalized and measured exactly, so wrapped payloads that do fit are kept.
    if match.end(2) - match.start(2) > 8 * budget:
        return None, IMAGE_TOO_LARGE_MARKER
    payload = "".join(match.group(2).split())
    if not payload:
        return None, IMAGE_FALLBACK_MARKER
    # Size is decided here rather than read off the guard's None: the guard also rejects a bad mime
    # or empty data, and mapping that to "too large" would report a wrong reason. Every non-size
    # rejection happens above, so this marker is always accurate.
    if len(payload) > budget:
        logger.debug("Image (%d base64 bytes) exceeds inline budget %d; omitting inline content", len(payload), budget)
        return None, IMAGE_TOO_LARGE_MARKER
    return format_image_part(payload, match.group(1).lower()), None


def _extract_content_parts(parts: list[Any]) -> tuple[str, list[AudioPart], list[ImagePart]]:
    """Extract readable text, audio and image segments from multimodal content parts."""
    extracted = []
    audio_parts: list[AudioPart] = []
    image_parts: list[ImagePart] = []
    for part in parts:
        part_type = _get_attr(part, "type", "")
        if part_type == "text":
            extracted.append(str(_get_attr(part, "text", "")))
        elif part_type == "image_url":
            # Chat completions nest the URL as image_url.url; some callers pass a bare string.
            image_url = _get_attr(part, "image_url", None)
            image_part, marker = _capture_inline_image(_get_attr(image_url, "url", None) or image_url)
            if image_part:
                # Captured as a structured part (rendered inline), so no text marker is needed.
                image_parts.append(image_part)
            else:
                extracted.append(marker or IMAGE_FALLBACK_MARKER)
        elif part_type == "input_audio":
            input_audio = _get_attr(part, "input_audio", {}) or {}
            data = _get_attr(input_audio, "data", "")
            if data:
                # Audio is captured as a structured audio_part (rendered as a player), so no text
                # marker is needed. Only fall back to "[audio]" when there's no audio to capture.
                audio_parts.append(
                    format_audio_part(data, audio_mime_type_from_format(_get_attr(input_audio, "format", "")))
                )
            else:
                extracted.append(AUDIO_FALLBACK_MARKER)
        else:
            extracted.append(f"[{part_type}]")
    return "\n".join(extracted), audio_parts, image_parts


def openai_set_meta_tags_from_chat(
    span: _LLMObsSpan, kwargs: dict[str, Any], messages: Optional[Any], integration_name: str = "openai"
) -> None:
    """Extract prompt/response tags from a chat completion and set them as temporary "_ml_obs.meta.*" tags."""
    input_messages: list[Message] = []
    for m in kwargs.get("messages", []):
        raw_content = _get_attr(m, "content", "")
        audio_parts: list[AudioPart] = []
        image_parts: list[ImagePart] = []
        if isinstance(raw_content, list):
            content, audio_parts, image_parts = _extract_content_parts(raw_content)
        elif raw_content is None:
            content = ""
        else:
            content = str(raw_content)
        role = str(_get_attr(m, "role", ""))
        processed_message: Message = Message(content=content, role=role)
        if audio_parts:
            processed_message["audio_parts"] = audio_parts
        if image_parts:
            processed_message["image_parts"] = image_parts
        tool_call_id = _get_attr(m, "tool_call_id", None)
        if tool_call_id:
            core.dispatch(DISPATCH_ON_TOOL_CALL_OUTPUT_USED, (tool_call_id, span))

        extracted_tool_calls, extracted_tool_results = _openai_extract_tool_calls_and_results_chat(m)
        pre_react_call_count = len(extracted_tool_calls)
        if role != "system":
            # ignore system messages as we may unintentionally parse instructions as tool calls
            capture_plain_text_tool_usage(extracted_tool_calls, extracted_tool_results, content, span, is_input=True)

        # True if a ReAct-style "Action:" call was parsed out of the content string above
        react_appended = len(extracted_tool_calls) > pre_react_call_count

        if extracted_tool_calls:
            processed_message["tool_calls"] = extracted_tool_calls
            if react_appended:
                processed_message["content"] = ""  # only clear content if react tool calls present
        if extracted_tool_results:
            processed_message["tool_results"] = extracted_tool_results
            processed_message["content"] = ""  # reset content to empty string if tool results present
        input_messages.append(processed_message)
    parameters = get_metadata_from_kwargs(kwargs, integration_name, "chat")
    tool_definitions = None
    if kwargs.get("tools") or kwargs.get("functions"):
        tools = _openai_get_tool_definitions(kwargs.get("tools") or [])
        tools.extend(_openai_get_tool_definitions(kwargs.get("functions") or []))
        if tools:
            tool_definitions = tools
    _annotate_llmobs_span_data(
        span, input_messages=input_messages, metadata=parameters, tool_definitions=tool_definitions
    )

    # Gate on output presence only: a genuine model error leaves no messages,
    # while an AI Guard block after the model call errors the span but keeps a
    # valid response (APPSEC-68147).
    if not messages:
        _annotate_llmobs_span_data(span, output_messages=[Message(content="")])
        return

    output_messages: list[Message] = []
    finish_reasons: list[Any] = []
    if isinstance(messages, list):  # streamed response
        role = ""
        for streamed_message in messages:
            # litellm roles appear only on the first choice, so store it to be used for all choices
            role = streamed_message.get("role", "") or role
            content = streamed_message.get("content", "")
            finish_reasons.append(streamed_message.get("finish_reason", None))

            reasoning_content = streamed_message.get("reasoning_content", None)
            if reasoning_content:
                output_messages.append(Message(content=str(reasoning_content), role="reasoning"))

            message = Message(content=content, role=role)

            extracted_tool_calls, extracted_tool_results = _openai_extract_tool_calls_and_results_chat(
                streamed_message, llm_span=span, dispatch_llm_choice=True
            )
            capture_plain_text_tool_usage(extracted_tool_calls, extracted_tool_results, content, span)

            if extracted_tool_calls:
                message["tool_calls"] = extracted_tool_calls
            output_messages.append(message)
    else:
        output_audio_format = _get_attr(kwargs.get("audio") or {}, "format", "")
        choices = _get_attr(messages, "choices", [])
        for idx, choice in enumerate(choices):
            choice_message = _get_attr(choice, "message", {})
            role = _get_attr(choice_message, "role", "")
            content = _get_attr(choice_message, "content", "") or ""
            finish_reasons.append(_get_attr(choice, "finish_reason", None))

            reasoning_content = _get_attr(choice_message, "reasoning_content", None)
            if reasoning_content:
                output_messages.append(Message(content=str(reasoning_content), role="reasoning"))

            extracted_tool_calls, extracted_tool_results = _openai_extract_tool_calls_and_results_chat(
                choice_message, llm_span=span, dispatch_llm_choice=True
            )
            capture_plain_text_tool_usage(extracted_tool_calls, extracted_tool_results, content, span)

            audio = _get_attr(choice_message, "audio", None)
            output_audio_parts: list[AudioPart] = []
            if audio is not None:
                audio_data = _get_attr(audio, "data", "")
                if audio_data:
                    output_audio_parts.append(
                        format_audio_part(audio_data, audio_mime_type_from_format(output_audio_format))
                    )
                # gpt-4o-audio-preview returns null content; surface the transcript as readable text
                if not content:
                    content = _get_attr(audio, "transcript", "") or ""

            message = Message(content=str(content), role=str(role))
            if output_audio_parts:
                message["audio_parts"] = output_audio_parts
            if extracted_tool_calls:
                message["tool_calls"] = extracted_tool_calls
            if extracted_tool_results:
                message["tool_results"] = extracted_tool_results
                message["content"] = ""  # set content empty to avoid duplication
            output_messages.append(message)
    _annotate_llmobs_span_data(
        span, output_messages=output_messages, metadata=_openai_finish_reason_metadata(finish_reasons)
    )


def _openai_extract_tool_calls_and_results_chat(
    message: dict[str, Any], llm_span: Optional[_LLMObsSpan] = None, dispatch_llm_choice: bool = False
) -> tuple[list[ToolCall], list[ToolResult]]:
    tool_calls = []
    tool_results = []

    # handle tool calls
    for raw in _get_attr(message, "tool_calls", []) or []:
        function = _get_attr(raw, "function", {})
        custom = _get_attr(raw, "custom", {})
        raw_args = _get_attr(function, "arguments", {}) or _get_attr(custom, "input", {}) or {}
        tool_name = _get_attr(function, "name", "") or _get_attr(custom, "name", "") or ""
        tool_id = _get_attr(raw, "id", "")
        tool_type = _get_attr(raw, "type", "function")

        if dispatch_llm_choice and llm_span is not None and tool_id:
            tool_args_str = raw_args if isinstance(raw_args, str) else safe_json(raw_args)
            core.dispatch(
                DISPATCH_ON_LLM_TOOL_CHOICE,
                (
                    tool_id,
                    tool_name,
                    tool_args_str,
                    {
                        "trace_id": format_trace_id(llm_span.trace_id),
                        "span_id": str(llm_span.span_id),
                    },
                    get_tool_version_from_llm_span(llm_span, tool_name),
                ),
            )
        raw_args = safe_load_json(raw_args) if isinstance(raw_args, str) else raw_args

        tool_call_info = ToolCall(
            name=str(tool_name),
            arguments=raw_args,
            tool_id=str(tool_id),
            type=str(tool_type),
        )
        tool_calls.append(tool_call_info)

    # handle tool results
    if _get_attr(message, "role", "") == "tool":
        result = _get_attr(message, "content", "")
        tool_result_info = ToolResult(
            name=str(_get_attr(message, "name", "")),
            result=str(result) if result else "",
            tool_id=str(_get_attr(message, "tool_call_id", "")),
            type=str(_get_attr(message, "type", "tool_result")),
        )
        tool_results.append(tool_result_info)

    # legacy function_call format
    function_call = _get_attr(message, "function_call", {})
    if function_call:
        arguments = _get_attr(function_call, "arguments", {})
        arguments = safe_load_json(arguments)
        tool_call_info = ToolCall(
            name=_get_attr(function_call, "name", ""),
            arguments=arguments,
        )
        tool_calls.append(tool_call_info)

    return tool_calls, tool_results


def capture_plain_text_tool_usage(
    tool_calls_info: Any, tool_results_info: Any, content: str, span: _LLMObsSpan, is_input: bool = False
) -> None:
    """
    Captures plain text tool calls and tool results from a content string.

    This is useful for extracting tool usage from ReAct agents which format tool usage as plain text.
    In this framework, the tool call and result are formatted within the content string as:
    ```
    Action: <tool_name>
    Action Input: <tool_input>
    Observation: <observation>
    ```
    """
    if not content:
        return

    try:
        action_match = REACT_ACTION_REGEX.search(content)
        action_input_match = REACT_ACTION_INPUT_REGEX.search(content, action_match.end()) if action_match else None
        if action_match and action_input_match and isinstance(tool_calls_info, list):
            tool_name = content[action_match.end() : action_input_match.start()].strip().strip("*").strip()
            tool_input_with_observation = content[action_input_match.end() :].lstrip().split("\nObservation:")
            tool_input = tool_input_with_observation[0].strip("`").strip().strip(' "')
            observation = ""
            if len(tool_input_with_observation) > 1:
                observation = tool_input_with_observation[1].strip()
            tool_calls_info.append(
                ToolCall(
                    name=tool_name,
                    arguments=safe_load_json(tool_input),
                    tool_id="",
                    type="function",
                )
            )
            if observation:
                tool_result_info = ToolResult(
                    name=tool_name,
                    result=str(observation) if observation else "",
                    tool_id="",
                    type="tool_result",
                )
                tool_results_info.append(tool_result_info)
            if is_input:
                core.dispatch(DISPATCH_ON_TOOL_CALL_OUTPUT_USED, (tool_name + tool_input, span))
            else:
                core.dispatch(
                    DISPATCH_ON_LLM_TOOL_CHOICE,
                    (
                        tool_name + tool_input,
                        tool_name,
                        tool_input,
                        {
                            "trace_id": format_trace_id(span.trace_id),
                            "span_id": str(span.span_id),
                        },
                        get_tool_version_from_llm_span(span, tool_name),
                    ),
                )
    except Exception:
        logger.warning("Failed to capture plain text tool call from content: %s", content, exc_info=True)


def get_metadata_from_kwargs(
    kwargs: dict[str, Any], integration_name: str = "openai", operation: str = "chat"
) -> dict[str, Any]:
    metadata = {}
    keys_to_include: tuple[str, ...] = COMMON_METADATA_KEYS
    if integration_name == "openai":
        keys_to_include += OPENAI_METADATA_CHAT_KEYS if operation == "chat" else OPENAI_METADATA_COMPLETION_KEYS
    elif integration_name == "litellm":
        keys_to_include += LITELLM_METADATA_CHAT_KEYS if operation == "chat" else LITELLM_METADATA_COMPLETION_KEYS
    metadata = {k: load_data_value(v) for k, v in kwargs.items() if k in keys_to_include and not _is_openai_sentinel(v)}
    return metadata


def openai_get_input_messages_from_response_input(
    messages: Optional[Union[str, list[dict[str, Any]]]],
) -> list[Message]:
    """Parses the input to openai responses api into a list of input messages

    Args:
        messages: the input to openai responses api

    Returns:
        - A list of processed messages
    """
    processed, _ = _openai_parse_input_response_messages(messages)
    return processed


_OPENAI_HOSTED_TOOL_NAMES = {
    "web_search_call": "web_search",
    "file_search_call": "file_search",
    "code_interpreter_call": "code_interpreter",
}
# Allowlist: SDK models accept extra fields, so new provider fields must not reach the span unreviewed.
_OPENAI_WEB_SEARCH_ACTION_KEYS = ("type", "query", "queries", "url", "pattern")
# Code interpreter stdout can be MBs and is replayed as input on later turns; an oversized event drops all I/O.
_HOSTED_TOOL_LOGS_MAX_CHARS = 4096


def _openai_hosted_tool_message(item: Any) -> Message:
    """Build a tool call + tool result message for a tool OpenAI runs server-side (web/file search, code)."""
    item_type = str(_get_attr(item, "type", ""))
    name = _OPENAI_HOSTED_TOOL_NAMES[item_type]
    tool_id = str(_get_attr(item, "id", ""))
    status = _get_attr(item, "status", None)
    result: dict[str, Any] = {"status": status}
    if item_type == "web_search_call":
        action = load_data_value(_get_attr(item, "action", None)) or {}
        arguments = (
            {k: action[k] for k in _OPENAI_WEB_SEARCH_ACTION_KEYS if k in action} if isinstance(action, dict) else {}
        )
        sources = action.get("sources") if isinstance(action, dict) else None
        if sources:
            result["sources"] = [
                {k: s[k] for k in ("url", "title") if isinstance(s, dict) and s.get(k)} for s in sources
            ]
    elif item_type == "file_search_call":
        arguments = {"queries": load_data_value(_get_attr(item, "queries", None)) or []}
        results = _get_attr(item, "results", None)
        if results:
            result["results"] = [
                {
                    k: _get_attr(r, k, None)
                    for k in ("file_id", "filename", "score")
                    if _get_attr(r, k, None) is not None
                }
                for r in results
            ]
    else:
        arguments = {k: _get_attr(item, k, None) for k in ("code", "container_id") if _get_attr(item, k, None)}
        outputs = _get_attr(item, "outputs", None)
        if outputs:
            result["outputs"] = [
                str(_get_attr(o, "logs", ""))[:_HOSTED_TOOL_LOGS_MAX_CHARS]
                if _get_attr(o, "type", None) == "logs"
                else IMAGE_FALLBACK_MARKER
                for o in outputs
            ]
    return Message(
        role="assistant",
        content="",
        tool_calls=[ToolCall(name=name, arguments=arguments, tool_id=tool_id, type=item_type)],
        tool_results=[ToolResult(name=name, result=safe_json(result) or "", tool_id=tool_id, type="tool_result")],
    )


def _openai_parse_input_response_messages(
    messages: Optional[Union[str, list[dict[str, Any]]]], system_instructions: Optional[str] = None
) -> tuple[list[Message], list[str]]:
    """
    Parses input messages from the openai responses api into a list of processed messages
    and a list of tool call IDs.

    Args:
        messages: A list of output messages

    Returns:
        - A list of processed messages
        - A list of tool call IDs
    """
    processed: list[Message] = []
    tool_call_ids: list[str] = []

    if system_instructions:
        processed.append(Message(role="system", content=system_instructions))

    if not messages:
        return processed, tool_call_ids

    if isinstance(messages, str):
        return [Message(content=messages, role="user")], tool_call_ids

    for item in messages:
        processed_item: Message = Message()
        call_id = _get_attr(item, "call_id", None)
        role = _get_attr(item, "role", None)
        content = _get_attr(item, "content", None)
        arguments = _get_attr(item, "arguments", None)
        input_ = _get_attr(item, "input", None)
        output = _get_attr(item, "output", None)
        name = str(_get_attr(item, "name", ""))
        item_type = _get_attr(item, "type", None)
        # Handle regular message
        if role is not None and content is not None:
            processed_item_content = ""
            image_parts: list[ImagePart] = []
            if isinstance(content, list):
                for content_part in content:
                    processed_item_content += str(_get_attr(content_part, "text", "") or "")
                    processed_item_content += str(_get_attr(content_part, "refusal", "") or "")

                    content_part_type = _get_attr(content_part, "type", None)
                    if content_part_type == INPUT_TYPE_IMAGE:
                        image_part, image_text = _openai_image_part(content_part)
                        if image_part:
                            image_parts.append(image_part)
                        else:
                            processed_item_content += image_text
                    elif content_part_type == INPUT_TYPE_FILE:
                        processed_item_content += _extract_file_reference(content_part)
            else:
                processed_item_content = content
            # An image-only message has no text left once the image is captured, but still must be
            # emitted so the captured image_parts reach the span.
            if processed_item_content or image_parts:
                processed_item["content"] = str(processed_item_content)
                processed_item["role"] = role
            if image_parts:
                processed_item["image_parts"] = image_parts
        elif item_type in ("function_call", "custom_tool_call"):
            # Process `ResponseFunctionToolCallParam` or ResponseCustomToolCallParam type from input messages
            arguments_str = arguments or input_ or OAI_HANDOFF_TOOL_ARG
            arguments = safe_load_json(str(arguments_str))

            tool_call_info = ToolCall(
                tool_id=str(call_id),
                arguments=arguments,
                name=name,
                type=str(item_type),
            )
            processed_item.update(
                {
                    "role": "assistant",
                    "tool_calls": [tool_call_info],
                }
            )
        elif item_type == "function_call_output":
            # Process `FunctionCallOutput` type from input messages
            if isinstance(output, list):
                # output can be a list of ResponseFunctionCallOutputItem (input_text, input_image, input_file).
                # Only text items are captured; image/file content in tool results is not currently supported.
                output = "".join(
                    str(_get_attr(part, "text", ""))
                    for part in output
                    if _get_attr(part, "type", None) == INPUT_TYPE_TEXT
                )
            elif not isinstance(output, str):
                output = safe_json(output)
            tool_result_info = ToolResult(
                tool_id=str(call_id),
                result=str(output) if output else "",
                name=name,
                type=str(item_type),
            )
            processed_item.update(
                {
                    "role": "user",
                    "tool_results": [tool_result_info],
                }
            )
            tool_call_ids.append(str(call_id))
        elif item_type == "computer_call_output":
            # A computer-use screenshot is sent back by the caller in the next request's input, so
            # this is where it actually arrives. Without a branch here the item matches nothing and
            # is dropped, losing the screenshot entirely.
            processed_item.update({"role": "user", "content": _extract_image_reference(output)})
        elif item_type in _OPENAI_HOSTED_TOOL_NAMES:
            # A hosted tool item from a prior turn, passed back as input.
            processed_item.update(_openai_hosted_tool_message(item))
        if processed_item:
            processed.append(processed_item)

    return processed, tool_call_ids


def openai_get_output_messages_from_response(
    response: Optional[Any], integration: Any = None
) -> tuple[list[Message], list[ToolDefinition]]:
    """
    Parses the output to openai responses api into a list of output messages and a list of
    MCP tool definitions returned from the MCP server.

    Args:
        response: An OpenAI response object or dictionary containing output messages

    Returns:
        - A list of processed messages
        - A list of MCP tool definitions
    """
    if not response:
        return [], []

    messages = _get_attr(response, "output", [])
    if not messages:
        return [], []

    processed_messages, _, mcp_tool_definitions = _openai_parse_output_response_messages(messages, integration)

    return processed_messages, mcp_tool_definitions


def _openai_parse_output_response_messages(
    messages: list[Any], integration: Any = None
) -> tuple[list[Message], list[ToolCall], list[ToolDefinition]]:
    """
    Parses output messages from the openai responses api into a list of processed messages
    and a list of tool call outputs and a list of MCP tool definitions.

    Args:
        messages: A list of output messages

    Returns:
        - A list of processed messages
        - A list of tool call outputs
    """
    processed: list[Message] = []
    tool_call_outputs: list[ToolCall] = []
    mcp_tool_definitions: list[ToolDefinition] = []

    for item in messages:
        message: Message = Message()
        message_type = _get_attr(item, "type", "")

        if message_type == "message":
            text = ""
            for content in _get_attr(item, "content", []) or []:
                text += str(_get_attr(content, "text", "") or "")
                text += str(_get_attr(content, "refusal", "") or "")
            message.update({"role": str(_get_attr(item, "role", "assistant")), "content": text})
        elif message_type == "reasoning":
            message.update(
                {
                    "role": "reasoning",
                    "content": safe_json(
                        {
                            "summary": _get_attr(item, "summary", ""),
                            "encrypted_content": _get_attr(item, "encrypted_content", ""),
                            "id": _get_attr(item, "id", ""),
                        }
                    )
                    or "",
                }
            )
        elif message_type == "function_call" or message_type == "custom_tool_call":
            call_id = _get_attr(item, "call_id", "")
            name = _get_attr(item, "name", "")
            raw_arguments = _get_attr(item, "input", "") or _get_attr(item, "arguments", OAI_HANDOFF_TOOL_ARG)
            arguments = safe_load_json(str(raw_arguments))
            tool_call_info = ToolCall(
                tool_id=str(call_id),
                arguments=arguments,
                name=str(name),
                type=str(_get_attr(item, "type", "function")),
            )
            tool_call_outputs.append(tool_call_info)
            message.update(
                {
                    "tool_calls": [tool_call_info],
                    "role": "assistant",
                }
            )
        elif message_type == "mcp_call":
            call_id = str(_get_attr(item, "id", ""))
            name = str(_get_attr(item, "name", ""))
            raw_arguments = _get_attr(item, "arguments", OAI_HANDOFF_TOOL_ARG)
            arguments = safe_load_json(str(raw_arguments))
            output = str(_get_attr(item, "output", ""))
            tool_call_info = ToolCall(
                tool_id=call_id,
                arguments=arguments,
                name=name,
                type=str(message_type),
            )
            tool_call_outputs.append(tool_call_info)
            tool_result_info = ToolResult(
                name=name,
                result=output,
                tool_id=call_id,
                type="mcp_tool_result",
            )
            message.update(
                {
                    "tool_calls": [tool_call_info],
                    "tool_results": [tool_result_info],
                    "role": "assistant",
                }
            )
        elif message_type == "mcp_list_tools":
            mcp_tool_definitions.extend(_openai_get_tool_definitions(_get_attr(item, "tools", [])))
            continue
        elif message_type == "image_generation_call":
            # result holds the generated image as raw base64. Capturing it as an image_part is
            # follow-up work (MLOB-6408); the fallback below would put the whole payload in the text.
            message.update({"content": IMAGE_FALLBACK_MARKER, "role": "assistant"})
        elif message_type == "computer_call_output":
            # A screenshot's image_url may be an inline data URL, which must not reach the text.
            message.update({"content": _extract_image_reference(_get_attr(item, "output", None)), "role": "user"})
        elif message_type in _OPENAI_HOSTED_TOOL_NAMES:
            # Not added to tool_call_outputs: OpenAI runs these itself, so no client tool span will consume the link.
            message.update(_openai_hosted_tool_message(item))
        else:
            # Bound the catch-all: an unrecognized item may carry a binary payload on any field, and
            # str() of an SDK model renders every value. Truncate rather than leak the next one.
            message.update({"content": str(item)[:_UNKNOWN_OUTPUT_ITEM_MAX_CHARS], "role": "assistant"})

        processed.append(message)

    return processed, tool_call_outputs, mcp_tool_definitions


def openai_get_metadata_from_response(
    response: Optional[Any], kwargs: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    metadata = {}

    if kwargs:
        metadata.update(
            {
                k: v
                for k, v in kwargs.items()
                if k in OPENAI_METADATA_RESPONSE_KEYS + COMMON_METADATA_KEYS and not _is_openai_sentinel(v)
            }
        )

    if not response:
        return metadata

    # Add metadata from response
    for field in ["temperature", "max_output_tokens", "top_p", "tool_choice", "truncation", "text", "user"]:
        value = getattr(response, field, None)
        if value is not None:
            metadata[field] = load_data_value(value)

    # The responses API reports why generation stopped early ("content_filter", "max_output_tokens") under
    # incomplete_details. Surface it under the same key the chat/completions paths use so both are queryable.
    incomplete_reason = _get_attr(getattr(response, "incomplete_details", None) or {}, "reason", None)
    if incomplete_reason:
        metadata["finish_reason"] = str(incomplete_reason)

    return metadata


def _extract_image_reference(obj: Any) -> str:
    """Reference text for an image: its URL, else its file_id, else the marker.

    Never inline content, and never a non-str: callers concatenate this straight into message
    text. Accepts the nested image_url.url object as well as the bare string.
    """
    image_url = _get_attr(obj, "image_url", None)
    reference = _get_attr(image_url, "url", None) or image_url or _get_attr(obj, "file_id", None)
    if not isinstance(reference, str) or _is_data_url(reference):
        return IMAGE_FALLBACK_MARKER
    return reference


def _openai_image_part(part: Any) -> tuple[Optional[ImagePart], str]:
    """Image part for an OpenAI input_image part, and the text that stands for it: a marker, or the image URL.

    The chat-shaped nested image_url.url is unwrapped too: the SDK does not enforce the string shape at runtime, and a
    dict here would leak the payload inline.
    """
    url = _get_attr(part, "image_url", None)
    image_part, marker = _capture_inline_image(_get_attr(url, "url", None) or url)
    if image_part:
        return image_part, IMAGE_DETECTED_MARKER
    return None, marker or _extract_image_reference(part)


def _extract_file_reference(obj: Any) -> str:
    """Extract file reference with fallback priority: file_url → file_id → filename → [file]."""
    return (
        _get_attr(obj, "file_url", None)
        or _get_attr(obj, "file_id", None)
        or _get_attr(obj, "filename", None)
        or FILE_FALLBACK_MARKER
    )


def _extract_content_item_text(content_item: Any) -> str:
    """Extract text representation from a content item (text/image/file)."""
    item_type = _get_attr(content_item, "type", None)
    if item_type == INPUT_TYPE_IMAGE:
        return _extract_image_reference(content_item)
    elif item_type == INPUT_TYPE_FILE:
        return _extract_file_reference(content_item)
    elif item_type == INPUT_TYPE_TEXT or item_type is None:
        text = _get_attr(content_item, "text", "")
        return str(text) if text else ""

    return ""


def _normalize_prompt_variables(variables: dict[str, Any]) -> dict[str, Any]:
    """Converts OpenAI SDK response objects or dicts into simple key-value pairs.

    Example:
        Input:  {"msg": ResponseInputText(text="Hello"), "doc": ResponseInputFile(file_id="file-123")}
        Output: {"msg": "Hello", "doc": "file-123"}
    """
    if not variables or not isinstance(variables, dict):
        return {}

    return {key: _extract_content_item_text(value) or value for key, value in variables.items()}


def _extract_chat_template_from_instructions(
    instructions: list[Any], variables: dict[str, Any]
) -> list[dict[str, str]]:
    """
    Extract a chat template from OpenAI response instructions by replacing variable values with placeholders.

    Uses {{variable_name}} when values are available. Falls back to [image]/[file] markers when
    OpenAI strips the values (e.g., by default URL stripping behavior).

    Args:
        instructions: list of instruction messages from the OpenAI response
        variables: Dictionary of variables used in the prompt

    Returns:
        list of chat template messages with placeholders (e.g., {{variable_name}}, [image], [file])
    """
    chat_template = []

    # Build value:placeholder map - exclude fallback markers so they remain as-is in the template
    value_to_placeholder = {}
    for var_name, var_value in variables.items():
        if var_value is None:
            continue
        value_str = str(var_value)
        if value_str and value_str not in (IMAGE_FALLBACK_MARKER, FILE_FALLBACK_MARKER):
            value_to_placeholder[value_str] = f"{{{{{var_name}}}}}"

    # Sort by length (longest first) to handle overlapping values correctly
    sorted_values = sorted(value_to_placeholder.keys(), key=len, reverse=True)

    for instruction in instructions:
        role = _get_attr(instruction, "role", "")
        if not role:
            continue

        content_items = _get_attr(instruction, "content", [])
        if not content_items:
            continue

        text_parts = [_extract_content_item_text(item) for item in content_items]
        text_parts = [part for part in text_parts if part]

        if not text_parts:
            continue

        # Combine text and replace variable values with placeholders (longest first)
        full_text = "".join(text_parts)
        for value_str in sorted_values:
            placeholder = value_to_placeholder[value_str]
            full_text = full_text.replace(value_str, placeholder)

        chat_template.append({"role": role, "content": full_text})

    return chat_template


def _has_multimodal_inputs(variables: dict[str, Any]) -> bool:
    """Check if prompt variables contain multimodal inputs (image/file)."""
    if not variables or not isinstance(variables, dict):
        return False
    for value in variables.values():
        item_type = _get_attr(value, "type", None)
        if item_type in (INPUT_TYPE_IMAGE, INPUT_TYPE_FILE):
            return True
    return False


def set_prompt_tracking_tags(span: _LLMObsSpan, *, is_multimodal: bool = False) -> None:
    """Set prompt tracking telemetry tags on a span.

    Args:
        span: The span to tag
        is_multimodal: Whether the prompt contains image/file inputs
    """
    new_tags = {PROMPT_TRACKING_INSTRUMENTATION_METHOD: INSTRUMENTATION_METHOD_AUTO}
    if is_multimodal:
        new_tags[PROMPT_MULTIMODAL] = "true"

    _annotate_llmobs_span_data(span, tags=new_tags)


def openai_set_meta_tags_from_response(
    span: _LLMObsSpan, kwargs: dict[str, Any], response: Optional[Any], integration: Any = None
) -> None:
    """Extract input/output tags from response and set them as temporary "_ml_obs.meta.*" tags."""
    input_data = kwargs.get("input", [])

    # For reusable prompts, input may not be in kwargs, extract from response.instructions
    if not input_data and response and "prompt" in kwargs:
        instructions = _get_attr(response, "instructions", [])
        if instructions:
            input_data = load_data_value(instructions)

    input_messages = openai_get_input_messages_from_response_input(input_data)

    if "instructions" in kwargs:
        input_messages.insert(0, Message(content=str(kwargs["instructions"]), role="system"))

    validated_prompt = None
    prompt_data = kwargs.get("prompt")
    if prompt_data:
        try:
            prompt_data = dict(prompt_data)  # Make a copy to avoid modifying the original
            raw_variables = prompt_data.get("variables", {})
            # Read multimodality off the raw values: _has_multimodal_inputs keys off the SDK object's
            # type attr, which normalizing to plain strings discards.
            has_multimodal = _has_multimodal_inputs(raw_variables)
            # Normalize unconditionally. Gating this on the chat_template path below left an inline
            # image's full data URL on the span whenever that path was not taken -- a failed request
            # with no response, a caller supplying its own template, or instructions not echoed back.
            variables = _normalize_prompt_variables(raw_variables)
            if variables:
                prompt_data["variables"] = variables

            # Extract chat_template from response instructions if not already provided
            if response and not prompt_data.get("chat_template") and not prompt_data.get("template"):
                instructions = _get_attr(response, "instructions", None)
                if instructions:
                    chat_template = _extract_chat_template_from_instructions(instructions, variables)
                    if chat_template:
                        prompt_data["chat_template"] = chat_template

            validated_prompt = _validate_prompt(prompt_data, strict_validation=False)
            set_prompt_tracking_tags(span, is_multimodal=has_multimodal)
        except (TypeError, ValueError, AttributeError) as e:
            logger.debug("Failed to validate prompt for OpenAI response: %s", e)

    _annotate_llmobs_span_data(
        span,
        input_messages=input_messages,
        metadata=openai_get_metadata_from_response(response, kwargs),
        prompt=validated_prompt,
    )

    # Gate on output presence only: a genuine model error leaves no response,
    # while an AI Guard block after the model call errors the span but keeps a
    # valid response (APPSEC-68147).
    if not response:
        _annotate_llmobs_span_data(span, output_messages=[Message(content="")])
        return

    output_messages, mcp_tool_definitions = openai_get_output_messages_from_response(response, integration)
    tools = _openai_get_tool_definitions(kwargs.get("tools") or [])
    tool_definitions = (tools + mcp_tool_definitions) if (mcp_tool_definitions or tools) else None
    _annotate_llmobs_span_data(span, output_messages=output_messages, tool_definitions=tool_definitions)


OPENAI_DECISION_REQUEST_KEYS = (
    "model",
    "input",
    "questions",
    "prompt_cache_key",
    "prompt_cache_options",
    "safety_identifier",
)


def openai_set_meta_tags_from_decision(span: _LLMObsSpan, kwargs: dict[str, Any], response: Optional[Any]) -> None:
    """Record the decisions request body as the input and the response body, without usage, as the output.

    The questions decide what the model answers, so they stay with the input instead of in metadata. Inline images are
    captured as image parts and replaced in the body by a marker. Only known request fields are taken from extra_body,
    since its other fields can carry credentials.
    """
    extra_body = kwargs.get("extra_body")
    sources = (kwargs, extra_body) if isinstance(extra_body, dict) else (kwargs,)
    body = {}
    for source in sources:
        body.update(
            {k: v for k, v in source.items() if k in OPENAI_DECISION_REQUEST_KEYS and not _is_openai_sentinel(v)}
        )
    image_parts: list[ImagePart] = []
    input_message = Message(
        role="user", content=safe_json(_openai_decision_body(load_data_value(body), image_parts)) or ""
    )
    if image_parts:
        input_message["image_parts"] = image_parts
    _annotate_llmobs_span_data(span, input_messages=[input_message])
    if not response:
        _annotate_llmobs_span_data(span, output_messages=[Message(content="")])
        return

    if hasattr(response, "model_dump"):
        output = response.model_dump(mode="json", exclude_unset=True)
    else:
        output = load_data_value(response)
    if isinstance(output, dict):
        output.pop("usage", None)
    _annotate_llmobs_span_data(span, output_messages=[Message(role="assistant", content=safe_json(output) or "")])


def _openai_decision_body(value: Any, image_parts: list[ImagePart]) -> Any:
    """Replace inline images in input_image parts with a marker; input_json data is caller data, so it is kept as is."""
    if isinstance(value, dict):
        if value.get("type") == "input_json":
            return value
        if value.get("type") == "input_image":
            image_part, image_text = _openai_image_part(value)
            if image_part:
                image_parts.append(image_part)
            return {**value, "image_url": image_text}
        return {k: _openai_decision_body(v, image_parts) for k, v in value.items()}
    if isinstance(value, list):
        return [_openai_decision_body(v, image_parts) for v in value]
    return value


# OpenAI hosted MCP tool fields that carry no credential; headers, authorization and the URL path,
# query and fragment can, so only these and the URL origin are recorded.
_SAFE_OPENAI_MCP_TOOL_FIELDS = (
    "type",
    "server_label",
    "server_description",
    "connector_id",
    "require_approval",
    "allowed_tools",
)


def safe_mcp_tool_config(tool: Any, *, allowlist: Iterable[str] = _SAFE_OPENAI_MCP_TOOL_FIELDS) -> dict[str, Any]:
    """Hosted MCP tool configuration keeping only the allowlist fields, with server_url reduced to its origin."""
    config = load_data_value(tool)
    if not isinstance(config, dict):
        return {}
    safe = {key: config[key] for key in allowlist if config.get(key) is not None}
    server_url = config.get("server_url")
    origin = url_origin(server_url) if isinstance(server_url, str) else None
    if origin:
        safe["server_url"] = origin
    return safe


def _without_domain_secret_values(value: Any) -> Any:
    """Copy of value where each container network policy domain secret keeps only its domain and name."""
    if isinstance(value, dict):
        return {
            key: [
                {field: secret[field] for field in ("domain", "name") if field in secret}
                for secret in item
                if isinstance(secret, dict)
            ]
            if key == "domain_secrets" and isinstance(item, list)
            else _without_domain_secret_values(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_domain_secret_values(item) for item in value]
    return value


def safe_tool_config(tool: Any, *, allowlist: Iterable[str] = _SAFE_OPENAI_MCP_TOOL_FIELDS) -> Any:
    """Tool configuration as recorded: MCP tools keep the allowlist fields, domain secret values are dropped."""
    config = load_data_value(tool)
    if isinstance(config, dict) and config.get("type") == "mcp":
        return safe_mcp_tool_config(config, allowlist=allowlist)
    return _without_domain_secret_values(config)


def _safe_response_tools(tools: Any, *, allowlist: Iterable[str] = _SAFE_OPENAI_MCP_TOOL_FIELDS) -> Any:
    """Response tools as recorded in metadata, each reduced by safe_tool_config."""
    if not isinstance(tools, list):
        return tools
    return [safe_tool_config(tool, allowlist=allowlist) for tool in tools]


def _openai_get_tool_definitions(tools: list[Any]) -> list[ToolDefinition]:
    tool_definitions = []
    for tool in tools:
        # chat API tool access
        if _get_attr(tool, "function", None):
            function = _get_attr(tool, "function", {})
            tool_definition = ToolDefinition(
                name=str(_get_attr(function, "name", "")),
                description=str(_get_attr(function, "description", "")),
                schema=_get_attr(function, "parameters", {}),
            )
        # chat API custom tool access
        elif _get_attr(tool, "custom", None):
            custom_tool = _get_attr(tool, "custom", {})
            tool_definition = ToolDefinition(
                name=str(_get_attr(custom_tool, "name", "")),
                description=str(_get_attr(custom_tool, "description", "")),
                schema=_get_attr(custom_tool, "format", {}),  # format is a dict
            )
        # chat API function access and response API tool access
        # only handles FunctionToolParam, CustomToolParam and McpListToolsTool for response API for now
        else:
            tool_definition = ToolDefinition(
                name=str(_get_attr(tool, "name", "")),
                description=str(_get_attr(tool, "description", "")),
                schema=_get_attr(tool, "parameters", {})
                or _get_attr(tool, "format", {})
                or _get_attr(tool, "input_schema", {}),
            )
        if not any(tool_definition.values()):
            continue
        if _get_attr(tool, "defer_loading", False):
            tool_definition["description"] = ""
            tool_definition["schema"] = {}
        tool_definitions.append(tool_definition)
    return tool_definitions


class OaiSpanAdapter:
    """Adapter for Oai Agents SDK Span objects that the llmobs integration code will use.
    This is to consolidate the code where we access oai library types which provides a clear starting point for
    troubleshooting data issues.
    It is also handy for providing defaults when we bump into missing data or unexpected data shapes.
    """

    def __init__(self, oai_span: Any) -> None:
        self._raw_oai_span = oai_span  # openai span data type

    @property
    def span_id(self) -> str:
        """Get the span ID."""
        span_id: str = self._raw_oai_span.span_id
        return span_id

    @property
    def trace_id(self) -> str:
        """Get the trace ID."""
        trace_id: str = self._raw_oai_span.trace_id
        return trace_id

    @property
    def name(self) -> str:
        """Get the span name."""
        if hasattr(self._raw_oai_span, "span_data") and hasattr(self._raw_oai_span.span_data, "name"):
            name: str = self._raw_oai_span.span_data.name
            return name
        if self.span_type == "turn":
            # Turn spans carry no name: name them after the agent and the turn number.
            agent_name = getattr(self._raw_oai_span.span_data, "agent_name", None)
            turn = getattr(self._raw_oai_span.span_data, "turn", None)
            if agent_name and turn is not None:
                return f"{agent_name} turn {turn}"
        return f"openai_agents.{self.span_type.lower()}"

    @property
    def span_type(self) -> str:
        """Get the span type."""
        if hasattr(self._raw_oai_span, "span_data") and hasattr(self._raw_oai_span.span_data, "type"):
            span_type: str = self._raw_oai_span.span_data.type
            return span_type
        return ""

    @property
    def llmobs_span_kind(self) -> Optional[str]:
        kind_mapping = {
            "function": "tool",
            "agent": "agent",
            "handoff": "tool",
            "response": "llm",
            "guardrail": "task",
            "custom": "task",
            # One Runner run, and one turn of its agent loop (openai-agents >= 0.14).
            "task": "workflow",
            "turn": "task",
        }
        return kind_mapping.get(self.span_type)

    @property
    def is_runner_span(self) -> bool:
        """Whether this is a task or turn span, which the SDK nests between the trace, agents and model calls."""
        return self.span_type in ("task", "turn")

    @property
    def input(self) -> Union[str, list[Any]]:
        """Get the span data input."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return ""
        return getattr(self._raw_oai_span.span_data, "input", "")

    @property
    def output(self) -> Optional[str]:
        """Get the span data output."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None
        return getattr(self._raw_oai_span.span_data, "output", None)

    @property
    def response(self) -> Optional[Any]:
        """Get the span data response."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None
        return getattr(self._raw_oai_span.span_data, "response", None)

    @property
    def from_agent(self) -> str:
        """Get the span data from_agent."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return ""
        return getattr(self._raw_oai_span.span_data, "from_agent", "")

    @property
    def to_agent(self) -> str:
        """Get the span data to_agent."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return ""
        return getattr(self._raw_oai_span.span_data, "to_agent", "")

    @property
    def handoffs(self) -> Optional[list[str]]:
        """Get the span data handoffs."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None
        return getattr(self._raw_oai_span.span_data, "handoffs", None)

    @property
    def tools(self) -> Optional[list[str]]:
        """Get the span data tools."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None
        return getattr(self._raw_oai_span.span_data, "tools", None)

    @property
    def data(self) -> Any:
        """Get the span data for custom spans."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None
        return getattr(self._raw_oai_span.span_data, "data", None)

    @property
    def formatted_custom_data(self) -> dict[str, Any]:
        """Get the custom span data in a formatted way."""
        data = self.data
        if not data:
            return {}
        formatted: dict[str, Any] = load_data_value(data)
        return formatted

    @property
    def response_output_text(self) -> str:
        """Get the output text from the response."""
        if not self.response:
            return ""
        output_text: str = self.response.output_text
        return output_text

    @property
    def response_system_instructions(self) -> Optional[str]:
        """Get the system instructions from the response."""
        if not self.response:
            return None
        return getattr(self.response, "instructions", None)

    @property
    def llmobs_model_name(self) -> Optional[str]:
        """Get the model name formatted for LLMObs."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None

        if self.span_type == "response" and self.response:
            if hasattr(self.response, "model"):
                model: Optional[str] = self.response.model
                return model
        return None

    @property
    def llmobs_metrics(self) -> Optional[dict[str, Any]]:
        """Get metrics from the span data formatted for LLMObs."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None

        metrics = {}

        if self.span_type == "response" and self.response and hasattr(self.response, "usage"):
            usage = self.response.usage
            if hasattr(usage, "input_tokens"):
                metrics["input_tokens"] = usage.input_tokens
            if hasattr(usage, "output_tokens"):
                metrics["output_tokens"] = usage.output_tokens
            if hasattr(usage, "total_tokens"):
                metrics["total_tokens"] = usage.total_tokens
            # Chat completion returns `completion_tokens_details` while responses api returns `output_tokens_details`
            reasoning_output_tokens_details = _get_attr(usage, "completion_tokens_details", {}) or _get_attr(
                usage, "output_tokens_details", {}
            )
            reasoning_output_tokens = _get_attr(reasoning_output_tokens_details, "reasoning_tokens", None)
            if reasoning_output_tokens is not None:
                metrics["reasoning_output_tokens"] = reasoning_output_tokens

        return metrics if metrics else None

    @property
    def llmobs_metadata(self) -> Optional[dict[str, Any]]:
        """Get metadata from the span data formatted for LLMObs."""
        if not hasattr(self._raw_oai_span, "span_data"):
            return None

        metadata = {}

        if self.span_type == "response" and self.response:
            for field in ["temperature", "max_output_tokens", "top_p", "tools", "tool_choice", "truncation"]:
                if hasattr(self.response, field):
                    value = getattr(self.response, field)
                    if value is not None:
                        value = load_data_value(value)
                        metadata[field] = _safe_response_tools(value) if field == "tools" else value

            if hasattr(self.response, "text") and self.response.text:
                metadata["text"] = load_data_value(self.response.text)

        if self.span_type == "custom" and hasattr(self._raw_oai_span.span_data, "data"):
            custom_data = getattr(self._raw_oai_span.span_data, "data", None)
            if custom_data:
                metadata.update(custom_data)

        if self.is_runner_span:
            span_data = self._raw_oai_span.span_data
            if self.span_type == "turn":
                for field in ("turn", "agent_name"):
                    value = getattr(span_data, field, None)
                    if value is not None:
                        metadata[field] = value
            # Aggregate token usage of the run or turn. It goes in metadata rather than metrics, since the model
            # call spans below already report these tokens and metrics on both would count them twice.
            usage = getattr(span_data, "usage", None)
            if isinstance(usage, dict) and usage:
                metadata["usage"] = usage
            extra_metadata = getattr(span_data, "metadata", None)
            if isinstance(extra_metadata, dict):
                metadata.update({key: value for key, value in extra_metadata.items() if key not in metadata})

        return metadata if metadata else None

    @property
    def error(self) -> Optional[dict[str, Any]]:
        """Get span error if it exists."""
        return self._raw_oai_span.error if hasattr(self._raw_oai_span, "error") else None

    def get_error_message(self) -> Optional[str]:
        """Get the error message if an error exists."""
        if not self.error:
            return None
        return self.error.get("message")

    def get_error_data(self) -> Optional[dict[str, Any]]:
        """Get the error data if an error exists."""
        if not self.error:
            return None
        return self.error.get("data")

    def llmobs_input_messages(self) -> tuple[list[Message], list[str]]:
        """Returns processed input messages for LLM Obs LLM spans.

        Returns:
            - A list of processed messages
            - A list of tool call IDs for span linking purposes
        """
        return _openai_parse_input_response_messages(self.input, self.response_system_instructions)

    def llmobs_output_messages(self) -> tuple[list[Message], list[ToolCall], list[ToolDefinition]]:
        """Returns processed output messages for LLM Obs LLM spans.

        Returns:
            - A list of processed messages
            - A list of tool calls for span linking purposes
            - A list of MCP tool definitions
        """
        if not self.response or not self.response.output:
            return [], [], []

        messages: Any = self.response.output
        if not messages:
            return [], [], []

        if not isinstance(messages, list):
            messages = [messages]

        return _openai_parse_output_response_messages(messages)

    def llmobs_trace_input(self) -> Optional[str]:
        """Converts Response span data to an input value for top level trace.

        Returns:
            The input content if found, None otherwise.
        """
        if not self.response or not self.input:
            return None

        try:
            messages, _ = self.llmobs_input_messages()
            if messages and len(messages) > 0:
                return messages[-1].get("content")
        except (AttributeError, IndexError):
            from ddtrace.internal.logger import get_logger

            logger = get_logger(__name__)
            logger.warning("Failed to process input messages from `response` span", exc_info=True)
        return None


class OaiTraceAdapter:
    """Adapter for OpenAI Agents SDK Trace objects.

    This class provides a clean interface for the integration code to interact with
    OpenAI Agents SDK Trace objects without needing to know their internal structure.
    """

    def __init__(self, oai_trace: Any) -> None:
        self._trace = oai_trace  # openai trace data type

    @property
    def trace_id(self) -> str:
        """Get the trace ID."""
        trace_id: str = self._trace.trace_id
        return trace_id

    @property
    def name(self) -> str:
        """Get the trace name."""
        return getattr(self._trace, "name", "Agent workflow")

    @property
    def group_id(self) -> Optional[str]:
        """Get the group ID if it exists."""
        try:
            group_id: Optional[str] = self._trace.export().get("group_id")
            return group_id
        except (AttributeError, KeyError):
            return None

    @property
    def metadata(self) -> Optional[dict[str, Any]]:
        """Get the trace metadata if it exists."""
        return self._trace.metadata if hasattr(self._trace, "metadata") else None

    @property
    def raw_trace(self) -> Any:
        """Get the raw OpenAI Agents SDK trace."""
        return self._trace


@dataclass
class LLMObsTraceInfo:
    """Metadata for llmobs trace used for setting root span attributes and span links"""

    trace_id: str
    span_id: str
    """
    We only update trace's input/output llm spans when that llm span's parent is a top-level agent span.
    This is to ignore extraneous nested llm spans that aren't part of the core agent logic.
    """
    current_top_level_agent_span_id: Optional[str] = None
    input_oai_span: Optional[OaiSpanAdapter] = None
    output_oai_span: Optional[OaiSpanAdapter] = None


def get_final_message_converse_stream_message(
    message: dict[str, Any], text_blocks: dict[int, str], tool_blocks: dict[int, dict[str, Any]]
) -> Message:
    """Process a message and its content blocks into LLM Obs message format.

    Args:
        message: A message to be processed containing role and content block indices
        text_blocks: Mapping of content block indices to their text content
        tool_blocks: Mapping of content block indices to their tool usage data

    Returns:
        dict containing the processed message with content and optional tool calls
    """
    indices = sorted(message.get("content_block_indicies", []))
    message_output = Message(role=message["role"])

    text_contents = [text_blocks[idx] for idx in indices if idx in text_blocks]
    message_output.update({"content": "".join(text_contents)} if text_contents else {})

    tool_calls = []
    for idx in indices:
        tool_block = tool_blocks.get(idx)
        if not tool_block:
            continue
        tool_input = tool_block.get("input")
        tool_args = {}
        if isinstance(tool_input, dict):
            # The input can already be parsed into a dict (#21830); json.loads would
            # raise TypeError, which escapes into the caller's stream iteration.
            tool_args = tool_input
        elif tool_input is not None:
            try:
                tool_args = json.loads(tool_input)
            except (json.JSONDecodeError, ValueError, TypeError):
                tool_args = {"input": tool_input}
        tool_call_info = ToolCall(
            name=tool_block.get("name", ""),
            tool_id=tool_block.get("toolUseId", ""),
            arguments=tool_args if tool_args else {},
            type="toolUse",
        )
        tool_calls.append(tool_call_info)

    if tool_calls:
        message_output["tool_calls"] = tool_calls

    return message_output


_punc_regex = re.compile(r"[\w']+|[.,!?;~@#$%^&*()+/-]")


def _compute_prompt_tokens(prompts: Any = None, messages: Any = None) -> int:
    """Compute token span metrics on streamed chat/completion requests.
    Only required if token usage is not provided in the streamed response.
    """
    num_prompt_tokens = 0
    if messages:
        for m in messages:
            prompt_tokens = _est_tokens(m.get("content", ""))
            num_prompt_tokens += prompt_tokens
    elif prompts:
        if isinstance(prompts, str) or isinstance(prompts, list) and isinstance(prompts[0], int):
            prompts = [prompts]
        for prompt in prompts:
            prompt_tokens = _est_tokens(prompt)
            num_prompt_tokens += prompt_tokens
    return num_prompt_tokens


def _compute_completion_tokens(completions_or_messages: Any) -> int:
    """Compute/Estimate the completion token count from the streamed response."""
    num_completion_tokens = 0
    for choice in completions_or_messages:
        content = choice.get("content", "") or choice.get("text", "")
        completion_tokens = _est_tokens(content)
        num_completion_tokens += completion_tokens
    return num_completion_tokens


def _est_tokens(prompt: Union[str, list[Any]]) -> int:
    """
    Provide a very rough estimate of the number of tokens in a string prompt.
    Note that if the prompt is passed in as a token array (list of ints), the token count
    is just the length of the token array.
    Assumes 1) English text, 2) 1 token ~= 4 chars, and 3) 1 token ~= ¾ words
    """
    if not prompt:
        return 0
    est_tokens = 0
    if isinstance(prompt, str):
        est1 = len(prompt) / 4
        est2 = len(_punc_regex.findall(prompt)) * 0.75
        return round((1.5 * est1 + 0.5 * est2) / 2)
    elif isinstance(prompt, list) and isinstance(prompt[0], int):
        return len(prompt)
    return est_tokens


def extract_instance_metadata_from_stack(
    instance: Any,
    internal_variable_names: Optional[list[str]] = None,
    default_variable_name: Optional[str] = None,
    default_module_name: Optional[str] = None,
    frame_start_offset: int = 2,
    frame_search_depth: int = 6,
) -> tuple[Optional[str], Optional[str]]:
    """
    Attempts to find the variable name and module name for an instance by inspecting the call stack.

    Args:
        instance: The instance to find the variable name for
        internal_variable_names: list of variable names to skip (e.g., ["instance", "self", "step"])
        default_variable_name: Default name to use if variable name cannot be found
        default_module_name: Default module name to use if module cannot be determined
        frame_start_offset: How many frames to skip from the current frame
        frame_search_depth: Maximum number of frames to search through

    Returns:
        tuple of (variable_name, module_name)
    """
    try:
        if internal_variable_names is None:
            internal_variable_names = []
        variable_name = default_variable_name
        module_name = default_module_name

        # Start from the current frame and walk up the stack
        current_frame = inspect.currentframe()
        if current_frame is None:
            return variable_name, module_name

        # Skip the specified number of frames
        for _ in range(frame_start_offset):
            current_frame = current_frame.f_back
            if current_frame is None:
                return variable_name, module_name

        # Search through the specified depth
        for _ in range(frame_search_depth):
            if current_frame is None:
                break

            try:
                frame_info = inspect.getframeinfo(current_frame)

                for var_name, var_value in current_frame.f_locals.items():
                    if var_name.startswith("__") or inspect.ismodule(var_value) or var_name in internal_variable_names:
                        continue
                    if var_value is instance:
                        variable_name = var_name
                        module_name = inspect.getmodulename(frame_info.filename)
                        return variable_name, module_name

            except (ValueError, AttributeError, OSError, TypeError):
                current_frame = current_frame.f_back
                continue

            current_frame = current_frame.f_back

        return variable_name, module_name
    except Exception:
        logger.warning("Failed to extract prompt variable name")
        return default_variable_name, default_module_name
