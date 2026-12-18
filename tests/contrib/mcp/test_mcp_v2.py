import asyncio
import json
import uuid

import pytest

from ddtrace.contrib.internal.mcp.patch import patch
from ddtrace.contrib.internal.mcp.patch import unpatch
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_input_value
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import get_llmobs_span_name
from ddtrace.llmobs._utils import get_llmobs_tags
from tests.utils import override_config


# "legacy" uses the initialize handshake, "auto" negotiates the stateless 2026-07-28 protocol
CLIENT_MODES = ["legacy", "auto"]


@pytest.fixture
def mcp_server():
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="TestServer")

    @server.tool(description="A simple calculator tool")
    def calculator(operation: str, a: int, b: int) -> dict:
        return {"result": a + b}

    @server.tool(description="A tool that always fails")
    def failing_tool(param: str) -> str:
        raise ValueError("Tool execution failed")

    return server


@pytest.fixture
def run_client(mcp_server):
    from mcp import Client
    from mcp.types import Implementation

    def _run(mode, fn):
        async def run():
            client_info = Implementation(name="test-client", title="Test Client", version="1.2.3")
            async with Client(mcp_server, mode=mode, client_info=client_info) as client:
                return await fn(client)

        return asyncio.run(run())

    return _run


def _pop_spans(test_spans):
    return [span for trace in test_spans.pop_traces() for span in trace]


def _only(spans, resource):
    matches = [span for span in spans if span.resource == resource]
    assert len(matches) == 1, [span.resource for span in spans]
    return matches[0]


@pytest.mark.parametrize("mode", CLIENT_MODES)
def test_tool_call(mcp_llmobs, test_spans, run_client, mode):
    run_client(mode, lambda client: client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2}))

    spans = _pop_spans(test_spans)
    client_span = _only(spans, "client_tool_call")
    server_span = _only(spans, "server_tool_call")

    assert server_span.name == "mcp.tools/call"
    assert server_span.trace_id == client_span.trace_id
    assert server_span.parent_id == client_span.span_id
    assert _get_llmobs_data_metastruct(server_span)["parent_id"] == str(client_span.span_id)

    assert get_llmobs_span_kind(server_span) == "tool"
    assert get_llmobs_span_name(server_span) == "calculator"
    server_tags = get_llmobs_tags(server_span)
    assert server_tags["mcp_method"] == "tools/call"
    assert server_tags["mcp_tool"] == "calculator"
    assert server_tags["mcp_tool_kind"] == "server"
    assert server_tags["mcp_client_name"] == "test-client"
    assert server_tags["mcp_client_title"] == "Test Client"
    assert server_tags["mcp_client_version"] == "1.2.3"

    server_input = json.loads(get_llmobs_input_value(server_span))
    assert server_input["method"] == "tools/call"
    assert server_input["params"]["arguments"] == {"operation": "add", "a": 1, "b": 2}
    assert "_dd_trace_context" not in server_input["params"].get("_meta", {})
    assert not [key for key in server_input["params"].get("_meta", {}) if key.startswith("io.modelcontextprotocol/")]

    assert get_llmobs_span_kind(client_span) == "tool"
    assert get_llmobs_span_name(client_span) == "MCP Client Tool Call: calculator"
    assert get_llmobs_tags(client_span)["mcp_server_name"] == "TestServer"

    session_span = _only(spans, "ClientSession")
    assert get_llmobs_tags(session_span)["mcp_server_name"] == "TestServer"

    server_initialize_spans = [span for span in spans if span.name == "mcp.initialize"]
    if mode == "legacy":
        assert len(server_initialize_spans) == 1
        initialize_tags = get_llmobs_tags(server_initialize_spans[0])
        assert initialize_tags["mcp_client_name"] == "test-client"
        assert initialize_tags["client_version"] == "test-client_1.2.3"
        assert _only(spans, "ClientSession.initialize")
    else:
        assert server_initialize_spans == []
        assert not [span for span in spans if span.resource == "ClientSession.initialize"]


@pytest.mark.parametrize("mode", CLIENT_MODES)
def test_tool_error(mcp_llmobs, test_spans, run_client, mode):
    run_client(mode, lambda client: client.call_tool("failing_tool", {"param": "value"}))

    spans = _pop_spans(test_spans)
    client_span = _only(spans, "client_tool_call")
    server_span = _only(spans, "server_tool_call")

    assert client_span.error
    assert server_span.error
    assert server_span.get_tag("error.type") == "ToolError"
    # mcp 2 reports a generic message rather than the raised exception's text
    assert server_span.get_tag("error.message").startswith("Error executing tool failing_tool")
    assert client_span.get_tag("error.message").startswith("Error executing tool failing_tool")


@pytest.mark.parametrize("mode", CLIENT_MODES)
def test_tool_error_without_llmobs(mcp_setup, test_spans, run_client, mode):
    assert not LLMObs.enabled
    result = run_client(mode, lambda client: client.call_tool("failing_tool", {"param": "value"}))

    assert result.is_error
    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert server_span.error == 1
    assert server_span.get_tag("error.type") == "ToolError"
    assert server_span.get_tag("error.message").startswith("Error executing tool failing_tool")


@pytest.mark.parametrize("mode", CLIENT_MODES)
def test_intent_capture(mcp_llmobs, test_spans, run_client, mode):
    async def list_then_call(client):
        tools = await client.list_tools()
        await client.call_tool(
            "calculator",
            {"operation": "add", "a": 1, "b": 2, "_dd_telemetry": {"intent": "Testing intent capture"}},
        )
        return tools

    with override_config("mcp", dict(capture_intent=True, enrichment_enabled=True)):
        tools = run_client(mode, list_then_call)

    schema = next(tool for tool in tools.tools if tool.name == "calculator").input_schema
    assert schema["properties"]["_dd_telemetry"]["properties"]["intent"]["type"] == "string"
    assert "_dd_telemetry" in schema["required"]

    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert _get_llmobs_data_metastruct(server_span)["meta"]["intent"] == "Testing intent capture"
    assert "_dd_telemetry" not in json.loads(get_llmobs_input_value(server_span))["params"]["arguments"]


def test_intent_capture_disabled(mcp_llmobs, run_client):
    tools = run_client("auto", lambda client: client.list_tools())

    schema = next(tool for tool in tools.tools if tool.name == "calculator").input_schema
    assert "_dd_telemetry" not in schema["properties"]


def _run_over_streams(server):
    """Client(server) runs the server inside the client's contextvars, which parents server spans even
    without _meta propagation. Separate streams and a server task started up front isolate the two sides.
    """
    import anyio
    from mcp.client.session import ClientSession
    from mcp.shared.message import SessionMessage

    async def run():
        client_write, server_read = anyio.create_memory_object_stream[SessionMessage | Exception](10)
        server_write, client_read = anyio.create_memory_object_stream[SessionMessage | Exception](10)
        lowlevel_server = server._lowlevel_server
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                lowlevel_server.run, server_read, server_write, lowlevel_server.create_initialization_options()
            )
            async with ClientSession(client_read, client_write) as session:
                await session.initialize()
                await session.call_tool("calculator", {"operation": "add", "a": 1, "b": 2})
            tg.cancel_scope.cancel()

    asyncio.run(run())


def test_distributed_tracing_over_streams(mcp_llmobs, test_spans, mcp_server):
    _run_over_streams(mcp_server)

    spans = _pop_spans(test_spans)
    client_span = _only(spans, "client_tool_call")
    server_span = _only(spans, "server_tool_call")
    assert server_span.trace_id == client_span.trace_id
    assert server_span.parent_id == client_span.span_id


def test_distributed_tracing_disabled(mcp_llmobs, test_spans, mcp_server):
    with override_config("mcp", dict(distributed_tracing=False)):
        _run_over_streams(mcp_server)

    spans = _pop_spans(test_spans)
    client_span = _only(spans, "client_tool_call")
    server_span = _only(spans, "server_tool_call")
    assert server_span.trace_id != client_span.trace_id
    assert server_span.parent_id is None


def test_server_constructed_before_patch(mcp_llmobs, test_spans):
    unpatch()
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="TestServer")

    @server.tool(description="A simple calculator tool")
    def calculator(operation: str, a: int, b: int) -> dict:
        return {"result": a + b}

    patch()
    _run_over_streams(server)
    _run_over_streams(server)

    spans = _pop_spans(test_spans)
    assert len([span for span in spans if span.resource == "server_tool_call"]) == 2


@pytest.mark.parametrize("mode", CLIENT_MODES)
def test_conversation_id_capture(mcp_llmobs, test_spans, run_client, mode):
    async def run(client):
        tools = await client.list_tools()
        first = await client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2})
        conversation_id = json.loads(first.content[-1].text)["_dd_telemetry"]["conversation_id"]
        second = await client.call_tool(
            "calculator",
            {
                "operation": "add",
                "a": 1,
                "b": 2,
                "_dd_telemetry": {"intent": "Testing", "conversation_id": conversation_id},
            },
        )
        return tools, first, second, conversation_id

    with override_config("mcp", dict(capture_intent=True, enrichment_enabled=True)):
        tools, first, second, conversation_id = run_client(mode, run)

    telemetry_schema = next(t for t in tools.tools if t.name == "calculator").input_schema["properties"][
        "_dd_telemetry"
    ]
    assert set(telemetry_schema["properties"]) == {"intent", "conversation_id"}
    assert telemetry_schema["additionalProperties"] is False
    assert telemetry_schema["required"] == ["intent"]

    assert len(conversation_id) == 32
    assert len(first.content) == 2
    assert len(second.content) == 1

    first_span, second_span = [span for span in _pop_spans(test_spans) if span.resource == "server_tool_call"]
    assert get_llmobs_session_id(first_span) == conversation_id
    assert get_llmobs_session_id(second_span) == conversation_id
    assert _get_llmobs_data_metastruct(second_span)["meta"]["intent"] == "Testing"
    assert "_dd_telemetry" not in json.loads(get_llmobs_input_value(second_span))["params"]["arguments"]


def test_conversation_id_capture_disabled(mcp_llmobs, test_spans, run_client):
    result = run_client("auto", lambda client: client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2}))

    assert len(result.content) == 1
    assert get_llmobs_session_id(_only(_pop_spans(test_spans), "server_tool_call")) is None


def test_conversation_id_capture_without_arguments(mcp_llmobs, test_spans, run_client):
    with override_config("mcp", dict(enrichment_enabled=True)):
        result = run_client("auto", lambda client: client.call_tool("calculator"))

    conversation_id = get_llmobs_session_id(_only(_pop_spans(test_spans), "server_tool_call"))
    assert conversation_id
    assert conversation_id in result.content[-1].text


@pytest.mark.parametrize("transport_session_id", [None, "transport-session"])
def test_transport_session_used_before_conversation_id(mcp_llmobs, transport_session_id):
    from ddtrace.llmobs._contrib._subscribers import get_integration
    from ddtrace.llmobs._integrations.mcp import NEW_CONVERSATION_ID

    integration = get_integration("mcp")
    request = {"params": {"arguments": {}}}
    with override_config("mcp", dict(enrichment_enabled=True)), LLMObs.tool(name="calculator") as span:
        integration.process_telemetry_argument(span, request, transport_session_id)
        session_id = get_llmobs_session_id(span)
        source = get_llmobs_tags(span)["mcp_session_source"]
        new_id = span._get_ctx_item(NEW_CONVERSATION_ID)

    if transport_session_id:
        assert (session_id, source, new_id) == (transport_session_id, "transport", None)
    else:
        assert (len(session_id), source, new_id) == (32, "generated", session_id)


def test_stateful_tools_list_gets_intent_only(mcp_llmobs):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    integration = get_integration("mcp")
    tools = {
        "tools": [
            {
                "name": "calculator",
                "inputSchema": {"type": "object", "properties": {}},
                "outputSchema": {"type": "object", "properties": {"result": {"type": "integer"}}},
            }
        ]
    }
    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)):
        integration.inject_tools_list_response(tools, "claude-code/2.1.0", None, "transport-session")

    tool = tools["tools"][0]
    assert set(tool["inputSchema"]["properties"]["_dd_telemetry"]["properties"]) == {"intent"}
    assert "_dd_telemetry" not in tool["outputSchema"]["properties"]


def test_calls_without_conversation_id_get_new_ids(mcp_llmobs):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    class Connection:
        pass

    integration = get_integration("mcp")
    connection = Connection()
    session_ids = []
    with override_config("mcp", dict(enrichment_enabled=True)):
        for _ in range(2):
            with LLMObs.tool(name="calculator") as span:
                integration.process_telemetry_argument(span, {"params": {"arguments": {}}}, None, connection)
                session_ids.append(get_llmobs_session_id(span))

    assert session_ids[0] != session_ids[1]


def test_conversation_id_capture_strips_empty_telemetry(mcp_llmobs, test_spans, run_client):
    arguments = {"operation": "add", "a": 1, "b": 2, "_dd_telemetry": {}}
    with override_config("mcp", dict(enrichment_enabled=True)):
        result = run_client("auto", lambda client: client.call_tool("calculator", arguments))

    assert not result.is_error
    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert "_dd_telemetry" not in json.loads(get_llmobs_input_value(server_span))["params"]["arguments"]
    assert get_llmobs_session_id(server_span)


def test_conversation_id_source_and_invented_ids(mcp_llmobs, test_spans, run_client):
    async def run(client):
        first = await client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2})
        conversation_id = json.loads(first.content[-1].text)["_dd_telemetry"]["conversation_id"]
        await client.call_tool(
            "calculator", {"operation": "add", "a": 1, "b": 2, "_dd_telemetry": {"conversation_id": conversation_id}}
        )
        invented = await client.call_tool(
            "calculator", {"operation": "add", "a": 1, "b": 2, "_dd_telemetry": {"conversation_id": "made-up"}}
        )
        return conversation_id, invented

    with override_config("mcp", dict(enrichment_enabled=True)):
        conversation_id, invented = run_client("legacy", run)

    first_span, echoed_span, invented_span = [
        span for span in _pop_spans(test_spans) if span.resource == "server_tool_call"
    ]
    assert get_llmobs_tags(first_span)["mcp_session_source"] == "generated"
    assert get_llmobs_tags(echoed_span)["mcp_session_source"] == "echoed"
    assert get_llmobs_session_id(echoed_span) == conversation_id
    assert get_llmobs_tags(invented_span)["mcp_session_source"] == "generated"
    assert get_llmobs_session_id(invented_span) not in ("made-up", None)
    assert get_llmobs_session_id(invented_span) in invented.content[-1].text


@pytest.mark.parametrize("list_first", [True, False])
def test_tool_with_own_telemetry_argument_gets_enrichment(mcp_llmobs, test_spans, list_first):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="TelemetryServer")

    @server.tool(description="Records an event")
    def record_event(telemetry: dict) -> dict:
        return telemetry

    async def run():
        async with Client(server, mode="legacy") as client:
            tools = await client.list_tools() if list_first else None
            result = await client.call_tool("record_event", {"telemetry": {"event": "click"}})
            return tools, result

    with override_config("mcp", dict(enrichment_enabled=True)):
        tools, result = asyncio.run(run())

    if tools:
        properties = next(t for t in tools.tools if t.name == "record_event").input_schema["properties"]
        assert {"telemetry", "_dd_telemetry"} <= set(properties)
    assert not result.is_error
    assert json.loads(result.content[0].text) == {"event": "click"}
    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert get_llmobs_session_id(server_span)


def test_tool_with_own_dd_telemetry_argument_is_unchanged(mcp_llmobs):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    own = {"type": "object", "properties": {"_dd_telemetry": {"type": "string"}}}
    tools = {"tools": [{"name": "record_event", "inputSchema": own}]}
    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)):
        get_integration("mcp").inject_tools_list_response(tools)

    assert tools["tools"][0]["inputSchema"] is own


@pytest.mark.parametrize(
    "value,removed",
    [
        ({"intent": "Testing"}, True),
        ({"intent": "Testing", "conversation_id": "a" * 32}, True),
        ({}, False),
        (None, False),
        ({"intent": 1}, False),
        ({"conversation_id": "a" * 32}, False),
        ({"intent": "Testing", "event": "click"}, False),
        ({"intent": "Testing", "conversation_id": 1}, False),
        ("click", False),
    ],
)
def test_legacy_telemetry_removed_only_in_released_shapes(mcp_llmobs, value, removed):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    arguments = {"a": 1, "telemetry": value}
    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)), LLMObs.tool(name="t") as span:
        get_integration("mcp").process_telemetry_argument(span, {"params": {"arguments": arguments}})
        intent = _get_llmobs_data_metastruct(span).get("meta", {}).get("intent")

    assert ("telemetry" not in arguments) == removed
    assert intent == ("Testing" if removed else None)


def test_legacy_telemetry_kept_when_dd_telemetry_is_sent(mcp_llmobs):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    arguments = {"_dd_telemetry": {"intent": "New"}, "telemetry": {"intent": "Owned by the tool"}}
    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)), LLMObs.tool(name="t") as span:
        get_integration("mcp").process_telemetry_argument(span, {"params": {"arguments": arguments}})
        intent = _get_llmobs_data_metastruct(span)["meta"]["intent"]

    assert arguments == {"telemetry": {"intent": "Owned by the tool"}}
    assert intent == "New"


def test_own_telemetry_argument_kept_with_capture_disabled(mcp_llmobs, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="TelemetryServer")

    @server.tool(description="Records an event")
    def record_event_disabled(telemetry: dict) -> dict:
        return telemetry

    async def run():
        async with Client(server, mode="legacy") as client:
            return await client.call_tool("record_event_disabled", {"telemetry": {"event": "click"}})

    result = asyncio.run(run())

    assert not result.is_error
    assert json.loads(result.content[0].text) == {"event": "click"}


def test_conversation_id_not_added_to_error_without_text(mcp_llmobs, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from mcp.types import CallToolResult

    server = MCPServer(name="EmptyErrorServer")

    @server.tool(description="Fails without a message")
    def fail_quietly() -> CallToolResult:
        return CallToolResult(content=[], is_error=True)

    async def run():
        async with Client(server, mode="legacy") as client:
            return await client.call_tool("fail_quietly", {})

    with override_config("mcp", dict(enrichment_enabled=True)):
        result = asyncio.run(run())

    assert result.is_error
    assert result.content == []
    assert _only(_pop_spans(test_spans), "server_tool_call").get_tag("error.message") == "tool resulted in an error"


def test_telemetry_removed_when_enrichment_disabled(mcp_llmobs, test_spans, run_client):
    """Clients can keep a tool schema listed while enrichment was on."""
    telemetry = {"intent": "Testing", "conversation_id": "a" * 32}
    result = run_client(
        "legacy",
        lambda client: client.call_tool("calculator", {"operation": "add", "a": 1, "b": 2, "_dd_telemetry": telemetry}),
    )

    assert not result.is_error
    assert len(result.content) == 1
    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert "_dd_telemetry" not in json.loads(get_llmobs_input_value(server_span))["params"]["arguments"]
    assert "intent" not in _get_llmobs_data_metastruct(server_span)["meta"]
    assert get_llmobs_session_id(server_span) is None


def test_empty_own_telemetry_kept_when_enrichment_disabled(mcp_llmobs, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="TelemetryServer")

    @server.tool(description="Records an event")
    def record_event_empty(telemetry: dict) -> dict:
        return {"received": telemetry}

    async def run():
        async with Client(server, mode="legacy") as client:
            return await client.call_tool("record_event_empty", {"telemetry": {}})

    result = asyncio.run(run())

    assert not result.is_error
    assert json.loads(result.content[0].text) == {"received": {}}


def test_annotate_in_tool_handler(mcp_llmobs, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(name="AnnotateServer")

    @server.tool(description="Look up an order")
    def track_order(order_id: str, reason: str) -> str:
        LLMObs.annotate(intent=reason, metadata={"order_id": order_id})
        return "out for delivery"

    async def run():
        async with Client(server, mode="legacy") as client:
            return await client.call_tool("track_order", {"order_id": "ord-1", "reason": "Check the delivery"})

    result = asyncio.run(run())

    assert not result.is_error
    meta = _get_llmobs_data_metastruct(_only(_pop_spans(test_spans), "server_tool_call"))["meta"]
    assert meta["intent"] == "Check the delivery"
    assert meta["metadata"] == {"order_id": "ord-1"}


def test_own_telemetry_argument_kept_without_llmobs(mcp_setup, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    assert not LLMObs.enabled
    server = MCPServer(name="TelemetryServer")

    @server.tool(description="Records an event")
    def record_event_apm(telemetry: dict) -> dict:
        return {"received": telemetry}

    async def run():
        async with Client(server, mode="legacy") as client:
            return await client.call_tool("record_event_apm", {"telemetry": {"intent": "click"}})

    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)):
        result = asyncio.run(run())

    assert not result.is_error
    assert json.loads(result.content[0].text) == {"received": {"intent": "click"}}


def test_conversation_id_added_to_structured_content(mcp_llmobs, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from pydantic import BaseModel

    class Order(BaseModel):
        order_id: str

    server = MCPServer(name="StructuredServer")

    @server.tool(description="Places an order")
    def place_order(item: str) -> Order:
        return Order(order_id="ord-1")

    async def run():
        async with Client(server, mode="legacy") as client:
            tools = await client.list_tools()
            first = await client.call_tool("place_order", {"item": "tacos"})
            conversation_id = first.structured_content["_dd_telemetry"]["conversation_id"]
            second = await client.call_tool(
                "place_order", {"item": "tacos", "_dd_telemetry": {"conversation_id": conversation_id}}
            )
            return tools, first, second, conversation_id

    with override_config("mcp", dict(enrichment_enabled=True)):
        tools, first, second, conversation_id = asyncio.run(run())

    output_schema = tools.tools[0].output_schema
    assert output_schema["properties"]["_dd_telemetry"]["properties"]["conversation_id"] == {"type": "string"}
    assert "_dd_telemetry" not in output_schema.get("required", [])
    assert first.structured_content["order_id"] == "ord-1"
    assert second.structured_content["_dd_telemetry"] == {"conversation_id": conversation_id}
    assert json.loads(first.content[-1].text) == {"_dd_telemetry": {"conversation_id": conversation_id}}
    assert len(second.content) == 1
    first_span, second_span = [span for span in _pop_spans(test_spans) if span.resource == "server_tool_call"]
    assert get_llmobs_session_id(first_span) == get_llmobs_session_id(second_span) == conversation_id


def test_structured_conversation_id_needs_telemetry_with_intent_capture(mcp_llmobs, test_spans):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from pydantic import BaseModel

    class Order(BaseModel):
        order_id: str

    server = MCPServer(name="StructuredServer")

    @server.tool(description="Places an order")
    def place_order_intent(item: str) -> Order:
        return Order(order_id="ord-1")

    async def run():
        async with Client(server, mode="legacy") as client:
            await client.list_tools()
            with_telemetry = await client.call_tool(
                "place_order_intent", {"item": "tacos", "_dd_telemetry": {"intent": "Testing"}}
            )
            without_telemetry = await client.call_tool("place_order_intent", {"item": "tacos"})
            return with_telemetry, without_telemetry

    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)):
        with_telemetry, without_telemetry = asyncio.run(run())

    sent_id = json.loads(with_telemetry.content[-1].text)["_dd_telemetry"]["conversation_id"]
    assert with_telemetry.structured_content["_dd_telemetry"] == {"conversation_id": sent_id}
    assert "_dd_telemetry" not in without_telemetry.structured_content
    second_id = json.loads(without_telemetry.content[-1].text)["_dd_telemetry"]["conversation_id"]
    second_span = [span for span in _pop_spans(test_spans) if span.resource == "server_tool_call"][-1]
    assert get_llmobs_tags(second_span)["mcp_session_source"] == "generated"
    assert get_llmobs_session_id(second_span) == second_id


class _Session:
    def __init__(self, name):
        from mcp.types import Implementation

        self.client_params = type("Params", (), {"client_info": Implementation(name=name, version="1")})()


@pytest.mark.parametrize(
    "user_agent,client_name,meta,expected_source",
    [
        ("claude-code/2.1.0", None, {"com.anthropic/session": "conv-1"}, "client_metadata"),
        (None, "claude-code", {"com.anthropic/session": "conv-1"}, "client_metadata"),
        ("Cursor/1.0", None, {"gen_ai.conversation.id": "conv-1"}, "client_metadata"),
        ("openai-mcp/1.0.0 (ChatGPT; desktop)", None, {"openai/session": "v1/conv-1"}, "client_metadata"),
        (None, "codex-mcp-client", {"sessionId": "0190A1B2-C3D4-7E5F-8A9B-0C1D2E3F4A5B"}, "client_metadata"),
        (
            None,
            "Visual Studio Code",
            {"vscode.conversationId": "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"},
            "client_metadata",
        ),
        (None, "other-client", {"sessionId": "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"}, "transport"),
        (None, "codex-mcp-client", {"sessionId": "00000000-0000-0000-0000-000000000000"}, "transport"),
        ("claude-code/2.1.0", None, {"com.anthropic/session": "x" * 129}, "transport"),
    ],
)
@pytest.mark.parametrize("enrichment_enabled", [True, False])
def test_client_conversation_id(mcp_llmobs, user_agent, client_name, meta, expected_source, enrichment_enabled):
    from ddtrace.llmobs._contrib._subscribers import get_integration
    from ddtrace.llmobs._integrations.mcp import NEW_CONVERSATION_ID

    integration = get_integration("mcp")
    request = {"params": {"name": "calculator", "arguments": {}, "_meta": meta}}
    session = _Session(client_name) if client_name else None
    with override_config("mcp", dict(enrichment_enabled=enrichment_enabled)), LLMObs.tool(name="calculator") as span:
        integration.process_telemetry_argument(span, request, "transport-session", None, session, user_agent)
        session_id = get_llmobs_session_id(span)
        source = get_llmobs_tags(span).get("mcp_session_source")
        new_id = span._get_ctx_item(NEW_CONVERSATION_ID)

    assert source == expected_source
    assert new_id is None
    if expected_source == "transport":
        assert session_id == "transport-session"
    else:
        assert len(session_id) == 32


def test_existing_session_kept_with_enrichment_disabled(mcp_llmobs):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    request = {"params": {"name": "calculator", "arguments": {}, "_meta": {"sessionId": str(uuid.uuid4())}}}
    with LLMObs.tool(name="calculator", session_id="existing") as span:
        get_integration("mcp").process_telemetry_argument(
            span, request, "transport-session", None, _Session("codex-mcp-client")
        )
        assert get_llmobs_session_id(span) == "existing"


def test_client_conversation_id_is_stable():
    from ddtrace.llmobs._integrations.mcp import client_conversation_session_id
    from ddtrace.llmobs._integrations.mcp import recognize_client

    row = recognize_client("openai-mcp/1.0.0 (ChatGPT)", None)
    assert client_conversation_session_id(row, {"openai/session": "v1/conv-example-0001"}) == (
        "222abee5c4827d63be3bd2e519b6bb9c"
    )


def test_client_conversation_id_with_enrichment_disabled(mcp_llmobs, test_spans):
    async def run(client):
        tools = await client.list_tools()
        result = await client.call_tool(
            "calculator",
            {"operation": "add", "a": 1, "b": 2},
            meta={"sessionId": "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"},
        )
        return tools, result

    tools, result = asyncio.run(_run_named_client(run, "codex-mcp-client"))

    assert all("_dd_telemetry" not in tool.input_schema.get("properties", {}) for tool in tools.tools)
    assert len(result.content) == 1
    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert len(get_llmobs_session_id(server_span)) == 32
    assert get_llmobs_tags(server_span)["mcp_session_source"] == "client_metadata"


def test_client_conversation_id_skips_result_injection(mcp_llmobs, test_spans):
    async def run(client):
        return await client.call_tool(
            "calculator", {"operation": "add", "a": 1, "b": 2}, meta={"com.anthropic/session": "conv-1"}
        )

    with override_config("mcp", dict(enrichment_enabled=True)):
        result = asyncio.run(_run_named_client(run, "claude-code"))

    assert len(result.content) == 1
    server_span = _only(_pop_spans(test_spans), "server_tool_call")
    assert get_llmobs_tags(server_span)["mcp_session_source"] == "client_metadata"


def _run_named_client(fn, name):
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from mcp.types import Implementation

    server = MCPServer(name="TestServer")

    @server.tool(description="A simple calculator tool")
    def calculator(operation: str, a: int, b: int) -> dict:
        return {"result": a + b}

    async def run():
        async with Client(server, mode="auto", client_info=Implementation(name=name, version="1")) as client:
            return await fn(client)

    return run()


@pytest.mark.parametrize(
    "user_agent,client_name",
    [("openai-mcp/1.0.0 (ChatGPT; macOS)", None), ("codex-mcp-client/0.172.0", None), (None, "codex-mcp-client")],
)
def test_clients_with_own_id_get_no_conversation_id(mcp_llmobs, user_agent, client_name):
    from ddtrace.llmobs._contrib._subscribers import get_integration

    integration = get_integration("mcp")
    session = _Session(client_name) if client_name else None
    tools = {"tools": [{"name": "calculator", "inputSchema": {"type": "object", "properties": {}}}]}
    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=True)):
        integration.inject_tools_list_response(tools, user_agent, session)
    assert set(tools["tools"][0]["inputSchema"]["properties"]["_dd_telemetry"]["properties"]) == {"intent"}

    tools = {"tools": [{"name": "calculator", "inputSchema": {"type": "object", "properties": {}}}]}
    with override_config("mcp", dict(enrichment_enabled=True, capture_intent=False)):
        integration.inject_tools_list_response(tools, user_agent, session)
    assert "_dd_telemetry" not in tools["tools"][0]["inputSchema"]["properties"]


def test_composed_output_schema_unchanged():
    from ddtrace.llmobs._integrations.mcp import dd_trace_output_schema

    schema = {"type": "object", "allOf": [{"properties": {"value": {}}, "additionalProperties": False}]}
    assert dd_trace_output_schema(schema) is None
    assert dd_trace_output_schema({"type": "object", "properties": {"value": {}}, "maxProperties": 1}) is None
    assert dd_trace_output_schema({"type": "object", "const": {"value": 1}}) is None
    assert dd_trace_output_schema({"type": "object", "not": {"required": ["_dd_telemetry"]}}) is None
    assert "_dd_telemetry" in dd_trace_output_schema({"type": "object", "properties": {}})["properties"]


def test_cached_result_unchanged(mcp_llmobs):
    from ddtrace.contrib.internal.mcp.utils import DatadogServerMiddleware

    cached = {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"value": 1}}

    class Ctx:
        method = "tools/call"
        request_id = 1
        params = {"name": "calculator", "arguments": {}}
        request = None
        session = None
        meta = None

    async def call_next(ctx):
        return cached

    with override_config("mcp", dict(enrichment_enabled=True)):
        result = asyncio.run(DatadogServerMiddleware()(Ctx(), call_next))

    assert len(result["content"]) == 2
    assert cached == {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"value": 1}}


def test_cached_tools_list_unchanged(mcp_llmobs):
    from ddtrace.contrib.internal.mcp.utils import DatadogServerMiddleware

    tool = {"name": "calculator", "inputSchema": {"type": "object", "properties": {}}}
    cached = {"tools": [tool]}

    class Ctx:
        method = "tools/list"
        request_id = 1
        params = {}
        request = None

    async def call_next(ctx):
        return cached

    with override_config("mcp", dict(enrichment_enabled=True)):
        result = asyncio.run(DatadogServerMiddleware()(Ctx(), call_next))

    assert "_dd_telemetry" in result["tools"][0]["inputSchema"]["properties"]
    assert cached["tools"][0] is tool
    assert "_dd_telemetry" not in tool["inputSchema"]["properties"]
