from collections.abc import Generator
from typing import Any
from typing import Optional

from ddtrace.contrib.internal.botocore.constants import BEDROCK_AGENT_TRACES
from ddtrace.contrib.internal.botocore.constants import BEDROCK_CONVERSE_STREAM_CONSUMER
from ddtrace.contrib.internal.botocore.services.bedrock import get_cache_write_tokens_by_ttl
from ddtrace.ext import SpanTypes
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.llmobs._constants import CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import IMAGE_DETECTED_MARKER
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._constants import PROXY_REQUEST
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._integrations.bedrock_agents import DEFAULT_SPAN_DURATION_NS
from ddtrace.llmobs._integrations.bedrock_agents import _extract_trace_step_id
from ddtrace.llmobs._integrations.bedrock_agents import _extract_trace_type
from ddtrace.llmobs._integrations.bedrock_agents import _get_or_create_bedrock_trace_step_span
from ddtrace.llmobs._integrations.bedrock_agents import _max_finish_ns
from ddtrace.llmobs._integrations.bedrock_agents import translate_bedrock_trace
from ddtrace.llmobs._integrations.bedrock_utils import normalize_input_tokens
from ddtrace.llmobs._integrations.utils import anthropic_tool_call_from_block
from ddtrace.llmobs._integrations.utils import anthropic_tool_result_from_block
from ddtrace.llmobs._integrations.utils import format_anthropic_document_block
from ddtrace.llmobs._integrations.utils import get_final_message_converse_stream_message
from ddtrace.llmobs._integrations.utils import get_messages_from_anthropic_content
from ddtrace.llmobs._integrations.utils import get_messages_from_converse_content
from ddtrace.llmobs._integrations.utils import get_tool_definitions_from_anthropic_tools
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import ToolDefinition


log = get_logger(__name__)


class BedrockIntegration(BaseLLMIntegration):
    _integration_name = "bedrock"

    def _set_base_span_tags(self, span: _LLMObsSpan, **kwargs: Any) -> None:
        """Nothing to do: the botocore integration sets the Bedrock model tags."""

    def _llmobs_span_kind(self, operation_id: str, span: _LLMObsSpan, **kwargs: Any) -> Optional[str]:
        # operation="agent" is set only by the top-level Bedrock agent request.
        return "agent" if kwargs.get("operation") == "agent" else None

    def _on_request_span_started(
        self,
        span: _LLMObsSpan,
        instance: Any = None,
        operation: str = "",
        request_kwargs: Optional[dict[str, Any]] = None,
    ) -> None:
        # Only build the streamed output when it will be submitted, so APM-only streams buffer nothing.
        if operation == "ConverseStream" and span.span_type == SpanTypes.LLM:
            consumer = self._converse_output_stream_processor()
            next(consumer)
            span._set_ctx_item(BEDROCK_CONVERSE_STREAM_CONSUMER, consumer)

    def llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        # Embedding requests are traced, but carry no LLMObs data or APM shadow tags.
        if operation != "agent" and "embed" in (kwargs.get("model_name") or ""):
            return
        super().llmobs_set_tags(span, args, kwargs, response=response, operation=operation)

    def _llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        """Extract prompt/response attributes from a Bedrock runtime request.

        operation is oneof("Converse", "ConverseStream", "InvokeModel", "InvokeModelWithResponseStream"), or
        "agent" for Bedrock agents. For runtime requests, kwargs is the request the botocore integration records:
        {
            "model_id": str,
            "model_name": str,
            "model_provider": str,
            "request_params": {"prompt": str | list[dict],
                               "temperature": Optional[float],
                               "max_tokens": Optional[int]
                               "top_p": Optional[int]},
            "usage": Optional[dict],
            "stop_reason": Optional[str],
        }
        """
        if operation == "agent":
            self._llmobs_set_tags_agent(span, args, kwargs, response)
            return

        metadata = {}
        usage_metrics = {}

        span_kind = "workflow" if span._get_ctx_item(PROXY_REQUEST) else "llm"

        request_params = kwargs.get("request_params") or {}

        if kwargs.get("stop_reason"):
            metadata["stop_reason"] = kwargs["stop_reason"]
        if kwargs.get("usage"):
            usage_metrics = kwargs["usage"]

        normalize_input_tokens(usage_metrics)

        if "total_tokens" not in usage_metrics and (
            "input_tokens" in usage_metrics or "output_tokens" in usage_metrics
        ):
            usage_metrics["total_tokens"] = usage_metrics.get("input_tokens", 0) + usage_metrics.get("output_tokens", 0)

        if "temperature" in request_params and request_params.get("temperature") != "":
            metadata["temperature"] = float(request_params.get("temperature") or 0.0)
        if "max_tokens" in request_params and request_params.get("max_tokens") != "":
            metadata["max_tokens"] = int(request_params.get("max_tokens") or 0)

        prompt = request_params.get("prompt", "")

        is_converse = operation in ("Converse", "ConverseStream")
        # Converse wraps definitions in `toolConfig.tools[].toolSpec`; InvokeModel carries
        # the provider's own format, which for Anthropic models is `tools[]`.
        tool_definitions = (
            self._extract_tool_definitions(request_params.get("tool_config", {}))
            if is_converse
            else get_tool_definitions_from_anthropic_tools(request_params.get("tools", []))
        )
        input_messages = (
            self._extract_input_message_for_converse(prompt) if is_converse else self._extract_input_message(prompt)
        )

        output_messages: list[Message] = [Message(content="")]
        if response is not None:
            if operation == "Converse":
                output_messages = self._extract_output_message_for_converse(response)
            elif operation == "ConverseStream":
                """
                At this point, we signal to `_converse_output_stream_processor` that we're done with the stream
                and ready to get the final results. This causes `_converse_output_stream_processor` to break out of the
                while loop, do some final processing, and return the final results.
                """
                try:
                    response.send(None)
                except StopIteration as e:
                    output_messages, additional_metadata, streamed_usage_metrics = e.value
                finally:
                    response.close()

                metadata.update(additional_metadata)
                usage_metrics.update(streamed_usage_metrics)
            else:
                output_messages = self._extract_output_message(response)

        model_id = kwargs.get("model_id") or kwargs.get("model_name") or ""

        _annotate_llmobs_span_data(
            span,
            kind=span_kind,
            model_name=model_id,
            model_provider="amazon_bedrock",
            input_messages=input_messages,
            metadata=metadata,
            metrics=usage_metrics if span_kind != "workflow" else {},
            output_messages=output_messages,
            tags={LLMOBS_STRUCT.INTEGRATION: "bedrock"},
            tool_definitions=tool_definitions if tool_definitions else None,
        )

    def _set_apm_shadow_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        if operation == "agent":
            span_kind = "agent"
            usage_metrics: dict[str, Any] = {}
            model_id = None
        else:
            span_kind = "workflow" if span._get_ctx_item(PROXY_REQUEST) else "llm"
            usage_metrics = dict(kwargs.get("usage") or {})
            normalize_input_tokens(usage_metrics)
            if "total_tokens" not in usage_metrics and (
                "input_tokens" in usage_metrics or "output_tokens" in usage_metrics
            ):
                usage_metrics["total_tokens"] = usage_metrics.get("input_tokens", 0) + usage_metrics.get(
                    "output_tokens", 0
                )
            model_id = kwargs.get("model_id") or kwargs.get("model_name")
        self._apply_shadow_metrics(
            span,
            usage_metrics,
            span_kind,
            model_name=model_id,
            model_provider="bedrock",
        )

    def _llmobs_set_tags_agent(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Optional[Any]
    ) -> None:
        if not self.llmobs_enabled or not span:
            return
        try:
            self.translate_bedrock_traces(span._get_ctx_item(BEDROCK_AGENT_TRACES), span)
        except Exception:
            log.error("Error translating Bedrock traces", exc_info=True)
        input_args = get_argument_value(args, kwargs, 1, "inputArgs", optional=True) or {}
        input_value = input_args.get("inputText", "")
        agent_id = input_args.get("agentId", "")
        agent_alias_id = input_args.get("agentAliasId", "")
        session_id = input_args.get("sessionId", "")
        _annotate_llmobs_span_data(
            span,
            kind="agent",
            input_value=str(input_value),
            tags={LLMOBS_STRUCT.SESSION_ID: session_id, LLMOBS_STRUCT.INTEGRATION: "bedrock_agents"},
            metadata={"agent_id": agent_id, "agent_alias_id": agent_alias_id},
        )
        if not response:
            return
        _annotate_llmobs_span_data(span, output_value=str(response))

    def translate_bedrock_traces(self, traces: Any, root_span: _LLMObsSpan) -> None:
        """Translate bedrock agent traces to back-dated APM child spans of ``root_span``."""
        if not traces or not self.llmobs_enabled:
            return
        step_spans_by_step_id: dict[str, _LLMObsSpan] = {}
        # Holds a span whose output event hasn't arrived yet (e.g. modelInvocationInput waiting
        # for its matching modelInvocationOutput).
        pending_span_by_step_id: dict[str, _LLMObsSpan] = {}
        child_spans_by_step_id: dict[str, list[_LLMObsSpan]] = {}
        for trace in traces:
            trace_step_id = _extract_trace_step_id(trace)
            if trace_step_id is None:
                # Malformed AWS response: traceId is missing. Skip rather than key a step span on None.
                log.debug("Skipping Bedrock trace event with no traceId (type=%s)", _extract_trace_type(trace))
                continue
            step_span = _get_or_create_bedrock_trace_step_span(trace, trace_step_id, root_span, step_spans_by_step_id)
            pending_span = pending_span_by_step_id.pop(trace_step_id, None)
            translated_span, finished = translate_bedrock_trace(
                trace, root_span, step_span, pending_span, trace_step_id
            )
            if translated_span is not None:
                child_spans_by_step_id.setdefault(trace_step_id, []).append(translated_span)
                if not finished:
                    pending_span_by_step_id[trace_step_id] = translated_span
        # Safety-net: finish orphaned input spans (never got a matching output) at start+1ms, then size each step span.
        for step_id, step_span in step_spans_by_step_id.items():
            child_spans = child_spans_by_step_id.get(step_id, [])
            for child in child_spans:
                child.finish(finish_time=(child.start_ns + DEFAULT_SPAN_DURATION_NS) / 1e9)
            if child_spans:
                step_span.start_ns = min(step_span.start_ns, *(s.start_ns for s in child_spans))
                step_finish_ns = max(_max_finish_ns(s) for s in child_spans)
            else:
                step_finish_ns = step_span.start_ns + DEFAULT_SPAN_DURATION_NS
            step_span.finish(finish_time=step_finish_ns / 1e9)

    @staticmethod
    def _extract_input_message_for_converse(prompt: Any) -> list[Message]:
        """Extract input messages from the stored prompt for converse

        `prompt` is an array of `message` objects. Each `message` has a role and content field.

        The content field stores a list of `ContentBlock` objects.

        For more info, see bedrock converse request syntax:
        https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html#API_runtime_Converse_RequestSyntax
        """
        if not isinstance(prompt, list):
            log.warning("Bedrock input is not a list of messages or a string.")
            return [Message(content="")]
        input_messages: list[Message] = []
        for message in prompt:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", ""))
            content = message.get("content", None)
            if not content or not isinstance(content, list):
                continue
            input_messages += get_messages_from_converse_content(role, content)
        return input_messages

    @staticmethod
    def _extract_output_message_for_converse(response: dict[str, Any]) -> list[Message]:
        """Extract output messages from the stored prompt for converse

        `response` contains an `output` field that stores a nested `message` field.

        `message` has a `content` field that `ContentBlock` objects.

        For more info, see bedrock converse response syntax:
        https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html#API_runtime_Converse_ResponseSyntax
        """
        default_content: list[Message] = [Message(content="")]
        message = response.get("output", {}).get("message", {})
        if not message:
            return default_content
        role = message.get("role", "assistant")
        content = message.get("content", None)
        if not content or not isinstance(content, list):
            return default_content
        return get_messages_from_converse_content(role, content)

    @staticmethod
    def _converse_output_stream_processor() -> Generator[
        None,
        Optional[dict[str, Any]],
        tuple[list[Message], dict[str, str], dict[str, int]],
    ]:
        """
        Listens for output chunks from a converse streamed response and builds a
        list of output messages, usage metrics, and metadata.

        Converse stream response comes in chunks. The chunks we care about are:
        - a message start/stop event, or
        - a content block start/stop event (for tool calls only currently)
        - a content block delta event (for chunks of text in a message or tool call arg)
        - usage metric information

        For more info, see bedrock converse response stream response syntax:
        https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ConverseStream.html#API_runtime_ConverseStream_ResponseSyntax
        """
        usage_metrics: dict[str, int] = {}
        metadata: dict[str, str] = {}
        messages: list[Message] = []

        text_content_blocks: dict[int, str] = {}
        tool_content_blocks: dict[int, dict[str, Any]] = {}

        current_message: Optional[dict[str, Any]] = None

        chunk = yield

        while chunk is not None:
            if "metadata" in chunk and "usage" in chunk["metadata"]:
                usage = chunk["metadata"]["usage"]
                for token_type in ("input", "output", "total"):
                    if f"{token_type}Tokens" in usage:
                        usage_metrics[f"{token_type}_tokens"] = usage[f"{token_type}Tokens"]

                cache_read_tokens = usage.get("cacheReadInputTokenCount", None) or usage.get(
                    "cacheReadInputTokens", None
                )
                cache_write_tokens = usage.get("cacheWriteInputTokenCount", None) or usage.get(
                    "cacheWriteInputTokens", None
                )

                if cache_read_tokens is not None:
                    usage_metrics[CACHE_READ_INPUT_TOKENS_METRIC_KEY] = cache_read_tokens
                if cache_write_tokens is not None:
                    usage_metrics[CACHE_WRITE_INPUT_TOKENS_METRIC_KEY] = cache_write_tokens
                usage_metrics.update(get_cache_write_tokens_by_ttl(usage))

            if "messageStart" in chunk:
                message_data = chunk["messageStart"]
                current_message = {"role": message_data.get("role", "assistant"), "content_block_indicies": []}

            # always make sure we have a current message
            if current_message is None:
                current_message = {"role": "assistant", "content_block_indicies": []}

            if "contentBlockStart" in chunk:
                block_start = chunk["contentBlockStart"]
                index = block_start.get("contentBlockIndex")

                if index is not None:
                    current_message["content_block_indicies"].append(index)
                    if "start" in block_start and "toolUse" in block_start["start"]:
                        tool_content_blocks[index] = block_start["start"]["toolUse"]

            if "contentBlockDelta" in chunk:
                content_block_delta = chunk["contentBlockDelta"]
                index = content_block_delta.get("contentBlockIndex")

                if index is not None and "delta" in content_block_delta:
                    if index not in current_message.get("content_block_indicies", []):
                        current_message["content_block_indicies"].append(index)

                    delta_content = content_block_delta["delta"]
                    text_content_blocks[index] = text_content_blocks.get(index, "") + delta_content.get("text", "")

                    if delta_content.get("toolUse", {}).get("input"):
                        tool_content_blocks[index] = tool_content_blocks.get(index, {})
                        tool_content_blocks[index]["input"] = (
                            tool_content_blocks[index].get("input", "") + delta_content["toolUse"]["input"]
                        )

            if "messageStop" in chunk:
                messages.append(
                    get_final_message_converse_stream_message(current_message, text_content_blocks, tool_content_blocks)
                )
                current_message = None

            chunk = yield

        # Handle the case where we didn't receive an explicit message stop event
        if current_message is not None and current_message.get("content_block_indicies"):
            messages.append(
                get_final_message_converse_stream_message(current_message, text_content_blocks, tool_content_blocks)
            )

        if not messages:
            messages.append(Message(content="", role="assistant"))

        normalize_input_tokens(usage_metrics)
        return messages, metadata, usage_metrics

    @staticmethod
    def _extract_input_message(prompt: Any) -> list[Message]:
        """Extract input messages from the stored prompt.
        Anthropic allows for messages and multiple texts in a message, which requires some special casing.
        """
        if isinstance(prompt, str):
            return [Message(content=prompt)]
        if not isinstance(prompt, list):
            log.warning("Bedrock input is not a list of messages or a string.")
            return [Message(content="")]
        input_messages: list[Message] = []
        for p in prompt:
            content = p.get("content", "")
            if isinstance(content, list) and isinstance(content[0], dict):
                role = str(p.get("role", ""))
                for entry in content:
                    entry_type = entry.get("type", "") or ""
                    if entry_type == "text":
                        input_messages.append(Message(content=entry.get("text", ""), role=role))
                    elif entry_type == "image":
                        # Store a placeholder for potentially enormous binary image data.
                        input_messages.append(Message(content=IMAGE_DETECTED_MARKER, role=role))
                    elif entry_type == "thinking":
                        input_messages.append(Message(content=str(entry.get("thinking", "")), role="reasoning"))
                    elif entry_type == "document":
                        input_messages.append(Message(content=format_anthropic_document_block(entry), role=role))
                    elif "tool_use" in entry_type:
                        input_messages.append(
                            Message(
                                content=str(entry.get("text", "") or ""),
                                role=role,
                                tool_calls=[anthropic_tool_call_from_block(entry)],
                            )
                        )
                    elif "tool_result" in entry_type:
                        input_messages.append(
                            Message(
                                content="",
                                role=role,
                                tool_results=[anthropic_tool_result_from_block(entry)],
                            )
                        )
                    else:
                        # Unrecognized block types are stringified rather than dropped, so a
                        # provider adding a new one degrades visibly instead of silently.
                        input_messages.append(Message(content=str(entry), role=role))
            else:
                input_messages.append(Message(content=str(content), role=str(p.get("role", ""))))
        return input_messages

    @staticmethod
    def _extract_output_message(response: Any) -> list[Message]:
        """Extract output messages from the stored response.

        Most Bedrock providers return plain text. Anthropic models return an
        Anthropic Messages API `content` field: a list of tagged content blocks
        (`text`, `thinking`, `tool_use`, ...), which is handed to the shared
        Anthropic extractor so InvokeModel captures the same data the Anthropic
        SDK and Converse integrations do.
        """
        resp_text = response.get("text", "")
        if isinstance(resp_text, str):
            return [Message(content=resp_text)]
        if resp_text and isinstance(resp_text, list):
            if isinstance(resp_text[0], str):
                return [Message(content=str(content)) for content in resp_text]
            if isinstance(resp_text[0], dict):
                return get_messages_from_anthropic_content("assistant", resp_text)
        return []

    def _get_base_url(self, **kwargs: Any) -> Optional[str]:
        instance = kwargs.get("instance")
        endpoint = getattr(instance, "_endpoint", None)
        endpoint_host = getattr(endpoint, "host", None) if endpoint else None
        return str(endpoint_host) if endpoint_host else None

    def _extract_tool_definitions(self, tool_config: dict[str, Any]) -> list[ToolDefinition]:
        """Extract tool definitions from the stored tool config."""
        tools = _get_attr(tool_config, "tools", [])
        tool_definitions = []
        for tool in tools:
            tool_spec = _get_attr(tool, "toolSpec", {})
            tool_definition_info = ToolDefinition(
                name=str(_get_attr(tool_spec, "name", "")),
                description=str(_get_attr(tool_spec, "description", "")),
                schema=_get_attr(tool_spec, "inputSchema", {}),
            )
            tool_definitions.append(tool_definition_info)
        return tool_definitions
