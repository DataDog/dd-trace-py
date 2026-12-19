from typing import Any
from typing import Optional

from agents.tracing import add_trace_processor
from agents.tracing import get_current_span

from ddtrace import config
from ddtrace.contrib._events.openai_agents_realtime import OpenAIAgentsRealtimeSessionEvent
from ddtrace.contrib.internal.openai_agents._constants import MCP_TOOL_ERROR_RESULT_EVENT
from ddtrace.contrib.internal.openai_agents._constants import RUN_SINGLE_TURN_EVENT
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.llmobs._constants import DISPATCH_ON_LLM_SPAN_FINISH
from ddtrace.llmobs._contrib.openai_agents._processor import LLMObsTraceProcessor
from ddtrace.llmobs._integrations.openai_agents import OpenAIAgentsIntegration
from ddtrace.llmobs._integrations.openai_agents_realtime import _AgentsRealtimeState


log = get_logger(__name__)

# The integration of the trace processor added by the latest patch.
_integration: Optional[OpenAIAgentsIntegration] = None


def _on_run_single_turn(span: Any, args: list[Any], kwargs: dict[str, Any]) -> None:
    if _integration is None:
        return
    # MLOB-7584 — the SDK doesn't guard this wrap site, so an unguarded raise here
    # would surface in the user's Runner.run.
    try:
        _integration.tag_agent_manifest(span, args, kwargs)
    except Exception:
        log.debug("openai_agents tag_agent_manifest failed", exc_info=True)


def _on_mcp_tool_error_result(error_text: str) -> None:
    if _integration is None or not _integration.llmobs_enabled:
        return
    oai_span = get_current_span()
    span_data = getattr(oai_span, "span_data", None)
    if oai_span is not None and getattr(span_data, "type", None) == "function":
        _integration.record_mcp_tool_error(oai_span.span_id, error_text)


def _on_llm_span_finish(span: Any) -> None:
    if _integration is not None:
        _integration.on_llm_span_finish(span)


def _on_realtime_session(event: OpenAIAgentsRealtimeSessionEvent) -> None:
    if _integration is not None and _integration.llmobs_enabled:
        event.observer = _AgentsRealtimeState(_integration.realtime_integration(), event.url, event.model, event.owner)


def listen() -> None:
    global _integration
    # The SDK cannot remove a trace processor, so each patch adds one; a processor only
    # acts while the integration is patched.
    _integration = OpenAIAgentsIntegration(integration_config=config.openai_agents)
    add_trace_processor(LLMObsTraceProcessor(_integration))
    core.on(RUN_SINGLE_TURN_EVENT, _on_run_single_turn)
    core.on(MCP_TOOL_ERROR_RESULT_EVENT, _on_mcp_tool_error_result)
    core.on(DISPATCH_ON_LLM_SPAN_FINISH, _on_llm_span_finish)
    core.on(OpenAIAgentsRealtimeSessionEvent.event_name, _on_realtime_session)


def unlisten() -> None:
    core.reset_listeners(RUN_SINGLE_TURN_EVENT, _on_run_single_turn)
    core.reset_listeners(MCP_TOOL_ERROR_RESULT_EVENT, _on_mcp_tool_error_result)
    core.reset_listeners(DISPATCH_ON_LLM_SPAN_FINISH, _on_llm_span_finish)
    core.reset_listeners(OpenAIAgentsRealtimeSessionEvent.event_name, _on_realtime_session)
