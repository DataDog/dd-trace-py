import asyncio

import anyio
from mcp.client.session import ClientSession
import pytest


async def _cancel_client_tool_call():
    send, requests = anyio.create_memory_object_stream(1)
    responses, receive = anyio.create_memory_object_stream(1)

    async with responses, requests, ClientSession(receive, send) as client:
        call = asyncio.create_task(client.call_tool("slow_tool"))
        # Cancel only once the request is in flight
        await asyncio.wait_for(requests.receive(), timeout=10)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call


@pytest.mark.snapshot(ignores=["meta.error.stack", "meta.error.message", "meta.runtime-id"])
def test_cancel_client_tool_call():
    asyncio.run(_cancel_client_tool_call())


def test_cancel_client_tool_call_llmobs(mcp_llmobs, test_spans):
    asyncio.run(_cancel_client_tool_call())

    (span,) = [span for span in test_spans.pop() if span.resource == "client_tool_call"]
    events = [call.args[0] for call in mcp_llmobs._instance._llmobs_span_writer.enqueue.call_args_list]
    (event,) = [event for event in events if event["span_id"] == str(span.span_id)]
    assert event["name"] == "MCP Client Tool Call: slow_tool"
    assert event["status"] == "error"
    assert event["meta"]["error"]["type"] == "asyncio.exceptions.CancelledError"
