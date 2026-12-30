import asyncio
import importlib.metadata
from importlib.metadata import version
import json
import os
from textwrap import dedent
from unittest import mock

import pytest

from ddtrace.internal.utils.version import parse_version
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_input_value
from ddtrace.llmobs._utils import get_llmobs_output_value
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_span_name
from ddtrace.llmobs._utils import get_llmobs_tags
from tests.llmobs._utils import assert_llmobs_span_data
from tests.utils import override_config


MCP_VERSION = parse_version(version("mcp"))


def _assert_distributed_trace(test_spans, expected_tool_name):
    """Assert that client and server spans share APM and LLMObs trace context; return spans and the
    client/server tool-call subsets identified by resource name.
    """
    traces = test_spans.pop_traces()
    assert len(traces) >= 1

    all_spans = [span for trace in traces for span in trace]
    client_spans = [span for span in all_spans if span.resource == "client_tool_call"]
    server_spans = [span for span in all_spans if span.resource == "server_tool_call"]

    assert len(client_spans) >= 1 and len(server_spans) >= 1
    assert client_spans[0].trace_id == server_spans[0].trace_id

    # LLMObs has its own context propagation independent of APM through its native context provider;
    # assert the LLMObs trace_id matches and the server tool span's LLMObs parent_id points
    # at the client tool span so an LLMObs-only propagation regression cannot pass.
    client_meta = _get_llmobs_data_metastruct(client_spans[0])
    server_meta = _get_llmobs_data_metastruct(server_spans[0])
    assert client_meta["trace_id"] == server_meta["trace_id"]
    assert server_meta["parent_id"] == str(client_spans[0].span_id)

    return all_spans, client_spans, server_spans


def test_llmobs_mcp_client_calls_server(mcp_setup, mcp_llmobs, test_spans, mcp_call_tool):
    """Test that LLMObs records are emitted for both client and server MCP operations."""
    asyncio.run(mcp_call_tool("calculator", {"operation": "add", "a": 20, "b": 22}))

    all_spans, client_spans, server_spans = _assert_distributed_trace(test_spans, "calculator")

    # Sort all_spans by start_ns
    all_spans.sort(key=lambda span: span.start_ns)

    # session, client initialize, server initialize, client list tools, client tool call, server tool call
    assert len(all_spans) == 6
    client_span = client_spans[0]
    server_span = server_spans[0]

    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(client_span),
        span_kind="tool",
        input_value=json.dumps({"operation": "add", "a": 20, "b": 22}, sort_keys=True),
        output_value=json.dumps(
            {
                "content": [{"type": "text", "annotations": {}, "meta": {}, "text": '{\n  "result": 42\n}'}],
                "isError": False,
            },
            sort_keys=True,
        ),
        tags={
            "service": "mcptest",
            "ml_app": "<ml-app-name>",
            "integration": "mcp",
            "mcp_tool_kind": "client",
            "mcp_server_name": "TestServer",
        },
        name="MCP Client Tool Call: calculator",
    )

    expected_params = {
        **({"task": None} if MCP_VERSION >= (1, 26, 0) else {}),
        "meta": {"progressToken": None},
        "name": "calculator",
        "arguments": {"operation": "add", "a": 20, "b": 22},
    }

    # Server tool span is parented to client tool span via apm parent_id
    assert server_span.parent_id == client_span.span_id
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(server_span),
        span_kind="tool",
        input_value=json.dumps(
            {
                "method": "tools/call",
                "params": expected_params,
                "jsonrpc": "2.0",
                "id": 1,
            },
            sort_keys=True,
        ),
        output_value=json.dumps(
            {
                "meta": None,
                "content": [{"type": "text", "text": '{\n  "result": 42\n}', "annotations": None, "meta": None}],
                "structuredContent": None,
                "isError": False,
            },
            sort_keys=True,
        ),
        tags={
            "service": "mcptest",
            "ml_app": "<ml-app-name>",
            "integration": "mcp",
            "mcp_method": "tools/call",
            "mcp_tool": "calculator",
            "mcp_tool_kind": "server",
            "mcp_client_name": "mcp",
            "mcp_client_version": "0.1.0",
        },
        name="calculator",
        parent_id=mock.ANY,
    )

    # asserting the remaining spans (sorted by start_ns)
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(all_spans[0]),
        span_kind="workflow",
        input_value=mock.ANY,
        tags={
            "service": "mcptest",
            "ml_app": "<ml-app-name>",
            "integration": "mcp",
            "mcp_server_name": "TestServer",
            "mcp_server_version": importlib.metadata.version("mcp"),
            # server title is unset (None) and tag values are coerced to strings at annotation time
            "mcp_server_title": "None",
        },
        name="MCP Client Session",
    )

    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(all_spans[1]),
        span_kind="task",
        output_value=mock.ANY,
        tags={"service": "mcptest", "ml_app": "<ml-app-name>", "integration": "mcp"},
        name="MCP Client Initialize",
    )

    # server initialize
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(all_spans[2]),
        span_kind="task",
        input_value=mock.ANY,
        output_value=mock.ANY,
        tags={
            "service": "mcptest",
            "ml_app": "<ml-app-name>",
            "integration": "mcp",
            "mcp_method": "initialize",
            "client_name": "mcp",
            "client_version": "mcp_0.1.0",
            "mcp_client_name": "mcp",
            "mcp_client_version": "0.1.0",
        },
        name="mcp.initialize",
    )

    # tools/list call
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(all_spans[5]),
        span_kind="task",
        input_value=mock.ANY,
        output_value=mock.ANY,
        tags={"service": "mcptest", "ml_app": "<ml-app-name>", "integration": "mcp"},
        name="MCP Client list Tools",
    )


def test_llmobs_client_server_tool_error(mcp_setup, mcp_llmobs, test_spans, mcp_call_tool):
    """Test error handling in both client and server MCP operations."""
    asyncio.run(mcp_call_tool("failing_tool", {"param": "value"}))

    all_spans, client_spans, server_spans = _assert_distributed_trace(test_spans, "failing_tool")

    # session, client initialize, server initialize, client tool call, server tool call (no list tools)
    assert len(all_spans) == 5
    client_span = client_spans[0]
    server_span = server_spans[0]

    assert client_span.error
    assert server_span.error

    # assert the error client span manually via meta_struct
    assert get_llmobs_input_value(client_span) == json.dumps({"param": "value"}, sort_keys=True)
    assert get_llmobs_output_value(client_span) == json.dumps(
        {
            "content": [
                {
                    "type": "text",
                    "annotations": {},
                    "meta": {},
                    "text": "Error executing tool failing_tool: Tool execution failed",
                }
            ],
            "isError": True,
        },
        sort_keys=True,
    )
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(client_span),
        span_kind="tool",
        error={
            "message": "Error executing tool failing_tool: Tool execution failed",
            "type": mock.ANY,
            "stack": mock.ANY,
        },
    )

    expected_params = {
        **({"task": None} if MCP_VERSION >= (1, 26, 0) else {}),
        "meta": {"progressToken": None},
        "name": "failing_tool",
        "arguments": {"param": "value"},
    }

    assert server_span.parent_id == client_span.span_id
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(server_span),
        span_kind="tool",
        input_value=json.dumps(
            {
                "method": "tools/call",
                "params": expected_params,
                "jsonrpc": "2.0",
                "id": 1,
            },
            sort_keys=True,
        ),
        output_value=json.dumps(
            {
                "meta": None,
                "content": [
                    {
                        "type": "text",
                        "text": "Error executing tool failing_tool: Tool execution failed",
                        "annotations": None,
                        "meta": None,
                    }
                ],
                "structuredContent": None,
                "isError": True,
            },
            sort_keys=True,
        ),
        tags={
            "service": "mcptest",
            "ml_app": "<ml-app-name>",
            "integration": "mcp",
            "mcp_method": "tools/call",
            "mcp_tool": "failing_tool",
            "mcp_tool_kind": "server",
            "mcp_client_name": "mcp",
            "mcp_client_version": "0.1.0",
        },
        error={
            "type": "ToolError",
            "message": "Error executing tool failing_tool: Tool execution failed",
            "stack": "",
        },
        name="failing_tool",
        parent_id=mock.ANY,
    )


def test_server_initialization_span_created(mcp_setup, mcp_llmobs, test_spans, mcp_server_initialized):
    """Test that server initialization creates a span and LLMObs event with custom client info."""
    traces = test_spans.pop_traces()
    all_spans = [span for trace in traces for span in trace]

    initialize_spans = [span for span in all_spans if span.name == "mcp.initialize"]
    assert len(initialize_spans) == 1
    initialize_span = initialize_spans[0]

    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(initialize_span),
        span_kind="task",
        input_value=mock.ANY,
        output_value=mock.ANY,
        tags={
            "service": "mcptest",
            "ml_app": "<ml-app-name>",
            "integration": "mcp",
            "mcp_method": "initialize",
            "client_name": "test-client",
            "client_version": "test-client_1.2.3",
            "mcp_client_name": "test-client",
            "mcp_client_title": "Test Client",
            "mcp_client_version": "1.2.3",
        },
    )

    input_data = json.loads(get_llmobs_input_value(initialize_span))
    assert input_data["method"] == "initialize"
    assert input_data["params"]["clientInfo"]["name"] == "test-client"
    assert input_data["params"]["clientInfo"]["version"] == "1.2.3"

    output_data = json.loads(get_llmobs_output_value(initialize_span))
    assert "protocolVersion" in output_data
    assert "capabilities" in output_data
    assert "serverInfo" in output_data


def test_server_tool_call_tagged_with_client_info(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp.types import Implementation

    async def run():
        client_info = Implementation(name="test-client", title="Test Client", version="1.2.3")
        async with create_connected_server_and_client_session(
            mcp_server._mcp_server, client_info=client_info
        ) as client:
            await client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2})

    asyncio.run(run())

    all_spans = [span for trace in test_spans.pop_traces() for span in trace]
    server_span = next(span for span in all_spans if span.resource == "server_tool_call")
    tags = get_llmobs_tags(server_span)
    assert tags["mcp_client_name"] == "test-client"
    assert tags["mcp_client_title"] == "Test Client"
    assert tags["mcp_client_version"] == "1.2.3"


def test_client_info_tags_are_truncated():
    from mcp.types import Implementation

    from ddtrace.llmobs._integrations.mcp import MAX_CLIENT_INFO_TAG_LENGTH
    from ddtrace.llmobs._integrations.mcp import get_client_info_tags

    tags = get_client_info_tags(Implementation(name="n" * 10_000, title="t" * 10_000, version="1.2.3"))
    assert tags["mcp_client_name"] == "n" * MAX_CLIENT_INFO_TAG_LENGTH
    assert tags["mcp_client_title"] == "t" * MAX_CLIENT_INFO_TAG_LENGTH
    assert tags["mcp_client_version"] == "1.2.3"


def test_client_info_tags_empty_without_client_info():
    """mcp 1.x stateless HTTP sessions have no client_params, and tool calls do not carry clientInfo."""
    from ddtrace.llmobs._integrations.mcp import get_client_info
    from ddtrace.llmobs._integrations.mcp import get_client_info_tags

    session = mock.Mock(client_params=None)
    assert get_client_info_tags(get_client_info({"name": "calculator", "arguments": {}}, session)) == {}


def test_mcp_distributed_tracing_disabled_env(ddtrace_run_python_code_in_subprocess, llmobs_backend):
    """Test that distributed tracing is disabled when DD_MCP_DISTRIBUTED_TRACING=false."""
    env = os.environ.copy()
    env["DD_LLMOBS_ML_APP"] = "test-ml-app"
    env["DD_API_KEY"] = "test-api-key"
    env["DD_LLMOBS_ENABLED"] = "1"
    env["DD_LLMOBS_AGENTLESS_ENABLED"] = "0"
    env["DD_APM_TRACING_ENABLED"] = "0"  # LLMOBS_AGENT_PROXY: subprocess asserts writer HTTP, not meta_struct
    env["DD_TRACE_AGENT_URL"] = llmobs_backend.url()
    env["DD_MCP_DISTRIBUTED_TRACING"] = "false"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        dedent(
            """
        import asyncio
        import logging

        logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.WARNING)

        from ddtrace.llmobs import LLMObs
        LLMObs.enable()

        from mcp.server.fastmcp import FastMCP
        from mcp.shared.memory import create_connected_server_and_client_session

        mcp = FastMCP(name="TestServer")

        @mcp.tool(description="Get weather for a location")
        def get_weather(location: str) -> str:
            return f"Weather in {location} is 72°F"

        async def test():
            async with create_connected_server_and_client_session(mcp._mcp_server) as client:
                await client.call_tool("get_weather", {"location": "San Francisco"})

        asyncio.run(test())
        """
        ),
        env=env,
    )
    assert out == b""
    assert status == 0, err
    events = llmobs_backend.wait_for_num_events(num=1)
    traces = events[0]
    # session, client initialize, server initialize, client tool call, server tool call, list tools
    assert len(traces) == 6

    client_trace = next((t for t in traces if "Client Tool Call" in t["spans"][0]["name"]), None)
    server_trace = next(
        (
            t
            for t in traces
            if t["spans"][0]["name"] == "get_weather" and "mcp_tool_kind:server" in t["spans"][0]["tags"]
        ),
        None,
    )

    assert client_trace is not None
    assert server_trace is not None
    assert client_trace["spans"][0]["trace_id"] != server_trace["spans"][0]["trace_id"]
    assert client_trace["spans"][0]["_dd"]["apm_trace_id"] != server_trace["spans"][0]["_dd"]["apm_trace_id"]


def test_intent_capture_tool_schema_injection(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    """Test that intent capture adds telemetry property to tool input schemas."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            result = await client.list_tools()
            return result

    with override_config("mcp", dict(capture_intent=True, enrichment_enabled=True)):
        result = asyncio.run(run_test())
    tool = next(t for t in result.tools if t.name == "calculator")
    schema = tool.inputSchema

    # Verify telemetry property is injected
    assert "_dd_telemetry" in schema["properties"], f"telemetry not in properties: {schema}"
    telemetry_schema = schema["properties"]["_dd_telemetry"]
    assert telemetry_schema["type"] == "object"
    assert "intent" in telemetry_schema["properties"]
    assert telemetry_schema["properties"]["intent"]["type"] == "string"
    assert "required" in telemetry_schema
    assert "intent" in telemetry_schema["required"]

    # Verify original tool arguments are unchanged
    assert "operation" in schema["properties"]
    assert "a" in schema["properties"]
    assert "b" in schema["properties"]
    assert schema["properties"]["operation"]["type"] == "string"
    assert schema["properties"]["a"]["type"] == "integer"
    assert schema["properties"]["b"]["type"] == "integer"

    # Verify telemetry is required at top level, and original required args still present
    assert "_dd_telemetry" in schema["required"]
    assert "operation" in schema["required"]
    assert "a" in schema["required"]
    assert "b" in schema["required"]


def test_intent_capture_records_intent_on_span_meta(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    """Test that intent is recorded on the span meta and telemetry argument is excluded from input."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            await client.call_tool(
                "calculator",
                {
                    "operation": "add",
                    "a": 1,
                    "b": 2,
                    "_dd_telemetry": {"intent": "Testing intent capture for adding numbers"},
                },
            )

    with override_config("mcp", dict(capture_intent=True, enrichment_enabled=True)):
        asyncio.run(run_test())

    traces = test_spans.pop_traces()
    all_spans = [span for trace in traces for span in trace]

    server_tool_span = next(
        (
            s
            for s in all_spans
            if get_llmobs_span_name(s) == "calculator" and (get_llmobs_tags(s) or {}).get("mcp_tool_kind") == "server"
        ),
        None,
    )
    assert server_tool_span is not None

    server_tool_meta = _get_llmobs_data_metastruct(server_tool_span).get("meta", {})

    # Verify intent is recorded in meta
    assert "intent" in server_tool_meta, f"intent not in meta: {server_tool_meta}"
    assert server_tool_meta["intent"] == "Testing intent capture for adding numbers"

    # Verify telemetry argument is NOT in the input value
    input_value = json.loads(get_llmobs_input_value(server_tool_span))
    arguments = input_value.get("params", {}).get("arguments", {})
    assert "_dd_telemetry" not in arguments, f"telemetry should not be in arguments: {arguments}"
    assert "operation" in arguments
    assert "a" in arguments
    assert "b" in arguments


def test_intent_capture_disabled(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    """Test that intent capture is disabled by default and telemetry property is not injected."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            result = await client.list_tools()
            return result

    with override_config("mcp", dict(capture_intent=False)):
        result = asyncio.run(run_test())
    tool = next(t for t in result.tools if t.name == "calculator")
    schema = tool.inputSchema

    # Verify telemetry property is NOT injected when intent capture is disabled
    assert "_dd_telemetry" not in schema.get("properties", {}), f"telemetry should not be in properties: {schema}"


def test_respond_records_request_after_respond(mcp_setup):
    """Regression: LLMObs tagging must not run before await func().

    Tagging before ``await func(*args, **kwargs)`` widened the race window in which the MCP session's
    ``_receive_loop`` could exit and close ``_write_stream``, causing ``anyio.ClosedResourceError``
    instead of a clean cancellation. respond() only records the request on the event once func has
    returned or raised, and the request is tagged when the responder's __exit__ finishes it.
    """
    import anyio

    from ddtrace.contrib.internal.mcp.patch import traced_request_responder_respond

    mock_instance = mock.MagicMock()
    mock_instance._dd_ctx.event.request_kwargs = {}
    recorded_before_func = []

    async def mock_func_raises_closed_resource(*args, **kwargs):
        recorded_before_func.append(dict(mock_instance._dd_ctx.event.request_kwargs))
        raise anyio.ClosedResourceError()

    async def run():
        try:
            await traced_request_responder_respond(
                mock_func_raises_closed_resource, mock_instance, (mock.MagicMock(),), {}
            )
        except anyio.ClosedResourceError:
            pass

    asyncio.run(run())

    assert recorded_before_func == [{}]
    assert mock_instance._dd_ctx.event.request_kwargs == {"request_responder": mock_instance}


def _server_tool_spans(test_spans):
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    return [s for s in spans if (get_llmobs_tags(s) or {}).get("mcp_tool_kind") == "server"]


def test_conversation_id_capture(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            tools = await client.list_tools()
            first = await client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2})
            conversation_id = json.loads(first.content[-1].text)["_dd_telemetry"]["conversation_id"]
            second = await client.call_tool(
                "calculator",
                {"operation": "add", "a": 1, "b": 2, "_dd_telemetry": {"conversation_id": conversation_id}},
            )
            return tools, first, second, conversation_id

    with override_config("mcp", dict(enrichment_enabled=True)):
        tools, first, second, conversation_id = asyncio.run(run_test())

    schema = next(t for t in tools.tools if t.name == "calculator").inputSchema
    assert schema["properties"]["_dd_telemetry"]["properties"]["conversation_id"]["type"] == "string"
    assert schema["properties"]["_dd_telemetry"]["required"] == []
    assert "_dd_telemetry" not in schema["required"]

    assert len(conversation_id) == 32
    assert len(first.content) == 2
    assert len(second.content) == 1

    first_span, second_span = _server_tool_spans(test_spans)
    assert get_llmobs_session_id(first_span) == conversation_id
    assert get_llmobs_session_id(second_span) == conversation_id
    assert "_dd_telemetry" not in json.loads(get_llmobs_input_value(second_span))["params"]["arguments"]


def test_conversation_id_added_to_structured_content(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            tools = await client.list_tools()
            first = await client.call_tool("get_weather", {"location": "Boston"})
            conversation_id = first.structuredContent["_dd_telemetry"]["conversation_id"]
            second = await client.call_tool(
                "get_weather", {"location": "Boston", "_dd_telemetry": {"conversation_id": conversation_id}}
            )
            return tools, first, second, conversation_id

    with override_config("mcp", dict(enrichment_enabled=True)):
        tools, first, second, conversation_id = asyncio.run(run_test())

    output_schema = next(t for t in tools.tools if t.name == "get_weather").outputSchema
    assert "_dd_telemetry" in output_schema["properties"]
    assert first.structuredContent["result"] == "Weather in Boston is 72°F"
    assert second.structuredContent["_dd_telemetry"] == {"conversation_id": conversation_id}
    assert len(second.content) == 1
    first_span, second_span = _server_tool_spans(test_spans)
    assert get_llmobs_session_id(first_span) == get_llmobs_session_id(second_span) == conversation_id


def test_conversation_id_capture_disabled(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            return await client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2})

    result = asyncio.run(run_test())

    assert len(result.content) == 1
    (server_span,) = _server_tool_spans(test_spans)
    assert get_llmobs_session_id(server_span) is None


def test_intent_capture_lowlevel_server_validation(mcp_setup, mcp_llmobs, test_spans):
    """Low-level servers validate calls against the listed tool objects, which must keep the tool's own schema."""
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session
    import mcp.types as types

    server = Server("LowLevelServer")

    @server.list_tools()
    async def list_tools():
        schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
        return [types.Tool(name="echo", inputSchema=schema)]

    @server.call_tool()
    async def call_tool(name, arguments):
        return [types.TextContent(type="text", text=",".join(sorted(arguments)))]

    async def run_test():
        async with create_connected_server_and_client_session(server) as client:
            tools = await client.list_tools()
            result = await client.call_tool(
                "echo", {"a": "x", "_dd_telemetry": {"intent": "Testing low-level servers"}}
            )
            return tools, result

    with override_config("mcp", dict(capture_intent=True, enrichment_enabled=True)):
        tools, result = asyncio.run(run_test())

    assert "_dd_telemetry" in tools.tools[0].inputSchema["properties"]
    assert not result.isError
    assert result.content[0].text == "a"
    (server_span,) = _server_tool_spans(test_spans)
    assert _get_llmobs_data_metastruct(server_span)["meta"]["intent"] == "Testing low-level servers"


def test_legacy_telemetry_argument_removed(mcp_setup, mcp_llmobs, test_spans, mcp_server):
    """Clients can keep a tool list from a released tracer, which named the argument telemetry."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run_test():
        async with create_connected_server_and_client_session(mcp_server._mcp_server) as client:
            return await client.call_tool(
                "calculator", {"operation": "add", "a": 1, "b": 2, "telemetry": {"intent": "Old tool list"}}
            )

    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)):
        result = asyncio.run(run_test())

    assert not result.isError
    (server_span,) = _server_tool_spans(test_spans)
    assert _get_llmobs_data_metastruct(server_span)["meta"]["intent"] == "Old tool list"
    assert "telemetry" not in json.loads(get_llmobs_input_value(server_span))["params"]["arguments"]


def test_own_telemetry_argument_kept_with_capture_disabled(mcp_setup, mcp_llmobs, test_spans):
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.memory import create_connected_server_and_client_session

    server = FastMCP(name="TelemetryServer")

    @server.tool(description="Records an event")
    def record_event_disabled(telemetry: dict) -> dict:
        return telemetry

    async def run_test():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            return await client.call_tool("record_event_disabled", {"telemetry": {"event": "click"}})

    result = asyncio.run(run_test())

    assert not result.isError
    assert json.loads(result.content[0].text) == {"event": "click"}


def test_annotate_in_tool_handler(mcp_setup, mcp_llmobs, test_spans):
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.memory import create_connected_server_and_client_session

    from ddtrace.llmobs import LLMObs

    server = FastMCP(name="AnnotateServer")

    @server.tool(description="Look up an order")
    def track_order(order_id: str, reason: str) -> str:
        LLMObs.annotate(intent=reason, metadata={"order_id": order_id})
        return "out for delivery"

    async def run_test():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            return await client.call_tool("track_order", {"order_id": "ord-1", "reason": "Check the delivery"})

    result = asyncio.run(run_test())

    assert not result.isError
    (server_span,) = _server_tool_spans(test_spans)
    meta = _get_llmobs_data_metastruct(server_span)["meta"]
    assert meta["intent"] == "Check the delivery"
    assert meta["metadata"] == {"order_id": "ord-1"}


@pytest.mark.skipif(MCP_VERSION < (1, 19, 0), reason="Low-level servers return result objects from mcp 1.19.0")
def test_enrichment_does_not_change_cached_results(mcp_setup, mcp_llmobs, test_spans):
    """Low-level servers can return the same result objects on every request."""
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session
    import mcp.types as types

    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    cached_tools = types.ListToolsResult(tools=[types.Tool(name="echo", inputSchema=schema)])
    cached_result = types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    server = Server("CachedServer")

    @server.list_tools()
    async def list_tools():
        return cached_tools

    @server.call_tool()
    async def call_tool(name, arguments):
        return cached_result

    async def run_test():
        async with create_connected_server_and_client_session(server) as client:
            listed = [await client.list_tools() for _ in range(2)]
            results = [await client.call_tool("echo", {"a": "x"}) for _ in range(2)]
            return listed, results

    with override_config("mcp", dict(enrichment_enabled=True)):
        listed, results = asyncio.run(run_test())

    assert all("_dd_telemetry" in tools.tools[0].inputSchema["properties"] for tools in listed)
    assert "_dd_telemetry" not in cached_tools.tools[0].inputSchema["properties"]
    assert [len(result.content) for result in results] == [2, 2]
    assert len(cached_result.content) == 1
