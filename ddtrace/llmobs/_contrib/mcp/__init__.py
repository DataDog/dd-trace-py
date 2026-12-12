from typing import Any
from typing import Optional

from ddtrace.contrib.internal.mcp._constants import CLIENT_SESSION_SERVER_INFO_EVENT
from ddtrace.contrib.internal.mcp._constants import COMPONENT
from ddtrace.contrib.internal.mcp._constants import TELEMETRY_ARGUMENT_EVENT
from ddtrace.contrib.internal.mcp._constants import TOOL_CALL_USER_EVENT
from ddtrace.contrib.internal.mcp._constants import TOOL_RESULT_EVENT
from ddtrace.contrib.internal.mcp._constants import TOOLS_LIST_RESPONSE_EVENT
from ddtrace.internal import core
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integrations.mcp import MCPIntegration


def _integration() -> Optional[MCPIntegration]:
    integration = get_integration(COMPONENT)
    return integration if isinstance(integration, MCPIntegration) else None


def _on_tools_list_response(
    response: Any, user_agent: Optional[str] = None, session: Any = None, transport_session_id: Optional[str] = None
) -> None:
    integration = _integration()
    if integration is not None:
        integration.inject_tools_list_response(response, user_agent, session, transport_session_id)


def _on_telemetry_argument(
    span: Any,
    request: Any,
    transport_session_id: Optional[str],
    connection: Any,
    session: Any = None,
    user_agent: Optional[str] = None,
) -> None:
    integration = _integration()
    if integration is not None:
        integration.process_telemetry_argument(span, request, transport_session_id, connection, session, user_agent)


def _on_tool_call_user(span: Any, http_request: Any, tool_name: Optional[str]) -> None:
    integration = _integration()
    if integration is not None:
        integration.set_user_tags(span, http_request, tool_name)


def _on_tool_result(span: Any, result: Any) -> None:
    integration = _integration()
    if integration is not None:
        integration.inject_tool_result(span, result)


def _on_client_session_server_info(span: Any, server_info: Any) -> None:
    integration = _integration()
    if integration is not None:
        integration.set_client_session_server_info(span, server_info)


_LISTENERS = (
    (TOOLS_LIST_RESPONSE_EVENT, _on_tools_list_response),
    (TELEMETRY_ARGUMENT_EVENT, _on_telemetry_argument),
    (TOOL_CALL_USER_EVENT, _on_tool_call_user),
    (TOOL_RESULT_EVENT, _on_tool_result),
    (CLIENT_SESSION_SERVER_INFO_EVENT, _on_client_session_server_info),
)


def listen() -> None:
    register(COMPONENT, MCPIntegration)
    for event_name, listener in _LISTENERS:
        core.on(event_name, listener)


def unlisten() -> None:
    unregister(COMPONENT)
    for event_name, listener in _LISTENERS:
        core.reset_listeners(event_name, listener)
