import asyncio
from collections import deque
from collections.abc import AsyncGenerator
from collections.abc import Mapping
from contextvars import ContextVar
import json
import sys
from typing import TYPE_CHECKING
from typing import Any
from typing import Optional
from typing import Union
from urllib.parse import urlparse

import litellm
from litellm._logging import verbose_proxy_logger
from litellm.integrations.custom_guardrail import CustomGuardrail
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.common_utils.callback_utils import add_guardrail_to_applied_guardrails_header
from litellm.types.guardrails import GuardrailEventHooks
from litellm.types.llms.openai import AllMessageValues
from litellm.types.llms.openai import ChatCompletionUserMessage
from litellm.types.utils import CallTypes
from litellm.types.utils import CallTypesLiteral
from litellm.types.utils import Choices
from litellm.types.utils import LLMResponseTypes
from litellm.types.utils import ModelResponse
from litellm.types.utils import TextCompletionResponse


try:
    # The MCP gateway sends this exception to the client as a guardrail error. Old litellm versions do not have it.
    from litellm.exceptions import GuardrailRaisedException
except ImportError:
    GuardrailRaisedException = None

if TYPE_CHECKING:
    from litellm.caching.caching import DualCache

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import AIGuardClientError
from ddtrace.aiguard import ContentPart
from ddtrace.aiguard import Function
from ddtrace.aiguard import ImageURL
from ddtrace.aiguard import MCPServer
from ddtrace.aiguard import Message
from ddtrace.aiguard import Options
from ddtrace.aiguard import ToolCall
from ddtrace.aiguard import new_ai_guard_client
from ddtrace.aiguard._common import _get
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._context import _Claim
from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard._context import reset_aiguard_context_active
from ddtrace.aiguard._context import set_aiguard_context_active
from ddtrace.aiguard._types import MCPTransport
from ddtrace.aiguard.integrations._anthropic import _connector_mcp_servers
from ddtrace.aiguard.integrations._anthropic import _connector_payload
from ddtrace.aiguard.integrations._anthropic import _report_converter_error
from ddtrace.aiguard.integrations._anthropic import _safe_convert_messages
from ddtrace.aiguard.integrations._anthropic import _safe_convert_response
from ddtrace.aiguard.integrations._mcp import client_mcp_server
from ddtrace.aiguard.integrations._mcp import local_tool_call_id
from ddtrace.aiguard.integrations._mcp import mcp_servers_for_tool_call
from ddtrace.aiguard.integrations._openai_chat import _convert_openai_response
from ddtrace.aiguard.integrations._openai_chat_streaming import reconstruct_openai_chat
from ddtrace.aiguard.integrations._openai_responses import _convert_openai_response_input
from ddtrace.aiguard.integrations._openai_responses import _convert_openai_response_output
from ddtrace.aiguard.integrations._openai_responses import _hosted_mcp_servers
from ddtrace.aiguard.integrations._openai_responses import _mcp_servers_payload
from ddtrace.internal.packages import get_version_for_package
from ddtrace.internal.settings.aiguard import aiguard_config
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.openai import openai_construct_completion_from_streamed_chunks
from ddtrace.internal.utils.version import parse_version
from ddtrace.internal.wrapping import is_wrapped_with
from ddtrace.internal.wrapping import wrap


GUARDRAIL_NAME = "datadog_ai_guard"

# The post-call hooks evaluate the chat and text completion answers of every route and response mode.
_CHAT_CALL_TYPES = frozenset({"completion", "acompletion", "text_completion", "atext_completion"})
# They evaluate these answers on the create routes. For streams, they cover Anthropic connector requests.
_ROUTE_CALL_TYPES = frozenset({"responses", "aresponses", "anthropic_messages"})
# The hooks get these call types for a tool call of the MCP gateway. litellm 1.78 sends mcp_call.
_MCP_TOOL_CALL_TYPES = frozenset({"mcp_call", "call_mcp_tool"})
# The pre-call hook claims only the model calls that a post-call hook releases.
_MODEL_CALL_TYPES = _CHAT_CALL_TYPES | _ROUTE_CALL_TYPES
# The packages of the MCP gateway: the current one, then the one of older litellm versions.
_MCP_GATEWAY_PACKAGES = ("litellm.proxy.mcp_server", "litellm.proxy._experimental.mcp_server")
# From this litellm version, the hooks get the MCP server and the request context of a gateway tool call.
_MCP_HOOKS_VERSION = (1, 103, 0)
# From this litellm version, the gateway runs pre_call_tool_check for the tools of its local OpenAPI registry too.
# Only its deprecated legacy local fallback still skips it, and it is not evaluated.
_MCP_LOCAL_TOOLS_CHECKED_VERSION = (1, 84, 0)
_MCP_TRANSPORTS: dict[str, MCPTransport] = {
    "http": AI_GUARD.MCP_TRANSPORT_STREAMABLE_HTTP,
    "sse": AI_GUARD.MCP_TRANSPORT_SSE,
    "stdio": AI_GUARD.MCP_TRANSPORT_STDIO,
}

# This variable keeps the claim of the proxy request. The proxy runs the pre-call hook in the
# request task, and the model call and the stream get a copy of that context.
_REQUEST_CLAIM: ContextVar[Optional[_Claim]] = ContextVar("ai_guard_litellm_request_claim", default=None)
# This variable is True only while the streaming hook reads a chunk of the model stream. Some litellm versions
# run the post-call success hook on the full stream, in a task that they start during that read.
_READING_STREAM: ContextVar[bool] = ContextVar("ai_guard_litellm_reading_stream", default=False)


def _claim_request() -> None:
    """Make the provider listeners skip the model call of this proxy request."""
    if not is_aiguard_context_active():
        _REQUEST_CLAIM.set(set_aiguard_context_active())


def _release_request() -> None:
    reset_aiguard_context_active(_REQUEST_CLAIM.get())


def _call_type_from_route(data: dict[str, Any]) -> Optional[CallTypesLiteral]:
    """Get the call type from the proxy route of the request."""
    path = urlparse(str(_get(data.get("proxy_server_request"), "url") or "")).path.rstrip("/")
    if path.endswith("/v1/messages"):
        return "anthropic_messages"
    # Only the create route ends with /responses. Retrieve, cancel, input_items and compact add a suffix.
    if path.endswith("/responses"):
        return "aresponses"
    if path.endswith("/completions") and not path.endswith("/chat/completions"):
        return "text_completion"
    return None


def _text_blocks(content: Any) -> Any:
    """Copy an Anthropic content list with each string item as a text block."""
    if not isinstance(content, list):
        return content
    return [{"type": "text", "text": block} if isinstance(block, str) else block for block in content]


def _message_text_blocks(message: Any) -> Any:
    """Copy an Anthropic message with the string items of its content and tool_result lists as text blocks."""
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return message
    content = []
    for block in _text_blocks(message["content"]):
        if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            block = {**block, "content": _text_blocks(block["content"])}
        content.append(block)
    return {**message, "content": content}


def _proxy_connector_servers(data: dict[str, Any]) -> Optional[dict[str, MCPServer]]:
    # Read the Messages request field directly. The SDK's extra_body merge does not apply here.
    return _connector_mcp_servers({"mcp_servers": data.get("mcp_servers")})


def _has_connector_servers(data: dict[str, Any]) -> bool:
    servers = data.get("mcp_servers")
    return isinstance(servers, (list, tuple)) and bool(servers)


def _anthropic_stream_events(chunks: list[Any]) -> list[Any]:
    """Decode Anthropic SSE from the proxy, which can split or coalesce events across chunks."""
    if not isinstance(chunks[0], (bytes, str)):
        return chunks
    wire = b"".join(chunk.encode() if isinstance(chunk, str) else chunk for chunk in chunks)
    events = []
    data = []
    for line in wire.splitlines():
        if line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
        elif not line and data:
            payload = b"\n".join(data)
            if payload != b"[DONE]":
                events.append(json.loads(payload))
            data.clear()
    return events


def _answer_is_evaluated(data: dict[str, Any], call_type: Optional[str]) -> bool:
    """Return True if the post-call hooks evaluate the answer of this proxy request (read by the LiteLLM SDK hook)."""
    if call_type in _CHAT_CALL_TYPES:
        return True
    if call_type not in _ROUTE_CALL_TYPES:
        return False
    route = _call_type_from_route(data)
    if data.get("stream"):
        return route == "anthropic_messages" and _has_connector_servers(data)
    return route in ("aresponses", "anthropic_messages")


def _responses_text_parts(input_: Any) -> Any:
    """Copy a Responses input with each chat-style text part as an input_text part."""
    if not isinstance(input_, list):
        return input_
    items = []
    for item in input_:
        if isinstance(item, dict):
            for key in ("content", "output"):
                if isinstance(item.get(key), list):
                    parts = [
                        {**part, "type": "input_text"}
                        if isinstance(part, dict) and part.get("type") == "text"
                        else part
                        for part in item[key]
                    ]
                    item = {**item, key: parts}
        items.append(item)
    return items


async def _read_next(stream: Any) -> Any:
    """Read the next chunk of the model stream, with the read flag set during this read only."""
    token = _READING_STREAM.set(True)
    try:
        return await stream.__anext__()
    finally:
        _READING_STREAM.reset(token)


class DatadogAIGuardGuardrailException(Exception):
    def __init__(self, status_code: int, cause: AIGuardAbortError):
        super().__init__(f"Datadog AI Guard: request blocked '{cause.reason}'")
        # litellm sends the message attribute to the client. Without it, litellm adds a traceback to a streamed error.
        self.message = str(self)
        self.status_code = status_code
        self.action = cause.action
        self.reason = cause.reason
        self.tags = cause.tags
        self.sds = cause.sds
        self.__cause__ = cause


class DatadogAIGuardGuardrail(CustomGuardrail):  # type: ignore[misc]
    def __init__(
        self,
        block: Optional[bool] = None,
        **kwargs: Any,
    ):
        """
        Initialize the DatadogAIGuardGuardrail class.

        Args:
            block: whether to enable blocking or not when an evaluation is not safe.
                   If None, delegates to the DD_AI_GUARD_BLOCK env var / default config.
        """
        self._block = block
        self._client = new_ai_guard_client()

        kwargs.setdefault("guardrail_name", GUARDRAIL_NAME)
        super().__init__(**kwargs)
        # Without the gateway check, the hooks evaluate the synthetic prompt of each gateway tool call.
        self._mcp_gateway_checked = aiguard_config._ai_guard_mcp_enabled and _wrap_mcp_gateway()

    @staticmethod
    def _convert_request_messages(messages: list[AllMessageValues]) -> list[Message]:
        result: list[Message] = []
        # FIFO queue: synthetic ids assigned to legacy function_call tool-calls,
        # consumed in order by the matching function-role response messages.
        pending_fc_ids: deque[str] = deque()
        fc_counter = 0

        for msg in messages:
            # SDK callers can send back message objects; anything else is not a message.
            if not isinstance(msg, Mapping) and not hasattr(msg, "role"):
                raise TypeError("not a chat message: %s" % type(msg).__name__)
            role = _get(msg, "role", "user")
            content = _get(msg, "content")

            api_msg = Message(role=role)
            if isinstance(content, list):
                content_parts: list[ContentPart] = []
                for part in content:
                    if isinstance(part, str):
                        content_parts.append(ContentPart(type="text", text=part))
                    elif isinstance(part, dict):
                        part_type = part.get("type", "")
                        if part_type == "text":
                            content_parts.append(ContentPart(type="text", text=part.get("text", "")))
                        elif part_type == "image_url":
                            image_url = part.get("image_url") or {}
                            url = image_url.get("url", "") if isinstance(image_url, dict) else str(image_url)
                            content_parts.append(ContentPart(type="image_url", image_url=ImageURL(url=url)))
                if content_parts:
                    api_msg["content"] = content_parts
            elif content is not None:
                api_msg["content"] = content if isinstance(content, str) else str(content)

            if role == "tool":
                tool_call_id = _get(msg, "tool_call_id")
                if tool_call_id:
                    api_msg["tool_call_id"] = str(tool_call_id)
            elif role == "function":
                # Legacy function response: correlate with the earliest pending
                # function_call by popping the synthetic id from the queue.
                api_msg["role"] = "tool"
                api_msg["tool_call_id"] = pending_fc_ids.popleft() if pending_fc_ids else ""
            elif role == "assistant":
                api_tool_calls = []
                tool_calls = _get(msg, "tool_calls")
                if tool_calls and isinstance(tool_calls, list):
                    for tc in tool_calls:
                        # SDK calls can send back the tool call objects of an earlier answer.
                        if not isinstance(tc, Mapping) and not hasattr(tc, "function"):
                            continue
                        function_info = _get(tc, "function") or {}
                        api_tool_calls.append(
                            ToolCall(
                                id=_get(tc, "id") or "",
                                function=Function(
                                    name=_get(function_info, "name") or "",
                                    arguments=_get(function_info, "arguments") or "{}",
                                ),
                            )
                        )
                function_call = _get(msg, "function_call")
                if function_call and (isinstance(function_call, Mapping) or hasattr(function_call, "name")):
                    synthetic_id = f"fc_{fc_counter}"
                    fc_counter += 1
                    pending_fc_ids.append(synthetic_id)
                    api_tool_calls.append(
                        ToolCall(
                            id=synthetic_id,
                            function=Function(
                                name=_get(function_call, "name") or "",
                                arguments=_get(function_call, "arguments") or "{}",
                            ),
                        )
                    )
                if api_tool_calls:
                    api_msg["tool_calls"] = api_tool_calls

            result.append(api_msg)

        return result

    @staticmethod
    def _convert_response_messages(choices: list[Choices]) -> list[Message]:
        result: list[Message] = []

        for choice in choices:
            message = choice.message
            api_msg = Message(role="assistant")
            if message.content is not None:
                api_msg["content"] = message.content

            tool_calls = []
            if message.tool_calls:
                for tc in message.tool_calls:
                    tool_calls.append(
                        ToolCall(
                            id=tc.id,
                            function=Function(
                                name=tc.function.name or "",
                                arguments=tc.function.arguments or "{}",
                            ),
                        )
                    )
            if message.function_call:
                synthetic_id = f"fc_{id(message.function_call):x}"
                tool_calls.append(
                    ToolCall(
                        id=synthetic_id,
                        function=Function(
                            name=message.function_call.name or "",
                            arguments=message.function_call.arguments or "{}",
                        ),
                    )
                )

            if tool_calls:
                api_msg["tool_calls"] = tool_calls

            result.append(api_msg)

        return result

    @staticmethod
    def _convert_text_prompt(prompt: Any) -> list[AllMessageValues]:
        # Like litellm text_completion, this makes one user message for each prompt string.
        # Token ID lists have no text, so they give no message.
        if isinstance(prompt, str):
            return [ChatCompletionUserMessage(role="user", content=prompt)]
        if isinstance(prompt, list):
            return [ChatCompletionUserMessage(role="user", content=p) for p in prompt if isinstance(p, str)]
        return []

    @staticmethod
    def _convert_stream_messages(chunks: list[Any]) -> list[Message]:
        if not chunks or not isinstance(chunks[0], TextCompletionResponse):
            return _convert_openai_response(reconstruct_openai_chat(chunks))
        choices_by_index: dict[int, list[Any]] = {}
        for chunk in chunks:
            for choice in getattr(chunk, "choices", None) or []:
                choices_by_index.setdefault(getattr(choice, "index", 0) or 0, []).append(choice)
        return [
            Message(role="assistant", content=openai_construct_completion_from_streamed_chunks(choices)["text"])
            for choices in choices_by_index.values()
        ]

    def _resolve_block(self, dynamic_params: dict[str, Any]) -> bool:
        # Blocking is a trusted server-side policy (litellm config / DD_AI_GUARD_BLOCK).
        # Request-body dynamic params may only strengthen it (monitor -> block), never weaken
        # it, so a proxy caller cannot disable enforcement on its own request.
        server_block = aiguard_config._ai_guard_block if self._block is None else bool(self._block)
        raw = dynamic_params.get("block")
        if raw is None:
            return server_block
        # intentionally fail-secure — only the literal "false" is treated as
        # "don't add block"; any other value errs toward blocking. The `or server_block`
        # below means dynamic params can never weaken server policy regardless.
        dynamic_block = raw if isinstance(raw, bool) else str(raw).lower() != "false"
        return server_block or dynamic_block

    async def _run_ai_guard_check(
        self,
        messages: list[Message],
        dynamic_params: dict[str, Any],
        can_block: bool = True,
        mcp_servers: Optional[list[MCPServer]] = None,
    ) -> bool:
        """Return True when AI Guard completed the evaluation, also for a DENY in monitor mode.

        With can_block False, the evaluation reports the verdict and never blocks.
        """
        try:
            verbose_proxy_logger.debug("Datadog AI Guard: Making request to endpoint")
            block = can_block and self._resolve_block(dynamic_params)
            response = await asyncio.to_thread(
                self._client.evaluate,
                messages,
                Options(block=block),
                source=AI_GUARD.SOURCE_AUTO,
                integration=AI_GUARD.INTEGRATION_LITELLM,
                mcp_servers=mcp_servers,
            )
            if response["action"] in ("DENY", "ABORT"):
                verbose_proxy_logger.debug(
                    "Datadog AI Guard: monitor mode - violation detected but allowing request. "
                    "action=%s, reason=%s, tags=%s",
                    response["action"],
                    response["reason"],
                    response["tags"],
                )
            return True
        except AIGuardAbortError as e:
            raise DatadogAIGuardGuardrailException(403, e)
        except AIGuardClientError:
            verbose_proxy_logger.error("Datadog AI Guard: Error calling AI Guard service", exc_info=True)
            return False

    async def _check_mcp_tool_call(
        self, messages: list[Message], mcp_servers: Optional[list[MCPServer]], dynamic_params: dict[str, Any]
    ) -> None:
        try:
            await self._run_ai_guard_check(messages, dynamic_params, mcp_servers=mcp_servers)
        except DatadogAIGuardGuardrailException as e:
            if GuardrailRaisedException is None:
                raise
            # The gateway sends a guardrail exception to the client as a guardrail error, also on the REST route.
            raise GuardrailRaisedException(guardrail_name=self.guardrail_name, message=e.message) from e
        except Exception:
            # Only a blocking verdict stops the tool call: any other error lets it run.
            verbose_proxy_logger.debug("Datadog AI Guard: cannot evaluate the MCP tool call", exc_info=True)

    def _runs_in_mcp_gateway(self) -> bool:
        """Return True if _check_gateway_tool_call evaluates the gateway tool calls for this guardrail.

        Without the hook data of the call, only a default_on guardrail with the pre_mcp_call mode runs there.
        """
        if not self._mcp_gateway_checked or not aiguard_config._ai_guard_mcp_enabled:
            return False
        return self.should_run_guardrail(data={}, event_type=GuardrailEventHooks.pre_mcp_call) is True

    def _checked_by_mcp_gateway(self, call_type: Any) -> bool:
        """Return True for a tool call of the MCP gateway, which _check_gateway_tool_call evaluates with its MCP server.

        The hook data of these litellm versions has no MCP server. The other guardrails evaluate the call in the hooks.
        """
        return call_type in _MCP_TOOL_CALL_TYPES and self._runs_in_mcp_gateway()

    def _should_run(self, data: dict[str, Any], event_type: GuardrailEventHooks, mcp_mode: str, call_type: Any) -> bool:
        """Return True if the hook runs: litellm selects a guardrail by its MCP mode for an MCP gateway tool call."""
        if self.should_run_guardrail(data=data, event_type=event_type):
            return True
        if not aiguard_config._ai_guard_mcp_enabled or call_type not in _MCP_TOOL_CALL_TYPES:
            return False
        mcp_event_type = getattr(GuardrailEventHooks, mcp_mode, None)
        return mcp_event_type is not None and self.should_run_guardrail(data=data, event_type=mcp_event_type)

    async def _on_request(
        self, data: dict[str, Any], call_type: CallTypesLiteral
    ) -> Optional[Union[Exception, str, dict[str, Any]]]:
        dynamic_params = self.get_guardrail_dynamic_request_body_params(request_data=data)

        if call_type in _MCP_TOOL_CALL_TYPES and data.get("mcp_tool_name") and aiguard_config._ai_guard_mcp_enabled:
            # A tool call of the MCP gateway: litellm selected this guardrail with the request context of the call.
            try:
                tool_messages, gateway_servers = _hook_tool_call(data)
            except Exception:
                verbose_proxy_logger.debug("Datadog AI Guard: cannot read the MCP tool call", exc_info=True)
            else:
                await self._check_mcp_tool_call(tool_messages, gateway_servers, dynamic_params)
                add_guardrail_to_applied_guardrails_header(request_data=data, guardrail_name=self.guardrail_name)
                return data

        if call_type is None:
            # Some litellm versions send no call type to the during_call hook of the text completion
            # and messages routes.
            call_type = _call_type_from_route(data)
        try:
            # The proxy also sends call types that are not CallTypes values, for example "embeddings".
            request_call_type = CallTypes(call_type)
        except ValueError:
            verbose_proxy_logger.debug("Datadog AI Guard: not running guardrail. Unknown call type %s", call_type)
            return data
        mcp_servers = None
        if request_call_type == CallTypes.anthropic_messages:
            # litellm returns the Anthropic messages unconverted here, and the system prompt is a separate field.
            mcp_servers = _proxy_connector_servers(data)
            messages = self._anthropic_prompt(data, mcp_servers)
        else:
            messages = None
            if request_call_type in (CallTypes.responses, CallTypes.aresponses):
                # litellm drops the variables of a saved prompt, but the provider gets them.
                messages = self._responses_prompt(data)
            if not messages:
                request_messages = self.get_guardrails_messages_for_call_type(call_type=request_call_type, data=data)
                if not request_messages and call_type in ("text_completion", "atext_completion"):
                    request_messages = self._convert_text_prompt(data.get("prompt"))
                messages = self._chat_prompt(request_messages) if request_messages else None
        if not messages:
            verbose_proxy_logger.debug("Datadog AI Guard: not running guardrail. No messages found in request")
            return data

        mcp_payload = _connector_payload(messages, mcp_servers)
        await self._run_ai_guard_check(messages, dynamic_params, mcp_servers=mcp_payload)

        # Some litellm versions record the applied guardrail only in a metadata dict that is not empty.
        if not data.get("metadata"):
            data["metadata"] = {"applied_guardrails": []}
        add_guardrail_to_applied_guardrails_header(request_data=data, guardrail_name=self.guardrail_name)
        return data

    async def _on_response(self, data: dict[str, Any], response: LLMResponseTypes) -> Any:
        response_messages: list[Message] = []
        mcp_servers: Optional[dict[str, MCPServer]] = None
        route = _call_type_from_route(data)

        if isinstance(response, ModelResponse) and response.choices:
            converted_messages = self._convert_response_messages(list(response.choices))
            response_messages.extend(converted_messages)
        elif isinstance(response, TextCompletionResponse) and response.choices:
            response_messages.extend(Message(role="assistant", content=c.text or "") for c in response.choices)
        elif route == "aresponses":
            try:
                tools = data.get("tools")
                if not isinstance(tools, (list, tuple)):
                    # A saved prompt resolves its tools server-side; the response echoes them.
                    tools = _get(response, "tools")
                mcp_servers = _hosted_mcp_servers(tools)
            except Exception:
                # As in the OpenAI listener, a tools declaration that cannot be read only drops the MCP metadata.
                verbose_proxy_logger.debug("Datadog AI Guard: cannot read the hosted MCP servers", exc_info=True)
            try:
                response_messages = _convert_openai_response_output(response, mcp_servers)
            except Exception:
                verbose_proxy_logger.debug("Datadog AI Guard: cannot convert the Responses answer", exc_info=True)
        elif route == "anthropic_messages":
            mcp_servers = _proxy_connector_servers(data)
            response_messages = _safe_convert_response(response, mcp_servers) or []

        return await self._evaluate_response(data, response_messages, mcp_servers=mcp_servers)

    async def _on_stream_response(
        self, data: dict[str, Any], chunks: list[Any], can_block: bool = True, anthropic_connector: bool = False
    ) -> None:
        mcp_servers = None
        try:
            if anthropic_connector:
                # Load the stream reconstruction code only for users of this stream path.
                from ddtrace.aiguard.integrations._anthropic_streaming import reconstruct_anthropic

                mcp_servers = _proxy_connector_servers(data)
                response = reconstruct_anthropic(_anthropic_stream_events(chunks))
                response_messages = _safe_convert_response(response, mcp_servers) or []
            else:
                response_messages = self._convert_stream_messages(chunks)
        except Exception:
            # A rebuild error must not stop the stream, so this fails open.
            verbose_proxy_logger.debug("Datadog AI Guard: cannot rebuild the streamed response", exc_info=True)
            return
        await self._evaluate_response(data, response_messages, can_block, mcp_servers)

    async def _evaluate_response(
        self,
        data: dict[str, Any],
        response_messages: list[Message],
        can_block: bool = True,
        mcp_servers: Optional[dict[str, MCPServer]] = None,
    ) -> None:
        if not response_messages:
            verbose_proxy_logger.debug("Datadog AI Guard: not running guardrail. No messages found in response")
            return None

        dynamic_params = self.get_guardrail_dynamic_request_body_params(request_data=data)
        route = _call_type_from_route(data)
        if route == "anthropic_messages" and mcp_servers is None:
            mcp_servers = _proxy_connector_servers(data)
        messages = self._prompt_messages(data, mcp_servers, route)
        if messages is None:
            verbose_proxy_logger.debug("Datadog AI Guard: not running guardrail. Cannot convert the request")
            return None
        messages.extend(response_messages)
        if route == "anthropic_messages":
            mcp_payload = _connector_payload(messages, mcp_servers)
        else:
            mcp_payload = _mcp_servers_payload(messages, mcp_servers)
        if mcp_payload:
            await self._run_ai_guard_check(messages, dynamic_params, can_block, mcp_servers=mcp_payload)
        else:
            await self._run_ai_guard_check(messages, dynamic_params, can_block)

        add_guardrail_to_applied_guardrails_header(request_data=data, guardrail_name=self.guardrail_name)

        return None

    def _prompt_messages(
        self, data: dict[str, Any], mcp_servers: Optional[dict[str, MCPServer]], route: Optional[CallTypesLiteral]
    ) -> Optional[list[Message]]:
        """Convert the prompt from the request body for the route of the request, or None if the conversion fails.

        The client controls the request metadata, so the prompt never comes from there.
        """
        if route == "anthropic_messages":
            return self._anthropic_prompt(data, mcp_servers)
        if route == "aresponses":
            return self._responses_prompt(data, mcp_servers)
        return self._chat_prompt(data.get("messages") or self._convert_text_prompt(data.get("prompt")))

    def _chat_prompt(self, messages: Any) -> Optional[list[Message]]:
        """Convert chat messages, or return None if any of them cannot be read: no part of them is evaluated."""
        try:
            return self._convert_request_messages(messages)
        except Exception as e:
            verbose_proxy_logger.debug("Datadog AI Guard: cannot convert the chat request", exc_info=True)
            _report_converter_error("AI Guard litellm: chat request not evaluated, cannot convert it", e)
            return None

    def _responses_prompt(
        self, data: dict[str, Any], mcp_servers: Optional[dict[str, MCPServer]] = None
    ) -> Optional[list[Message]]:
        """Convert the instructions, input and prompt variables of a Responses request, or None if it fails."""
        try:
            # litellm also accepts chat-style text parts and sends them to the model.
            input_ = _responses_text_parts(data.get("input"))
            return _convert_openai_response_input(
                data.get("instructions"), input_, prompt=data.get("prompt"), mcp_servers=mcp_servers
            )
        except Exception:
            verbose_proxy_logger.debug("Datadog AI Guard: cannot convert the Responses request", exc_info=True)
            return None

    def _anthropic_prompt(
        self, data: dict[str, Any], mcp_servers: Optional[dict[str, MCPServer]]
    ) -> Optional[list[Message]]:
        """Return the AI Guard messages of a Messages request.

        If the Anthropic converter cannot read the body, return the chat conversion of the messages, or None.
        """
        messages = data.get("messages")
        if isinstance(messages, list):
            # The Anthropic converter skips string items, but litellm can send them to the model as text.
            messages = [_message_text_blocks(message) for message in messages]
        converted = _safe_convert_messages(_text_blocks(data.get("system")), messages, mcp_servers)
        if converted is not None:
            return converted
        # The Anthropic converter cannot read this body. The chat conversion still checks the text of its messages,
        # but it misses the system prompt and the tool, image, document and thinking blocks.
        try:
            return self._convert_request_messages(data.get("messages") or [])
        except Exception:
            verbose_proxy_logger.debug("Datadog AI Guard: cannot convert the Messages request", exc_info=True)
            return None

    async def async_pre_call_hook(
        self, user_api_key_dict: UserAPIKeyAuth, cache: "DualCache", data: dict[str, Any], call_type: CallTypesLiteral
    ) -> Optional[Union[Exception, str, dict[str, Any]]]:
        verbose_proxy_logger.debug("Datadog AI Guard: Pre-Call Hook for call_type: %s", call_type)
        if self._checked_by_mcp_gateway(call_type):
            return data
        event_type: GuardrailEventHooks = GuardrailEventHooks.pre_call
        if not self._should_run(data, event_type, "pre_mcp_call", call_type):
            return data
        # The provider listeners skip a checked proxy request. Claim it only when a post-call hook releases it;
        # otherwise the LiteLLM integration claims the model call.
        claimed = (
            bool(data.get("proxy_server_request"))
            and call_type in _MODEL_CALL_TYPES
            and not is_aiguard_context_active()
            and self.should_run_guardrail(data=data, event_type=GuardrailEventHooks.post_call) is True
        )
        if claimed:
            _claim_request()
        try:
            return await self._on_request(data, call_type)
        except BaseException:
            # No model call runs after a blocked or failed check.
            if claimed:
                _release_request()
            raise

    async def async_moderation_hook(
        self, data: dict[str, Any], user_api_key_dict: UserAPIKeyAuth, call_type: CallTypesLiteral
    ) -> Any:
        verbose_proxy_logger.debug("Datadog AI Guard: Moderation Hook for call_type: %s", call_type)
        if self._checked_by_mcp_gateway(call_type):
            return data
        event_type: GuardrailEventHooks = GuardrailEventHooks.during_call
        if not self._should_run(data, event_type, "during_mcp_call", call_type):
            return data
        return await self._on_request(data, call_type)

    async def async_post_call_success_hook(
        self, data: dict[str, Any], user_api_key_dict: UserAPIKeyAuth, response: LLMResponseTypes
    ) -> Any:
        verbose_proxy_logger.debug("Datadog AI Guard: Post-Call Success Hook")
        try:
            event_type: GuardrailEventHooks = GuardrailEventHooks.post_call
            if not self.should_run_guardrail(data=data, event_type=event_type):
                # The proxy uses a return value that is not None as the new response.
                return None
            if _READING_STREAM.get():
                # The streaming hook reads the model stream now, and it evaluates this answer itself.
                return None
            return await self._on_response(data, response)
        finally:
            _release_request()

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict: UserAPIKeyAuth, response: Any, request_data: dict[str, Any]
    ) -> AsyncGenerator[Any, None]:
        """With stream analysis on, hold a supported streamed answer until AI Guard evaluates it.

        When it is off, evaluate the answer after the last chunk. Other streams pass through live.
        """
        verbose_proxy_logger.debug("Datadog AI Guard: Post-Call Streaming Iterator Hook")
        if not self.should_run_guardrail(data=request_data, event_type=GuardrailEventHooks.post_call):
            # The post_call mode does not apply to this request, so the stream passes through unchanged.
            async for chunk in response:
                yield chunk
            return
        # This first step runs in the request context. Keep the claim of this request, because the asyncio
        # finalizer can close this generator in the context of another request.
        claim = _REQUEST_CLAIM.get()
        try:
            stream = response.__aiter__()
            try:
                first = await _read_next(stream)
            except StopAsyncIteration:
                return
            # Chat and text completion chunks have choices. For Messages with an MCP connector, also read SSE.
            has_choices = isinstance(getattr(first, "choices", None), list)
            anthropic_connector = (
                not has_choices
                and _has_connector_servers(request_data)
                and _call_type_from_route(request_data) == "anthropic_messages"
            )
            if not has_choices and not anthropic_connector:
                yield first
                async for chunk in stream:
                    yield chunk
                return
            chunks = [first]
            if aiguard_config._ai_guard_analyze_stream_responses_enabled:
                while True:
                    try:
                        chunks.append(await _read_next(stream))
                    except StopAsyncIteration:
                        break
                # The model stream has ended. Release the claim now, also when the client never reads the replay.
                reset_aiguard_context_active(claim)
                await self._on_stream_response(request_data, chunks, anthropic_connector=anthropic_connector)
                for chunk in chunks:
                    yield chunk
                return
            yield first
            while True:
                try:
                    chunk = await _read_next(stream)
                except StopAsyncIteration:
                    break
                chunks.append(chunk)
                yield chunk
            reset_aiguard_context_active(claim)
            try:
                # The client already has all chunks, so this evaluation reports the verdict and cannot block.
                await self._on_stream_response(
                    request_data, chunks, can_block=False, anthropic_connector=anthropic_connector
                )
            except Exception:
                # An error here must not turn a delivered stream into an error event.
                verbose_proxy_logger.debug("Datadog AI Guard: cannot evaluate the streamed response", exc_info=True)
        finally:
            reset_aiguard_context_active(claim)

    async def async_post_call_failure_hook(
        self,
        request_data: dict[str, Any],
        original_exception: Exception,
        user_api_key_dict: UserAPIKeyAuth,
        traceback_str: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        # The proxy calls this hook for each failed request, also when the post_call mode does not apply.
        _release_request()


def _wrap_mcp_gateway() -> bool:
    """Evaluate each tool call of the proxy MCP gateway before the gateway sends tools/call to the MCP server.

    Return False outside the proxy, and from litellm 1.103.0: there the hooks get the MCP server and the request
    context of the call, and evaluate it.
    """
    if "litellm.proxy.proxy_server" not in sys.modules:
        # The SDK has no MCP gateway: do not import the proxy modules of the gateway.
        return False
    version = parse_version(get_version_for_package("litellm"))
    if not (0, 0, 0) < version < _MCP_HOOKS_VERSION:
        return False
    try:
        # The gateway of these versions is in this package, and it needs the mcp package.
        from litellm.proxy._experimental.mcp_server import mcp_server_manager
        from litellm.proxy._experimental.mcp_server import server

        functions = [(mcp_server_manager.MCPServerManager.pre_call_tool_check, _check_gateway_tool_call)]
        if version < _MCP_LOCAL_TOOLS_CHECKED_VERSION:
            functions.append((server._handle_local_mcp_tool, _check_local_tool_call))
        for function, wrapper in functions:
            if not is_wrapped_with(function, wrapper):
                wrap(function, wrapper)
    except Exception:
        verbose_proxy_logger.debug("Datadog AI Guard: cannot wrap the MCP gateway", exc_info=True)
        return False
    return True


async def _check_gateway_tool_call(f: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Run the litellm checks of a gateway tool call, then evaluate it for each Datadog guardrail of pre_mcp_call.

    The hook data of these litellm versions has no request context, so only the guardrails with default_on run here.
    The guardrails of a key, team or request evaluate the call in the hooks instead.
    """
    result = await f(*args, **kwargs)
    if not aiguard_config._ai_guard_mcp_enabled:
        return result
    try:
        manager = get_argument_value(args, kwargs, 0, "self")
        name = str(get_argument_value(args, kwargs, 1, "name"))
        arguments = get_argument_value(args, kwargs, 2, "arguments")
        # litellm 1.78 calls this parameter server_name_from_prefix.
        server_name = get_argument_value(args, kwargs, 3, "server_name")
        proxy_logging_obj = get_argument_value(args, kwargs, 5, "proxy_logging_obj")
        server = get_argument_value(args, kwargs, 6, "server")
    except ArgumentError:
        verbose_proxy_logger.debug("Datadog AI Guard: cannot read the MCP tool call", exc_info=True)
        return result
    # Like litellm, run no guardrail without a logging object.
    guardrails = _gateway_guardrails() if proxy_logging_obj is not None else []
    if not guardrails:
        return result
    if isinstance(result, dict) and "arguments" in result:
        # A guardrail changed the arguments, and the gateway sends the changed arguments.
        arguments = result["arguments"]
    try:
        messages, mcp_servers = _gateway_tool_call(manager, name, arguments, server_name, server)
    except Exception:
        verbose_proxy_logger.debug("Datadog AI Guard: cannot read the MCP tool call", exc_info=True)
        return result
    for guardrail in guardrails:
        await guardrail._check_mcp_tool_call(messages, mcp_servers, {})
    return result


async def _check_local_tool_call(f: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Evaluate a tool call of the local OpenAPI registry for each Datadog guardrail of pre_mcp_call, before it runs.

    These tools have no MCP server: the gateway makes them from an OpenAPI spec and runs them itself.
    """
    guardrails = _gateway_guardrails() if aiguard_config._ai_guard_mcp_enabled else []
    if guardrails:
        try:
            name = args[0] if args else kwargs["name"]
            messages = None
            # An unknown tool does not run: keep the not-found error of litellm and send nothing to AI Guard.
            if f.__globals__["global_mcp_tool_registry"].get_tool(name) is not None:
                arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
                messages, _ = _gateway_tool_call(None, name, arguments, None, None)
        except Exception:
            verbose_proxy_logger.debug("Datadog AI Guard: cannot read the local MCP tool call", exc_info=True)
        else:
            if messages is not None:
                for guardrail in guardrails:
                    await guardrail._check_mcp_tool_call(messages, None, {})
    return await f(*args, **kwargs)


def _gateway_guardrails() -> list["DatadogAIGuardGuardrail"]:
    """Return the Datadog guardrails that the wraps of the gateway run."""
    return [
        callback
        for callback in litellm.callbacks
        if isinstance(callback, DatadogAIGuardGuardrail) and callback._runs_in_mcp_gateway()
    ]


def _hook_tool_call(data: dict[str, Any]) -> tuple[list[Message], Optional[list[MCPServer]]]:
    """Return the gateway tool call of the hook data, with the MCP server that the gateway registry has for it."""
    server_name = data.get("mcp_server_name")
    manager = None
    for package in _MCP_GATEWAY_PACKAGES:
        # The gateway runs this call, so its module is already loaded.
        manager = getattr(sys.modules.get(f"{package}.mcp_server_manager"), "global_mcp_server_manager", None)
        if manager is not None:
            break
    server = manager.get_mcp_server_by_name(server_name) if manager is not None and server_name else None
    # The gateway sends the arguments that an earlier guardrail of litellm put in modified_arguments.
    # Like litellm, empty modified arguments keep the original arguments.
    arguments = data.get("modified_arguments") or data.get("mcp_arguments")
    return _gateway_tool_call(manager, data["mcp_tool_name"], arguments, server_name, server)


def _gateway_tool_call(
    manager: Any, name: str, arguments: Any, server_name: Any, server: Any
) -> tuple[list[Message], Optional[list[MCPServer]]]:
    """Return a gateway tool call as an assistant message without conversation, and its MCP server if known."""
    tool_call = ToolCall(
        id=local_tool_call_id(),
        function=Function(
            name=_client_tool_name(manager, name, server_name), arguments=json.dumps(arguments or {}, default=str)
        ),
    )
    messages = [Message(role="assistant", tool_calls=[tool_call])]
    if server is None:
        return messages, None
    transport = getattr(server.transport, "value", server.transport)
    entry = client_mcp_server(
        _MCP_TRANSPORTS.get(transport, AI_GUARD.MCP_TRANSPORT_UNKNOWN),
        name=server.alias or server.server_name or server.name,
        url=server.url,
        command=server.command,
        args=server.args,
    )
    return messages, mcp_servers_for_tool_call(tool_call, entry, name) if entry is not None else None


def _client_tool_name(manager: Any, name: str, server_name: Any) -> str:
    """Return the tool name that the gateway lists: the server prefix and the tool name, or the name alone."""
    if not server_name:
        return name
    # litellm makes the prefix with the utils module of the package of the manager.
    utils = sys.modules.get(f"{type(manager).__module__.rpartition('.')[0]}.utils")
    normalize = getattr(utils, "normalize_server_name", str)
    return f"{normalize(server_name)}{getattr(utils, 'MCP_TOOL_PREFIX_SEPARATOR', '-')}{name}"
