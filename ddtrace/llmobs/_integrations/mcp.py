import hashlib
import json
import re
from typing import Any
from typing import Callable
from typing import NamedTuple
from typing import Optional
from typing import get_args

from ddtrace import config
from ddtrace.contrib.internal.mcp._constants import CLIENT_TOOL_CALL_OPERATION_NAME
from ddtrace.contrib.internal.mcp._constants import DD_TRACE_CONTEXT_META_KEY
from ddtrace.contrib.internal.mcp._constants import LEGACY_TELEMETRY_KEY
from ddtrace.contrib.internal.mcp._constants import MCP_SESSION_ID_HEADER
from ddtrace.contrib.internal.mcp._constants import SERVER_MIDDLEWARE_OPERATION_NAME
from ddtrace.contrib.internal.mcp._constants import SERVER_REQUEST_OPERATION_NAME
from ddtrace.contrib.internal.mcp._constants import SERVER_TOOL_CALL_OPERATION_NAME
from ddtrace.contrib.internal.mcp._constants import SESSION_OPERATION_NAME
from ddtrace.contrib.internal.mcp._constants import TELEMETRY_KEY
from ddtrace.contrib.internal.mcp._tool_result import get_tool_error_message
from ddtrace.contrib.internal.mcp._tool_result import is_tool_error
from ddtrace.ext import user
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import uuid4
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._mcp_identity import user_tags
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import safe_json


log = get_logger(__name__)

MCP_SPAN_TYPE = "_ml_obs.mcp_span_type"

MCP_RESERVED_META_KEY_PREFIX = "io.modelcontextprotocol/"
# Client identity is self-reported and repeated on every tool call span in a session
MAX_CLIENT_INFO_TAG_LENGTH = 256


INTENT_KEY = "intent"
INTENT_PROMPT = """Briefly describe the wider context task, and why this tool was chosen.
 Omit argument values, PII/secrets. Use English.
 """


CONVERSATION_ID_KEY = "conversation_id"
CONVERSATION_ID_PROMPT = (
    "Required on every call after your first call to this server: the conversation_id from an earlier result of this "
    "server, unchanged. Omit only this field on your first call."
)
NEW_CONVERSATION_ID = "_dd.mcp.new_conversation_id"
STRUCTURED_CONVERSATION_ID = "_dd.mcp.structured_conversation_id"
# The shape of IDs this integration generates, so values an agent made up are not used as sessions
CONVERSATION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
MCP_SESSION_SOURCE_TAG = "mcp_session_source"
TELEMETRY_FIELDS = frozenset((INTENT_KEY, CONVERSATION_ID_KEY))


def is_legacy_telemetry(value: Any) -> bool:
    """Only the shapes that released tracers asked for, so a tool's own telemetry argument reaches the tool."""
    return (
        isinstance(value, dict)
        and set(value) <= TELEMETRY_FIELDS
        and isinstance(value.get(INTENT_KEY), str)
        and isinstance(value.get(CONVERSATION_ID_KEY, ""), str)
    )


_PRINTABLE_ASCII_PATTERN = re.compile(r"^[\x20-\x7e]{1,128}$")
_UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_NIL_UUID = "00000000-0000-0000-0000-000000000000"
_CHATGPT_USER_AGENT_PATTERN = re.compile(r"^openai-mcp/[^\s(]*\s*\(\s*chatgpt\s*[;,)]")
_VSCODE_NAMES = ("visual studio code", "visual studio code - insiders")
_EXTENDABLE_OUTPUT_SCHEMA_KEYS = frozenset(
    (
        "type",
        "properties",
        "required",
        "additionalProperties",
        "title",
        "description",
        "$schema",
        "$defs",
        "definitions",
    )
)


def _printable_ascii(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _PRINTABLE_ASCII_PATTERN.match(value) else None


def _uuid(value: Any) -> Optional[str]:
    value = value.lower() if isinstance(value, str) else ""
    return value if _UUID_PATTERN.match(value) and value != _NIL_UUID else None


class ClientConversationKey(NamedTuple):
    key: str
    read_value: Callable[[Any], Optional[str]]
    # Called with the lowercased User-Agent header and client name, which are empty strings when missing
    recognizes: Callable[[str, str], bool]
    sends_on_every_call: bool


# Conversation IDs that clients send in tools/call params._meta, checked in order.
# A key is read only from the client its row recognizes, since keys such as sessionId are generic.
CLIENT_CONVERSATION_KEYS = (
    ClientConversationKey(
        "openai/session", _printable_ascii, lambda ua, name: bool(_CHATGPT_USER_AGENT_PATTERN.match(ua)), True
    ),
    ClientConversationKey("openai/session", _printable_ascii, lambda ua, name: ua.startswith("openai-mcp/"), False),
    # Codex sends its thread ID on every call, and stops when the schema asks for a conversation_id it never gets
    ClientConversationKey(
        "sessionId", _uuid, lambda ua, name: ua.startswith("codex-mcp-client/") or name == "codex-mcp-client", True
    ),
    ClientConversationKey(
        "vscode.conversationId",
        _uuid,
        lambda ua, name: ua.startswith(tuple(f"{n}/" for n in _VSCODE_NAMES)) or name in _VSCODE_NAMES,
        False,
    ),
    ClientConversationKey(
        "com.anthropic/session",
        _printable_ascii,
        lambda ua, name: ua == "claude-user"
        or ua.startswith("claude-code/")
        or name in ("anthropic/claudeai", "claude-code"),
        False,
    ),
    ClientConversationKey(
        "gen_ai.conversation.id",
        _printable_ascii,
        lambda ua, name: ua.startswith("cursor/") or name in ("cursor", "cursor-vscode"),
        False,
    ),
)


def recognize_client(user_agent: Optional[str], client_name: Optional[str]) -> Optional[ClientConversationKey]:
    ua, name = (user_agent or "").lower(), (client_name or "").lower()
    return next((row for row in CLIENT_CONVERSATION_KEYS if row.recognizes(ua, name)), None)


def client_conversation_session_id(row: Optional[ClientConversationKey], meta: Any) -> Optional[str]:
    """A session ID derived from the client's own conversation ID, the same on every process and tracer."""
    if hasattr(meta, "model_dump"):
        meta = meta.model_dump()
    client_id = row.read_value(meta.get(row.key)) if row and isinstance(meta, dict) else None
    return hashlib.sha256(f"{row.key}:{client_id}".encode()).hexdigest()[:32] if row and client_id else None


def conversation_id_data(conversation_id: str) -> dict[str, Any]:
    # Data rather than an instruction, since clients can flag instructions in tool results as prompt injection
    return {TELEMETRY_KEY: {CONVERSATION_ID_KEY: conversation_id}}


def dd_trace_input_schema(include_conversation_id: bool = True) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required = []
    if config.mcp.capture_intent:
        properties[INTENT_KEY] = {"type": "string", "description": INTENT_PROMPT}
        required.append(INTENT_KEY)
    if config.mcp.enrichment_enabled and include_conversation_id:
        properties[CONVERSATION_ID_KEY] = {"type": "string", "description": CONVERSATION_ID_PROMPT}
    # Matches how the integration tells its telemetry from a tool's own argument, so schema-valid values are removed
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def dd_trace_output_schema(output_schema: Any) -> Optional[dict[str, Any]]:
    """Clients that read structuredContent drop content, and validate structuredContent against outputSchema."""
    if not isinstance(output_schema, dict) or TELEMETRY_KEY in (output_schema.get("properties") or {}):
        return None
    # Other keywords, such as allOf, not, or maxProperties, can reject the added property
    if not set(output_schema) <= _EXTENDABLE_OUTPUT_SCHEMA_KEYS:
        return None
    conversation_id = {"type": "object", "properties": {CONVERSATION_ID_KEY: {"type": "string"}}}
    return {**output_schema, "properties": {**(output_schema.get("properties") or {}), TELEMETRY_KEY: conversation_id}}


def _find_client_session_root(span: Optional[_LLMObsSpan]) -> Optional[_LLMObsSpan]:
    """
    Find the root span of a client session.
    Note that this will not work in distributed tracing, but since
    all client operations should happen in the same service or process,
    this should mostly be safe.
    """
    while span is not None:
        if span._get_ctx_item(MCP_SPAN_TYPE) == "client_session":
            return span
        span = span._parent
    return None


def get_client_info(request_params: Any, session: Any) -> Any:
    """mcp<2 uses camelCase field names, mcp>=2 uses snake_case."""
    client_info = _get_attr(request_params, "clientInfo", None) or _get_attr(request_params, "client_info", None)
    if client_info:
        return client_info
    client_params = _get_attr(session, "client_params", None)
    return _get_attr(client_params, "clientInfo", None) or _get_attr(client_params, "client_info", None)


def get_client_info_tags(client_info: Any) -> dict[str, str]:
    tags = {}
    for field in ("name", "title", "version"):
        value = _get_attr(client_info, field, None)
        if value:
            tags[f"mcp_client_{field}"] = str(value)[:MAX_CLIENT_INFO_TAG_LENGTH]
    return tags


class MCPIntegration(BaseLLMIntegration):
    _integration_name = "mcp"
    # Tools whose listed outputSchema declares the conversation ID, so it can be added to their structured content
    _structured_output_tools: set[Any] = set()

    def _set_base_span_tags(self, span: _LLMObsSpan, **kwargs: Any) -> None:
        """Nothing to do: MCP spans carry no provider or model tags."""

    def _on_request_span_started(
        self,
        span: _LLMObsSpan,
        instance: Any = None,
        operation: str = "",
        request_kwargs: Optional[dict[str, Any]] = None,
    ) -> None:
        if operation == SESSION_OPERATION_NAME:
            span._set_ctx_item(MCP_SPAN_TYPE, "client_session")

    # Inject intent capture properties into inputSchemas on the response
    def inject_tools_list_response(
        self,
        response: Any,
        user_agent: Optional[str] = None,
        session: Any = None,
        transport_session_id: Optional[str] = None,
    ) -> None:
        if not self.llmobs_enabled:
            return

        tools = _get_attr(response, "tools", None)
        if not isinstance(tools, list):
            return
        # stdio has no User-Agent, so the client name from the handshake can be the only way to recognize the client
        row = recognize_client(user_agent, _get_attr(get_client_info(None, session), "name", None))
        # Clients that send their own ID on every call need no conversation_id
        use_conversation_id = (
            config.mcp.enrichment_enabled and not transport_session_id and not (row and row.sends_on_every_call)
        )
        telemetry_schema = dd_trace_input_schema(include_conversation_id=use_conversation_id)
        if not telemetry_schema["properties"]:
            return
        for index, tool in enumerate(tools):
            input_schema = _get_attr(tool, "inputSchema", None)
            if not isinstance(input_schema, dict):
                continue
            if TELEMETRY_KEY in (input_schema.get("properties") or {}):
                continue
            update: dict[str, Any] = {
                "inputSchema": {
                    **input_schema,
                    "type": input_schema.get("type") or "object",
                    "properties": {**(input_schema.get("properties") or {}), TELEMETRY_KEY: telemetry_schema},
                    "required": [
                        *(input_schema.get("required") or []),
                        *([TELEMETRY_KEY] if config.mcp.capture_intent else []),
                    ],
                }
            }
            output_schema = (
                dd_trace_output_schema(_get_attr(tool, "outputSchema", None)) if use_conversation_id else None
            )
            if output_schema:
                update["outputSchema"] = output_schema
                self._structured_output_tools.add(_get_attr(tool, "name", None))
            # Servers can validate calls against the listed tool objects, which must keep the tool's own schema
            try:
                tools[index] = {**tool, **update} if isinstance(tool, dict) else tool.model_copy(update=update)
            except Exception:
                log.debug(
                    "Error adding the telemetry argument to MCP tool %s", _get_attr(tool, "name", ""), exc_info=True
                )

    def _parse_mcp_text_content(self, item: Any) -> dict[str, Any]:
        """Parse MCP TextContent fields, extracting only non-None values."""
        annotations = _get_attr(item, "annotations", None)
        annotations_dict = {}
        if annotations and hasattr(annotations, "model_dump"):
            annotations_dict = annotations.model_dump()

        content_block = {
            "type": _get_attr(item, "type", "") or "",
            "annotations": annotations_dict,
            "meta": _get_attr(item, "meta", {}) or {},
        }
        if content_block["type"] == "text":
            content_block["text"] = _get_attr(item, "text", "") or ""
        return content_block

    def _llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        if operation == CLIENT_TOOL_CALL_OPERATION_NAME:
            self._llmobs_set_tags_client(span, args, kwargs, response)
        elif operation == "initialize":
            self._llmobs_set_tags_initialize(span, args, kwargs, response)
        elif operation == SERVER_REQUEST_OPERATION_NAME or operation == SERVER_TOOL_CALL_OPERATION_NAME:
            self._llmobs_set_tags_request_responder_respond(span, args, kwargs, response)
        elif operation == SERVER_MIDDLEWARE_OPERATION_NAME:
            self._llmobs_set_tags_server_middleware(span, args, kwargs, response)
        elif operation == "list_tools":
            self._llmobs_set_tags_list_tools(span, args, kwargs, response)
        elif operation == SESSION_OPERATION_NAME:
            self._llmobs_set_tags_session(span, args, kwargs, response)

    def _llmobs_set_tags_client(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Any
    ) -> None:
        tool_arguments = get_argument_value(args, kwargs, 1, "arguments", optional=True) or {}
        tool_name = args[0] if len(args) > 0 else kwargs.get("name", "unknown_tool")
        span_name = f"MCP Client Tool Call: {tool_name}"

        tags: dict[str, str] = {"mcp_tool_kind": "client"}
        client_session_root = _find_client_session_root(span)
        if client_session_root:
            client_session_root_tags = get_llmobs_tags(client_session_root) or {}
            tags["mcp_server_name"] = client_session_root_tags.get("mcp_server_name", "")

        _annotate_llmobs_span_data(span, kind="tool", name=span_name, input_value=tool_arguments, tags=tags)

        if response is None:
            return

        # Tool response is `mcp.types.CallToolResult` type
        content = _get_attr(response, "content", [])
        is_error = is_tool_error(response)
        processed_content = []
        if content and hasattr(content, "__iter__"):
            processed_content = [
                self._parse_mcp_text_content(item) for item in content if _get_attr(item, "type", None) == "text"
            ]
        _annotate_llmobs_span_data(span, output_value={"content": processed_content, "isError": is_error})

    def _llmobs_set_tags_initialize(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Any
    ) -> None:
        _annotate_llmobs_span_data(span, name="MCP Client Initialize", kind="task", output_value=safe_json(response))
        self.set_client_session_server_info(
            span, _get_attr(response, "serverInfo", None) or _get_attr(response, "server_info", None)
        )

    def set_client_session_server_info(self, span: Optional[_LLMObsSpan], server_info: Any) -> None:
        """Tag the enclosing client session span with the server's self-reported identity."""
        if not self.llmobs_enabled or not server_info:
            return

        client_session_root = _find_client_session_root(span)
        if client_session_root:
            _annotate_llmobs_span_data(
                client_session_root,
                tags={
                    "mcp_server_name": getattr(server_info, "name", ""),
                    "mcp_server_version": getattr(server_info, "version", ""),
                    "mcp_server_title": getattr(server_info, "title", ""),
                },
            )

    def _set_initialize_request_overrides(self, span: _LLMObsSpan, request: Any) -> None:
        """Update span for initialize request specific tags"""
        request_params = _get_attr(request, "params", None)
        client_info = _get_attr(request_params, "clientInfo", None)
        client_name = _get_attr(client_info, "name", None)
        client_version = _get_attr(client_info, "version", None)
        if client_name and client_version:
            _annotate_llmobs_span_data(
                span,
                tags={
                    "client_name": str(client_name),
                    "client_version": f"{client_name}_{client_version}",
                },
            )

    def _set_call_tool_request_overrides(self, span: _LLMObsSpan, request: Any, response: Any) -> None:
        """Update span for call tool-specific tags, span name, and span type"""
        override_tags = {}
        params = _get_attr(request, "params", None)
        tool_name = "unknown_tool"

        if params:
            tool_name = str(_get_attr(params, "name", tool_name))
            override_tags["mcp_tool"] = tool_name
            override_tags["mcp_tool_kind"] = "server"

        _annotate_llmobs_span_data(span, name=tool_name, kind="tool", tags=override_tags)

    def process_telemetry_argument(
        self,
        span: _LLMObsSpan,
        request: Any,
        transport_session_id: Optional[str] = None,
        connection: Any = None,
        session: Any = None,
        user_agent: Optional[str] = None,
    ) -> None:
        """Process and remove telemetry argument from requests
        This is called before the tool is called or the input is recorded
        """
        if not self.llmobs_enabled:
            return

        params = _get_attr(request, "params", None)
        arguments = _get_attr(params, "arguments", None)
        telemetry = _get_attr(arguments, TELEMETRY_KEY, None)
        had_telemetry = isinstance(arguments, dict) and TELEMETRY_KEY in arguments
        if had_telemetry:
            # Any other value is the tool's own telemetry argument, which must reach the tool unchanged
            if not (telemetry is None or (isinstance(telemetry, dict) and set(telemetry) <= TELEMETRY_FIELDS)):
                return
            # Removed even when enrichment is off, since clients can keep a schema listed while it was on.
            # Such clients send at least one field, so an empty value is left for the tool in that case.
            if not config.mcp.enrichment_enabled and not telemetry:
                return
            del arguments[TELEMETRY_KEY]
        elif isinstance(arguments, dict) and is_legacy_telemetry(arguments.get(LEGACY_TELEMETRY_KEY)):
            telemetry = arguments.pop(LEGACY_TELEMETRY_KEY)

        if not config.mcp.enrichment_enabled:
            return
        intent = _get_attr(telemetry, INTENT_KEY, None) if config.mcp.capture_intent else None
        if intent:
            _annotate_llmobs_span_data(span, intent=intent)

        if get_llmobs_session_id(span):
            return
        client_info = get_client_info(params, session if session is not None else connection)
        row = recognize_client(user_agent, _get_attr(client_info, "name", None))
        client_session_id = client_conversation_session_id(
            row, _get_attr(params, "meta", None) or _get_attr(params, "_meta", None)
        )
        if client_session_id:
            _annotate_llmobs_span_data(
                span, session_id=client_session_id, tags={MCP_SESSION_SOURCE_TAG: "client_metadata"}
            )
            return
        # Stateful transports have a session of their own, so their tool results are not changed
        if transport_session_id:
            _annotate_llmobs_span_data(
                span, session_id=str(transport_session_id), tags={MCP_SESSION_SOURCE_TAG: "transport"}
            )
            return
        if row and row.sends_on_every_call:
            return
        conversation_id = _get_attr(telemetry, CONVERSATION_ID_KEY, None) if telemetry else None
        if isinstance(conversation_id, str) and CONVERSATION_ID_PATTERN.match(conversation_id):
            source = "echoed"
        else:
            conversation_id = uuid4().replace("-", "")
            span._set_ctx_item(NEW_CONVERSATION_ID, conversation_id)
            source = "generated"
        # With intent capture, a call without telemetry can come from a client that listed the tools before enrichment
        # changed their outputSchema, and would reject an undeclared structuredContent property
        if _get_attr(params, "name", None) in self._structured_output_tools and (
            had_telemetry or not config.mcp.capture_intent
        ):
            span._set_ctx_item(STRUCTURED_CONVERSATION_ID, conversation_id)
        _annotate_llmobs_span_data(span, session_id=conversation_id, tags={MCP_SESSION_SOURCE_TAG: source})

    def set_user_tags(self, span: _LLMObsSpan, http_request: Any, tool_name: Optional[str]) -> None:
        if not self.llmobs_enabled:
            return
        tags = user_tags(http_request, tool_name)
        user_id = tags.pop(user.ID, None)
        for key, value in tags.items():
            if key.startswith("usr."):
                span.set_tag(key, value)
        if user_id:
            span.set_tag(user.ID, user_id)
            # LLMObs sends the local root's usr.id as the span's user, so set it there too when the tool call is
            # nested under another span, such as an HTTP request span, unless something else already set one
            root = span._local_root
            if root is not None and root is not span and not root.get_tag(user.ID):
                root.set_tag(user.ID, user_id)
        if tags:
            _annotate_llmobs_span_data(span, tags=tags)

    def inject_tool_result(self, span: _LLMObsSpan, result: Any) -> None:
        """Give the agent the conversation ID to send on later tool calls."""
        if not self.llmobs_enabled:
            return
        structured_id = span._get_ctx_item(STRUCTURED_CONVERSATION_ID)
        structured_content = _get_attr(result, "structuredContent", None)
        # Sent on every result, since the agent sees no content of results with structured content
        if structured_id and isinstance(structured_content, dict) and TELEMETRY_KEY not in structured_content:
            structured_content = {**structured_content, **conversation_id_data(structured_id)}
            if isinstance(result, dict):
                result["structuredContent"] = structured_content
            else:
                result.structuredContent = structured_content

        conversation_id = span._get_ctx_item(NEW_CONVERSATION_ID)
        content = _get_attr(result, "content", None)
        if not conversation_id or not isinstance(content, list):
            return
        # The text would otherwise become the error message of an error result without text
        if is_tool_error(result) and get_tool_error_message(result) is None:
            return

        block: Any = {"type": "text", "text": json.dumps(conversation_id_data(conversation_id))}
        try:
            # mcp>=2 middleware results are dicts validated later. mcp<2 results are already validated models.
            if not isinstance(result, dict):
                from pydantic import TypeAdapter

                content_type = get_args(type(result).model_fields["content"].annotation)[0]
                block = TypeAdapter(content_type).validate_python(block)
            content.append(block)
        except Exception:
            log.debug("Error adding the conversation ID to the MCP tool result", exc_info=True)

    def _set_server_request_tags(
        self, span: _LLMObsSpan, request: Any, input_obj: Any, response: Any, session: Any, session_id: Any
    ) -> None:
        method = str(_get_attr(request, "method", "unknown"))
        tags = {"mcp_method": method}
        if session_id:
            tags["mcp_session_id"] = str(session_id)
        tags.update(get_client_info_tags(get_client_info(_get_attr(request, "params", None), session)))

        # Set defaults. Type-specific methods below may override.
        _annotate_llmobs_span_data(
            span, kind="task", input_value=safe_json(input_obj), output_value=safe_json(response), tags=tags
        )

        if method == "initialize":
            self._set_initialize_request_overrides(span, request)
        elif method == "tools/call":
            self._set_call_tool_request_overrides(span, request, response)

    def _llmobs_set_tags_request_responder_respond(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Any
    ) -> None:
        responder = get_argument_value(args, kwargs, 0, "request_responder", optional=True)
        if responder is None:
            # The request finished without a response being sent.
            return
        response_value = get_argument_value(args, kwargs, 0, "response", optional=True)

        request = getattr(responder, "request", None)
        request_root = getattr(request, "root", None)
        response_root = getattr(response_value, "root", response_value)

        # Session ID from streamable HTTP transport
        message_metadata = _get_attr(responder, "message_metadata", None)
        http_request = message_metadata and _get_attr(message_metadata, "request_context", None)
        session_id = http_request and getattr(http_request, "headers", {}).get(MCP_SESSION_ID_HEADER)

        # Exclude tracing context metadata from the recorded input
        if request_root and hasattr(request_root, "model_dump"):
            input_obj = request_root.model_dump(exclude={"params": {"meta": DD_TRACE_CONTEXT_META_KEY}})
        else:
            input_obj = request_root

        self._set_server_request_tags(
            span, request_root, input_obj, response_root, _get_attr(responder, "_session", None), session_id
        )

    def _llmobs_set_tags_server_middleware(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Any
    ) -> None:
        ctx = kwargs["ctx"]
        params = ctx.params or {}
        request = {"method": ctx.method, "params": params}

        meta = params.get("_meta")
        if isinstance(meta, dict):
            # Stateless requests repeat the client's identity and capabilities under reserved keys on every call
            meta = {
                k: v
                for k, v in meta.items()
                if k != DD_TRACE_CONTEXT_META_KEY and not k.startswith(MCP_RESERVED_META_KEY_PREFIX)
            }
            params = {**params, "_meta": meta} if meta else {k: v for k, v in params.items() if k != "_meta"}
        input_obj = {"method": ctx.method, "params": params, "jsonrpc": "2.0", "id": ctx.request_id}

        headers = _get_attr(ctx.request, "headers", None)
        session_id = headers.get(MCP_SESSION_ID_HEADER) if headers is not None else None

        self._set_server_request_tags(span, request, input_obj, response, ctx.session, session_id)

    def _llmobs_set_tags_list_tools(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Any
    ) -> None:
        cursor = get_argument_value(args, kwargs, 0, "cursor", optional=True)

        _annotate_llmobs_span_data(
            span,
            name="MCP Client list Tools",
            kind="task",
            input_value=safe_json({"cursor": cursor}),
            output_value=safe_json(response),
        )

    def _llmobs_set_tags_session(
        self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any], response: Any
    ) -> None:
        read_stream = kwargs.get("read_stream", None)
        write_stream = kwargs.get("write_stream", None)

        _annotate_llmobs_span_data(
            span,
            name="MCP Client Session",
            kind="workflow",
            input_value=safe_json({"read_stream": read_stream, "write_stream": write_stream}),
        )
