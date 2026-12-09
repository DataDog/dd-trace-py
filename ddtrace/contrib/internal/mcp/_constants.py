CLIENT_TOOL_CALL_OPERATION_NAME = "client_tool_call"
SERVER_REQUEST_OPERATION_NAME = "server_request"
# This operation is handled the same as server_request but has a different name for legacy reasons
SERVER_TOOL_CALL_OPERATION_NAME = "server_tool_call"
# mcp>=2 server requests are traced from a server middleware rather than RequestResponder
SERVER_MIDDLEWARE_OPERATION_NAME = "server_middleware"
DD_TRACE_CONTEXT_META_KEY = "_dd_trace_context"
MCP_SESSION_ID_HEADER = "mcp-session-id"
# Prefixed so the tracer's argument does not collide with a tool's own argument
TELEMETRY_KEY = "_dd_telemetry"
# The name in released tracers, still accepted from clients that kept a tool list from one of them
LEGACY_TELEMETRY_KEY = "telemetry"
COMPONENT = "mcp"
SESSION_OPERATION_NAME = "session"
# Dispatched with (response, user_agent, session, transport_session_id) before a server returns a tools list, when
# MCP enrichment is enabled, so LLMObs can add its telemetry argument to each tool's schemas.
TOOLS_LIST_RESPONSE_EVENT = "mcp.tools_list_response"
# Dispatched with (span, request, transport_session_id, connection, session, user_agent) before a server tool call
# runs, so LLMObs can record and remove the telemetry argument. The request's arguments are modified in place.
TELEMETRY_ARGUMENT_EVENT = "mcp.telemetry_argument"
# Dispatched with (span, server_info) when a stateless mcp>=2 client session adopts its server's identity.
CLIENT_SESSION_SERVER_INFO_EVENT = "mcp.client_session.server_info"
# Dispatched with (span, result) before a server returns a tool call result, when DD_MCP_ENRICHMENT_ENABLED is
# enabled, so LLMObs can give the agent the conversation ID to send on later calls. The result is modified in place.
TOOL_RESULT_EVENT = "mcp.tool_result"
# Dispatched with (span, http_request, tool_name) before a server tool call runs, when DD_MCP_CAPTURE_USER is
# enabled, so LLMObs can record the user. http_request is None on transports without HTTP.
TOOL_CALL_USER_EVENT = "mcp.tool_call_user"
