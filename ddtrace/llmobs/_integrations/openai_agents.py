import json
from typing import Any
from typing import Optional
from typing import Union
import weakref

from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.llmobs._constants import DISPATCH_ON_GUARDRAIL_SPAN_START
from ddtrace.llmobs._constants import DISPATCH_ON_LLM_TOOL_CHOICE
from ddtrace.llmobs._constants import DISPATCH_ON_OPENAI_AGENT_SPAN_FINISH
from ddtrace.llmobs._constants import DISPATCH_ON_TOOL_CALL
from ddtrace.llmobs._constants import DISPATCH_ON_TOOL_CALL_OUTPUT_USED
from ddtrace.llmobs._constants import OAI_HANDOFF_TOOL_ARG
from ddtrace.llmobs._constants import ROOT_PARENT_ID
from ddtrace.llmobs._integrations.agent_manifest import ALLOWED_MODEL_SETTINGS_KEYS
from ddtrace.llmobs._integrations.agent_manifest import is_flat_scalar_value
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._integrations.openai import OpenAIIntegration
from ddtrace.llmobs._integrations.utils import LLMObsTraceInfo
from ddtrace.llmobs._integrations.utils import OaiSpanAdapter
from ddtrace.llmobs._integrations.utils import OaiTraceAdapter
from ddtrace.llmobs._integrations.utils import safe_mcp_tool_config
from ddtrace.llmobs._integrations.utils import safe_tool_config
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _get_nearest_llmobs_ancestor
from ddtrace.llmobs._utils import get_llmobs_parent_id
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import get_llmobs_span_name
from ddtrace.llmobs._utils import get_tool_version_from_llm_span
from ddtrace.llmobs._utils import load_data_value
from ddtrace.llmobs._utils import safe_json


logger = get_logger(__name__)

# Prefixes of the names openai-agents generates for MCP servers created without a name.
_GENERATED_MCP_NAME_PREFIXES = ("stdio: ", "sse: ", "streamable_http: ")


class _AgentsRealtimeOpenAIIntegration(OpenAIIntegration):
    _integration_name = "openai_agents"


class OpenAIAgentsIntegration(BaseLLMIntegration):
    _integration_name = "openai_agents"

    def __init__(self, integration_config: Any) -> None:
        super().__init__(integration_config)
        # a map of openai span ids to the corresponding llm obs span
        self.oai_to_llmobs_span: weakref.WeakValueDictionary[str, _LLMObsSpan] = weakref.WeakValueDictionary()
        # a map of OpenAI trace ids to LLMObsTraceInfo which stores metadata about the trace
        # used to set attributes on the root span of the trace.
        self.llmobs_traces: dict[str, LLMObsTraceInfo] = {}
        # LLMObs span id -> LLMObs parent id of each open task or turn span. The SDK nests these between the
        # trace, its agents and their model calls, so parent checks look through them to the agent loop.
        self._runner_span_parents: dict[str, Optional[str]] = {}
        # LLMObs span id of each open response span -> whether a provider integration traced its model call
        # as a child LLM span.
        self._response_spans_backed: dict[str, bool] = {}
        # OpenAI span id of each function span whose MCP tool returned an error result -> the error text.
        self._mcp_tool_errors: dict[str, str] = {}

    def realtime_integration(self) -> OpenAIIntegration:
        """Reuse provider extraction while attributing spans to the Agents integration."""
        return _AgentsRealtimeOpenAIIntegration(self.integration_config)

    def _set_base_span_tags(self, span: _LLMObsSpan, **kwargs: Any) -> None:
        """Nothing to do: spans are tagged from the OpenAI span or trace they mirror."""

    def trace(
        self,
        operation_id: str = "",
        submit_to_llmobs: bool = False,
        **kwargs: Any,
    ) -> _LLMObsSpan:
        oai_trace = kwargs.get("oai_trace")
        oai_span = kwargs.get("oai_span")

        span_name = oai_trace.name if oai_trace else oai_span.name if oai_span else "openai_agents.request"

        llmobs_span = super().trace(
            operation_id=operation_id or span_name,
            submit_to_llmobs=submit_to_llmobs,
            span_name=span_name,
        )
        if oai_trace:
            self.oai_to_llmobs_span[oai_trace.trace_id] = llmobs_span
            self.llmobs_traces[oai_trace.trace_id] = LLMObsTraceInfo(
                span_id=str(llmobs_span.span_id),
                trace_id=format_trace_id(llmobs_span.trace_id),
            )
        elif oai_span:
            self.oai_to_llmobs_span[oai_span.span_id] = llmobs_span
            # Only LLMObs tags spans (and drops these entries when they end), so only it tracks them.
            if self.llmobs_enabled and oai_span.is_runner_span:
                self._runner_span_parents[str(llmobs_span.span_id)] = get_llmobs_parent_id(llmobs_span)
            elif self.llmobs_enabled and oai_span.span_type == "response":
                self._response_spans_backed[str(llmobs_span.span_id)] = False
            self._llmobs_update_trace_info_input(oai_span, llmobs_span)

            # Stamp the agent kind at start (child spans resolve agent attribution against it).
            # Guard on llmobs_enabled: super().trace() returns a plain APM span when LLMObs is
            # off, and annotating a non-LLM span leaks meta_struct overhead into non-LLMObs traces.
            if oai_span.llmobs_span_kind == "agent" and self.llmobs_enabled:
                _annotate_llmobs_span_data(llmobs_span, kind="agent")

            if oai_span.span_type == "guardrail":
                core.dispatch(DISPATCH_ON_GUARDRAIL_SPAN_START, (llmobs_span,))

        return llmobs_span

    def _llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Union[Any, OaiTraceAdapter, OaiSpanAdapter]],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        """Sets meta tags and metrics for span events to be sent to LLMObs."""
        oai_trace = kwargs.get("oai_trace")
        if oai_trace is not None and isinstance(oai_trace, OaiTraceAdapter):
            self._llmobs_set_trace_attributes(span, oai_trace)
            return

        oai_span = kwargs.get("oai_span")
        if not oai_span:
            return

        if not isinstance(oai_span, OaiSpanAdapter):
            logger.warning("Expected OaiSpanAdapter but got %s", type(oai_span))
            return

        span_type = oai_span.span_type
        span_kind = oai_span.llmobs_span_kind
        _annotate_llmobs_span_data(span, kind=span_kind)

        mcp_tool_error = self._mcp_tool_errors.get(oai_span.span_id)
        if oai_span.error:
            error_msg = oai_span.get_error_message()
            error_data = oai_span.get_error_data()
            span.error = 1
            """
            The error message from openai agents is actually a more concise description of the error.
            while the error data contains the full error object.
            Thus, we set the LLM Obs span's error type to the openai span's error message
            and the LLM Obs span's error message to the openai span's error data.
            """
            if error_msg:
                span.set_tag("error.type", error_msg)
            if error_data and error_msg:
                span.set_tag("error.message", json.dumps(error_data))
        elif mcp_tool_error is not None:
            # The SDK hands an MCP tool's error result (isError) to the model as a normal output and leaves its
            # span without an error.
            span.error = 1
            span.set_tag("error.type", "MCP tool error")
            if mcp_tool_error:
                span.set_tag("error.message", mcp_tool_error)

        if span_type == "response":
            self._llmobs_set_response_attributes(span, oai_span)
            self._llmobs_update_trace_info_output(oai_span)
        elif span_type in ("function", "tool"):
            self._llmobs_set_tool_attributes(span, oai_span)
        elif span_type == "handoff":
            self._llmobs_set_handoff_attributes(span, oai_span)
        elif span_type == "agent":
            self._llmobs_set_agent_attributes(span, oai_span)
            core.dispatch(DISPATCH_ON_OPENAI_AGENT_SPAN_FINISH, ())
        elif span_type == "custom":
            _annotate_llmobs_span_data(span, metadata=oai_span.formatted_custom_data or None)
        elif oai_span.is_runner_span:
            _annotate_llmobs_span_data(span, metadata=oai_span.llmobs_metadata or None)

    def _agent_loop_parent_id(self, span: _LLMObsSpan) -> Optional[str]:
        """Return the LLMObs parent id of a span, looking through task and turn spans."""
        parent_id = get_llmobs_parent_id(span)
        seen = 0
        while parent_id in self._runner_span_parents and seen < len(self._runner_span_parents):
            parent_id = self._runner_span_parents[parent_id]
            seen += 1
        return parent_id

    def _agent_loop_ancestor(self, span: _LLMObsSpan) -> Optional[_LLMObsSpan]:
        """Return the nearest LLMObs ancestor of a span that is not a task or turn span."""
        parent = _get_nearest_llmobs_ancestor(span)
        while parent is not None and str(parent.span_id) in self._runner_span_parents:
            parent = _get_nearest_llmobs_ancestor(parent)
        return parent

    def on_llm_span_event(self, span: _LLMObsSpan) -> None:
        """Note that a provider integration reported the model call of a response span as its child LLM span.

        Runs once the child's event is built, so a child dropped by the user span processor leaves the response span
        an LLM span.
        """
        parent_id = get_llmobs_parent_id(span)
        if parent_id in self._response_spans_backed:
            self._response_spans_backed[parent_id] = True

    def release_span_state(self, span: _LLMObsSpan, oai_span: OaiSpanAdapter) -> None:
        """Drop what was tracked for a finished span.

        Runs whether or not LLMObs is enabled, since tagging (which reads this state) is skipped while it is disabled
        and the state recorded before disabling must not outlive the span.
        """
        span_id = str(span.span_id)
        self._runner_span_parents.pop(span_id, None)
        self._response_spans_backed.pop(span_id, None)
        self._mcp_tool_errors.pop(oai_span.span_id, None)

    def record_mcp_tool_error(self, oai_span_id: str, message: str) -> None:
        """Mark the function span of an MCP tool call whose result the server flagged as an error."""
        self._mcp_tool_errors[oai_span_id] = message

    def _llmobs_update_trace_info_input(self, oai_span: OaiSpanAdapter, llmobs_span: _LLMObsSpan) -> None:
        """
        Store the openai span we are using as the input to the top level trace. Since the openai trace
        itself does not have input / output data, we use the input to the first LLM call of the first
        agent invocation as the top level trace input.
        """
        trace_info = self._llmobs_get_trace_info(oai_span)
        if not trace_info:
            return
        parent_id = self._agent_loop_parent_id(llmobs_span)
        if oai_span.span_type == "agent" and parent_id == trace_info.span_id:
            trace_info.current_top_level_agent_span_id = str(llmobs_span.span_id)
        if (
            oai_span.span_type == "response"
            and parent_id != ROOT_PARENT_ID
            and not trace_info.input_oai_span
            and parent_id == trace_info.current_top_level_agent_span_id
        ):
            trace_info.input_oai_span = oai_span

    def _llmobs_update_trace_info_output(self, oai_span: OaiSpanAdapter) -> None:
        """
        Store the openai span we are using as the output to the top level trace. Since the openai trace
        itself does not have input / output data, we use the output of the last LLM call of the last
        agent invocation as the top level trace output.
        """
        trace_info = self._llmobs_get_trace_info(oai_span)
        if not trace_info:
            return

        llmobs_span = self.oai_to_llmobs_span.get(oai_span.span_id)
        if not llmobs_span:
            return

        current_top_level_agent_span_id = trace_info.current_top_level_agent_span_id
        if (
            current_top_level_agent_span_id
            and self._agent_loop_parent_id(llmobs_span) == current_top_level_agent_span_id
        ):
            trace_info.output_oai_span = oai_span

    def _llmobs_set_trace_attributes(self, span: _LLMObsSpan, oai_trace: OaiTraceAdapter) -> None:
        trace_info = self._llmobs_get_trace_info(oai_trace)
        if not trace_info:
            return

        input_value = None
        if trace_info.input_oai_span:
            input_value = trace_info.input_oai_span.llmobs_trace_input() or None

        output_value = None
        if trace_info.output_oai_span:
            output_value = trace_info.output_oai_span.response_output_text or None

        _annotate_llmobs_span_data(
            span,
            kind="workflow",
            session_id=oai_trace.group_id or None,
            input_value=input_value,
            output_value=output_value,
            metadata=oai_trace.metadata or None,
        )

    def _llmobs_set_response_attributes(self, span: _LLMObsSpan, oai_span: OaiSpanAdapter) -> None:
        """Sets attributes for response type spans."""
        provider_backed = self._response_spans_backed.get(str(span.span_id), False)
        if not oai_span.response:
            # The SDK leaves the response unset when sensitive data is excluded and when the call failed; the provider
            # span still reports the call.
            if provider_backed:
                _annotate_llmobs_span_data(span, kind="workflow")
            return

        name = None
        parent = self._agent_loop_ancestor(span)
        trace_info = self._llmobs_get_trace_info(oai_span)
        if parent and trace_info and self._agent_loop_parent_id(span) == trace_info.current_top_level_agent_span_id:
            name = (get_llmobs_span_name(parent) or parent.name) + " (LLM)"

        input_messages = None
        if oai_span.input:
            input_messages, tool_call_ids = oai_span.llmobs_input_messages()
            for tool_call_id in tool_call_ids:
                core.dispatch(DISPATCH_ON_TOOL_CALL_OUTPUT_USED, (tool_call_id, span))

        output_messages = None
        if oai_span.response and oai_span.response.output:
            output_messages, tool_call_outputs, _ = oai_span.llmobs_output_messages()
            for tool_call_output in tool_call_outputs:
                core.dispatch(
                    DISPATCH_ON_LLM_TOOL_CHOICE,
                    (
                        tool_call_output.get("tool_id", ""),
                        tool_call_output.get("name", ""),
                        safe_json(tool_call_output.get("arguments", {})),
                        {
                            "trace_id": format_trace_id(span.trace_id),
                            "span_id": str(span.span_id),
                        },
                        get_tool_version_from_llm_span(span, tool_call_output.get("name", "")),
                    ),
                )

        if provider_backed:
            # The provider integration (e.g. openai) already reports this model call as an LLM span with its token
            # usage, so this span becomes a workflow around it, as LangChain does, to not count the call twice.
            _annotate_llmobs_span_data(
                span,
                kind="workflow",
                name=name,
                input_value=input_messages,
                output_value=output_messages,
                metadata=oai_span.llmobs_metadata or None,
            )
            return

        _annotate_llmobs_span_data(
            span,
            name=name,
            model_name=oai_span.llmobs_model_name or None,
            model_provider="openai" if oai_span.llmobs_model_name else None,
            input_messages=input_messages,
            output_messages=output_messages,
            metadata=oai_span.llmobs_metadata or None,
            metrics=oai_span.llmobs_metrics or None,
        )

    def _llmobs_set_tool_attributes(self, span: _LLMObsSpan, oai_span: OaiSpanAdapter) -> None:
        _annotate_llmobs_span_data(span, input_value=oai_span.input or "", output_value=oai_span.output or "")
        core.dispatch(
            DISPATCH_ON_TOOL_CALL,
            (oai_span.name, oai_span.input, "function", span),
        )

    def _llmobs_set_handoff_attributes(self, span: _LLMObsSpan, oai_span: OaiSpanAdapter) -> None:
        handoff_tool_name = "transfer_to_{}".format("_".join(oai_span.to_agent.split(" ")).lower())
        span.name = handoff_tool_name
        _annotate_llmobs_span_data(
            span,
            name=handoff_tool_name,
            input_value=oai_span.from_agent or "",
            output_value=oai_span.to_agent or "",
        )
        core.dispatch(
            DISPATCH_ON_TOOL_CALL,
            (handoff_tool_name, OAI_HANDOFF_TOOL_ARG, "handoff", span),
        )

    def _llmobs_set_agent_attributes(self, span: _LLMObsSpan, oai_span: OaiSpanAdapter) -> None:
        if oai_span.llmobs_metadata:
            _annotate_llmobs_span_data(span, metadata=oai_span.llmobs_metadata)

    def _llmobs_get_trace_info(
        self, oai_trace_or_span: Optional[Union[OaiSpanAdapter, OaiTraceAdapter]]
    ) -> Optional[LLMObsTraceInfo]:
        """Get trace info for a span

        Args:
            oai_trace_or_span: An openai span or trace adapter to get trace info for.

        Returns:
            The trace info if found, None otherwise.
        """
        if not isinstance(oai_trace_or_span, (OaiSpanAdapter, OaiTraceAdapter)):
            return None

        return self.llmobs_traces.get(oai_trace_or_span.trace_id)

    def clear_state(self) -> None:
        self.oai_to_llmobs_span.clear()
        self.llmobs_traces.clear()
        self._runner_span_parents.clear()
        self._response_spans_backed.clear()
        self._mcp_tool_errors.clear()

    # MLOB-7584 — the agent's position varies by wheel (0.0.x-0.17.x): ``agent=`` kwarg
    # (0.8-0.13), ``bindings=`` kwarg (>=0.14), or positional arg[1] when streamed (arg[0] is the
    # RunResultStreaming — no Agent attrs, so it's skipped). One scanner covers every shape.
    def _extract_agent_from_call(self, args: list[Any], kwargs: dict[str, Any]) -> Optional[Any]:
        """Resolve the Agent from a run_single_turn[_streamed] call across versions and call shapes."""
        candidates = []
        for key in ("bindings", "agent"):
            value = kwargs.get(key)
            if value is not None:
                candidates.append(value)
        candidates.extend(arg for arg in args if arg is not None)
        for candidate in candidates:
            # AgentBindings shape (>= 0.14.0). MLOB-7584 — the manifest is the user's DECLARED
            # config, so prefer ``public_agent`` over ``execution_agent`` (a possible sandbox-rewritten clone).
            bound_agent = getattr(candidate, "public_agent", None) or getattr(candidate, "execution_agent", None)
            if bound_agent is not None:
                return bound_agent
            # Bare Agent shape (0.0.x-0.13.x). Duck-typed (no stable Agent type across versions, so no
            # isinstance): name+tools+handoffs distinguishes it from RunResultStreaming (only current_agent).
            if hasattr(candidate, "name") and hasattr(candidate, "tools") and hasattr(candidate, "handoffs"):
                return candidate
        return None

    def tag_agent_manifest(self, span: _LLMObsSpan, args: list[Any], kwargs: dict[str, Any]) -> None:
        agent = self._extract_agent_from_call(args, kwargs)
        if agent is None:
            return
        # From openai-agents 0.14 a turn span is the current span while a turn runs: tag its agent span.
        if str(span.span_id) in self._runner_span_parents:
            agent_span = self._agent_loop_ancestor(span)
            if agent_span is None or get_llmobs_span_kind(agent_span) != "agent":
                return
            span = agent_span
        self._tag_agent_manifest_from_agent(span, agent)

    def _tag_agent_manifest_from_agent(self, span: _LLMObsSpan, agent: Any) -> None:
        if not agent or not self.llmobs_enabled:
            return

        manifest: dict[str, Any] = {}
        manifest["framework"] = "OpenAI"
        if hasattr(agent, "name"):
            manifest["name"] = agent.name
        if hasattr(agent, "instructions"):
            manifest["instructions"] = agent.instructions
        if hasattr(agent, "handoff_description"):
            manifest["handoff_description"] = agent.handoff_description
        if hasattr(agent, "model"):
            model = agent.model
            manifest["model"] = model if isinstance(model, str) else getattr(model, "model", "")

        model_settings = self._extract_model_settings_from_agent(agent)
        if model_settings:
            manifest["model_settings"] = model_settings

        tools = self._extract_tools_from_agent(agent)
        if tools:
            manifest["tools"] = tools

        handoffs = self._extract_handoffs_from_agent(agent)
        if handoffs:
            manifest["handoffs"] = handoffs

        guardrails = self._extract_guardrails_from_agent(agent)
        if guardrails:
            manifest["guardrails"] = guardrails

        mcp_servers = self._extract_mcp_servers_from_agent(agent)
        if mcp_servers:
            manifest["dependencies"] = {"mcp_servers": mcp_servers}

        _annotate_llmobs_span_data(span, agent_manifest=manifest)

    def _extract_model_settings_from_agent(self, agent: Any) -> Optional[dict[str, Any]]:
        if not hasattr(agent, "model_settings"):
            return None

        # convert model_settings to dict if it's not already
        model_settings = agent.model_settings
        if not isinstance(model_settings, dict):
            model_settings = getattr(model_settings, "__dict__", None)

        settings = load_data_value(model_settings)
        if not isinstance(settings, dict):
            return None
        # extra_headers, extra_query, extra_body and extra_args can carry credentials, so only
        # inference params are recorded.
        return {
            key: value
            for key, value in settings.items()
            if key in ALLOWED_MODEL_SETTINGS_KEYS and is_flat_scalar_value(value)
        }

    def _extract_tools_from_agent(self, agent: Any) -> Optional[list[dict[str, Any]]]:
        if not hasattr(agent, "tools") or not agent.tools:
            return None

        tools: list[dict[str, Any]] = []
        for tool in agent.tools:
            tool_dict: dict[str, Any] = {}
            tool_name = getattr(tool, "name", None)
            if tool_name:
                tool_dict["name"] = tool_name
            if tool_name == "web_search_preview":
                if hasattr(tool, "user_location"):
                    tool_dict["user_location"] = tool.user_location
                if hasattr(tool, "search_context_size"):
                    tool_dict["search_context_size"] = tool.search_context_size
            elif tool_name == "file_search":
                if hasattr(tool, "vector_store_ids"):
                    tool_dict["vector_store_ids"] = tool.vector_store_ids
                if hasattr(tool, "max_num_results"):
                    tool_dict["max_num_results"] = tool.max_num_results
                if hasattr(tool, "include_search_results"):
                    tool_dict["include_search_results"] = tool.include_search_results
                if hasattr(tool, "ranking_options"):
                    tool_dict["ranking_options"] = tool.ranking_options
                if hasattr(tool, "filters"):
                    tool_dict["filters"] = tool.filters
            elif tool_name == "computer_use_preview":
                if hasattr(tool, "computer"):
                    tool_dict["computer"] = tool.computer
                if hasattr(tool, "on_safety_check"):
                    tool_dict["on_safety_check"] = tool.on_safety_check
            elif tool_name == "code_interpreter":
                if hasattr(tool, "tool_config"):
                    tool_dict["tool_config"] = safe_tool_config(tool.tool_config)
            elif tool_name == "hosted_mcp":
                if hasattr(tool, "tool_config"):
                    tool_dict["tool_config"] = safe_mcp_tool_config(tool.tool_config)
                if hasattr(tool, "on_approval_request"):
                    tool_dict["on_approval_request"] = tool.on_approval_request
            elif tool_name == "image_generation":
                if hasattr(tool, "tool_config"):
                    tool_dict["tool_config"] = safe_tool_config(tool.tool_config)
            elif tool_name == "local_shell":
                if hasattr(tool, "executor"):
                    tool_dict["executor"] = tool.executor
            else:
                if hasattr(tool, "description"):
                    tool_dict["description"] = tool.description
                if hasattr(tool, "strict_json_schema"):
                    tool_dict["strict_json_schema"] = tool.strict_json_schema
                if hasattr(tool, "params_json_schema"):
                    parameter_schema = tool.params_json_schema
                    required_params = {param: True for param in parameter_schema.get("required", [])}
                    parameters: dict[str, dict[str, Any]] = {}
                    for param, schema in parameter_schema.get("properties", {}).items():
                        param_dict: dict[str, Any] = {}
                        if "type" in schema:
                            param_dict["type"] = schema["type"]
                        if "title" in schema:
                            param_dict["title"] = schema["title"]
                        if param in required_params:
                            param_dict["required"] = True
                        parameters[param] = param_dict
                    tool_dict["parameters"] = parameters
            tools.append(tool_dict)

        return tools

    def _extract_handoffs_from_agent(self, agent: Any) -> Optional[list[dict[str, Any]]]:
        if not hasattr(agent, "handoffs") or not agent.handoffs:
            return None

        handoffs: list[dict[str, Any]] = []
        for handoff in agent.handoffs:
            handoff_dict: dict[str, Any] = {}
            if hasattr(handoff, "handoff_description") or hasattr(handoff, "tool_description"):
                handoff_dict["handoff_description"] = getattr(handoff, "handoff_description", None) or getattr(
                    handoff, "tool_description", None
                )
            if hasattr(handoff, "name") or hasattr(handoff, "agent_name"):
                handoff_dict["agent_name"] = getattr(handoff, "name", None) or getattr(handoff, "agent_name", None)
            if hasattr(handoff, "tool_name"):
                handoff_dict["tool_name"] = handoff.tool_name
            if handoff_dict:
                handoffs.append(handoff_dict)

        return handoffs

    @staticmethod
    def _extract_mcp_servers_from_agent(agent: Any) -> Optional[list[dict[str, Any]]]:
        # Only the name and transport class are recorded: a server's params (command, env, URL, headers) can
        # carry credentials.
        servers = getattr(agent, "mcp_servers", None)
        if not servers or not isinstance(servers, (list, tuple)):
            return None
        mcp_servers: list[dict[str, Any]] = []
        for server in servers:
            server_dict: dict[str, Any] = {"type": type(server).__name__}
            server_name = getattr(server, "name", None)
            # Without an explicit name the SDK derives one from the launch command or URL, which can hold secrets.
            # An explicit name, or a custom server's name property, can be an endpoint URL holding credentials too.
            if (
                isinstance(server_name, str)
                and server_name
                and not server_name.startswith(_GENERATED_MCP_NAME_PREFIXES)
                and "://" not in server_name
            ):
                server_dict["name"] = server_name
            mcp_servers.append(server_dict)
        return mcp_servers

    def _extract_guardrails_from_agent(self, agent: Any) -> list[Any]:
        guardrails: list[Any] = []
        if hasattr(agent, "input_guardrails"):
            guardrails.extend([getattr(guardrail, "name", "") for guardrail in agent.input_guardrails])
        if hasattr(agent, "output_guardrails"):
            guardrails.extend([getattr(guardrail, "name", "") for guardrail in agent.output_guardrails])
        return guardrails
