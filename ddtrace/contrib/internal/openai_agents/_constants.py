COMPONENT = "openai_agents"
# Dispatched with (span, args, kwargs) after each agent turn, so LLMObs can tag the agent manifest on the turn's span.
RUN_SINGLE_TURN_EVENT = "openai_agents.run_single_turn"
# Dispatched with (error text,) when an agent-driven MCP tool call returns a result the server flagged as an error
# (isError), from the context of the SDK function span of that call.
MCP_TOOL_ERROR_RESULT_EVENT = "openai_agents.mcp.invoke_tool.error_result"
