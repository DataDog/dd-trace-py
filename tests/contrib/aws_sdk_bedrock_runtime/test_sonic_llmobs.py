import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextlib import nullcontext
from contextvars import Context as ExecutionContext
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import aws_sdk_bedrock_runtime
from aws_sdk_bedrock_runtime.client import AsyncBedrockRuntimeClient
from aws_sdk_bedrock_runtime.models import InvokeModelWithBidirectionalStreamOperationInput
import pytest
from smithy_core.aio.eventstream import DuplexEventStream

from ddtrace import config
from ddtrace import patch as patch_integrations
from ddtrace._trace._registration import SPAN_SUBSCRIBERS
from ddtrace._trace.sampler import DatadogSampler
from ddtrace._trace.sampling_rule import SamplingRule
from ddtrace.contrib.internal.aws_sdk_bedrock_runtime._stream import DuplexProxy
from ddtrace.contrib.internal.aws_sdk_bedrock_runtime._stream import InputProxy
from ddtrace.contrib.internal.aws_sdk_bedrock_runtime._stream import OutputProxy
from ddtrace.contrib.internal.aws_sdk_bedrock_runtime.patch import unpatch
from ddtrace.contrib.internal.futures.patch import patch as patch_futures
from ddtrace.contrib.internal.futures.patch import unpatch as unpatch_futures
from ddtrace.internal import core
from ddtrace.internal.core.span_lifecycle import SpanContextTagExclusion
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._constants import PROPAGATED_LLMOBS_TRACE_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_ML_APP_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_NAME_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_SAMPLE_RATE
from ddtrace.llmobs._constants import PROPAGATED_SAMPLING_DECISION
from ddtrace.llmobs._constants import SUBJECT_IDENTIFIER_TAG
from ddtrace.llmobs._constants import LLMObsExportMode
from ddtrace.llmobs._integrations import aws_sdk_bedrock_runtime as sonic_integration
from ddtrace.llmobs._integrations import aws_sdk_bedrock_runtime_utils as sonic_module
from ddtrace.llmobs._integrations.aws_sdk_bedrock_runtime import AwsSdkBedrockRuntimeIntegration
from ddtrace.llmobs._integrations.aws_sdk_bedrock_runtime_utils import SonicState
from ddtrace.llmobs._routing import RoutingTarget
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._utils import get_llmobs_trace_id
from ddtrace.llmobs._writer import LLMObsSpanWriter
from ddtrace.trace import Context
from ddtrace.trace import TraceFilter
from tests.contrib.aws_sdk_bedrock_runtime.test_sonic import INPUT
from tests.contrib.aws_sdk_bedrock_runtime.test_sonic import MODEL
from tests.contrib.aws_sdk_bedrock_runtime.test_sonic import OUTPUT
from tests.contrib.aws_sdk_bedrock_runtime.test_sonic import MockReceiver
from tests.contrib.aws_sdk_bedrock_runtime.test_sonic import audio
from tests.contrib.aws_sdk_bedrock_runtime.test_sonic import event
from tests.utils import override_global_config


@pytest.fixture
def llmobs(monkeypatch, tracer, request):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(standalone_config, "apm_tracing_enabled", False)
    LLMObs.disable()
    with override_global_config(
        {"_llmobs_ml_app": "sonic-test", "_dd_api_key": "not-a-real-key", **getattr(request, "param", {})}
    ):
        LLMObs.enable(integrations_enabled=False, _tracer=tracer, agentless_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        monkeypatch.setattr(LLMObs._instance._llmobs_span_writer, "enqueue", MagicMock())
        patch_integrations(aws_sdk_bedrock_runtime=True)
        try:
            yield LLMObs._instance._llmobs_span_writer
        finally:
            unpatch()
            LLMObs.disable()


async def mock_stream(monkeypatch, events):
    publisher = SimpleNamespace(send=AsyncMock(), close=AsyncMock())
    receiver = MockReceiver(events + [None])
    future = asyncio.get_running_loop().create_future()
    future.set_result((None, receiver))
    stream = DuplexEventStream(input_stream=publisher, output_future=future)
    monkeypatch.setattr(aws_sdk_bedrock_runtime.client.RequestPipeline, "duplex_stream", AsyncMock(return_value=stream))
    return stream


def tool_request(tool_id, content_id=None, block_type="TOOL", **fields):
    content_id = tool_id if content_id is None else content_id
    return [
        event("contentStart", dict(fields, contentId=content_id, role="TOOL", type=block_type, completionId="shared")),
        event("toolUse", dict(fields, contentId=content_id, toolUseId=tool_id, toolName="lookup", content="{}")),
        event("contentEnd", dict(fields, contentId=content_id, stopReason="TOOL_USE")),
    ]


def tool_result(tool_id, **fields):
    return [
        event(
            "contentStart",
            dict(fields, contentName=tool_id, type="TOOL", toolResultInputConfiguration={"toolUseId": tool_id}),
        ),
        event("toolResult", dict(fields, contentName=tool_id, content='{"error":"application result"}')),
    ]


def serialized_tools(llmobs):
    payloads = json.loads(json.dumps([call.args[0] for call in llmobs.enqueue.call_args_list]))
    tools = [span for span in payloads if span["meta"]["span"]["kind"] == "tool"]
    by_id = {span["meta"]["metadata"]["tool_use_id"]: span for span in tools}
    assert len(by_id) == len(tools)
    return by_id


def assert_tool(span, root, start, duration, status):
    assert span["name"] == "lookup"
    assert span["parent_id"] == root["span_id"]
    assert span["trace_id"] == root["trace_id"]
    assert span["session_id"] == root["session_id"]
    assert span["start_ns"] == start
    assert span["duration"] == duration
    assert span["meta"]["metadata"]["tool_status"] == status
    assert "input" not in span["meta"]
    assert "output" not in span["meta"]


@pytest.mark.asyncio
async def test_patched_sdk_correlates_tool_results(monkeypatch, llmobs):
    clock = SimpleNamespace(wall=1_000_000_000, elapsed=1_000_000_000)
    monkeypatch.setattr(
        sonic_module, "time", SimpleNamespace(time_ns=lambda: clock.wall, monotonic_ns=lambda: clock.elapsed)
    )
    events = (
        tool_request("first", promptName="prompt", sessionId="tool-session")
        + tool_request("second", promptName="prompt")
        + tool_request("first", "duplicate", promptName="prompt")
        + tool_request([], "malformed", promptName="prompt")
        + tool_request("", "empty", promptName="prompt")
        + tool_request("wrong-prompt", promptName="different")
        + tool_request("non-tool-block", block_type="TEXT", promptName="prompt")
        + tool_request("empty-content-id", "", promptName="prompt")
    )
    await mock_stream(monkeypatch, events)
    async with AsyncBedrockRuntimeClient() as client, LLMObs.annotation_context(tags={"origin_context": "request"}):
        stream = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
        )
        await stream.input_stream.send(event("promptStart", {"promptName": "prompt"}))
        _, output = await stream.await_output()
        for index, expected in enumerate(events):
            clock.wall = clock.elapsed = 1_000_000_000 + index * 2_000_001
            assert await output.receive() == expected
        second_mapping, second_result = tool_result("second", promptName="prompt")
        first_mapping, first_result = tool_result("first", promptName="prompt")
        await stream.input_stream.send(first_result)  # No contentStart mapping yet.
        for item in tool_result("unknown", promptName="prompt"):
            await stream.input_stream.send(item)
        await stream.input_stream.send(
            event(
                "contentStart", {"contentName": "second", "toolResultInputConfiguration": None, "promptName": "prompt"}
            )
        )
        await stream.input_stream.send(second_result)
        await stream.input_stream.send(
            event(
                "contentStart",
                {
                    "contentName": "second",
                    "type": "TEXT",
                    "role": "USER",
                    "promptName": "prompt",
                    "toolResultInputConfiguration": {"toolUseId": "second"},
                },
            )
        )
        await stream.input_stream.send(second_result)
        await stream.input_stream.send(second_mapping)
        await stream.input_stream.send(tool_result("second", promptName="different")[1])
        clock.wall = clock.elapsed = 2_000_000_001
        await stream.input_stream.send(second_result)
        clock.wall = 1_000_000_000
        clock.elapsed = 3_000_000_003
        await stream.input_stream.send(first_mapping)
        await stream.input_stream.send(first_result)
        await stream.input_stream.send(first_result)
        assert not llmobs.enqueue.called
        await stream.input_stream.close()
        assert not llmobs.enqueue.called
        assert await output.receive() is None
        await stream.close()

    payloads = [call.args[0] for call in llmobs.enqueue.call_args_list]
    root = next(span for span in payloads if span["name"] == "nova sonic audio turn")
    tools = serialized_tools(llmobs)
    assert set(tools) == {"first", "second"}
    assert_tool(tools["first"], root, 1_002_000_001, 1_998_000_002, "result_sent")
    assert_tool(tools["second"], root, 1_008_000_004, 991_999_997, "result_sent")
    assert all("origin_context:request" in tool["tags"] for tool in tools.values())
    assert {span["name"] for span in payloads} == {"nova sonic audio turn", "nova sonic response", "lookup"}


def test_executor_handoff_preserves_tool_annotations_for_each_submission(monkeypatch, llmobs, tracer):
    async def run_tool(tool_id):
        events = tool_request(tool_id)
        await mock_stream(monkeypatch, events)
        async with AsyncBedrockRuntimeClient() as client:
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
            _, output = await stream.await_output()
            for expected in events:
                assert await output.receive() == expected
            for item in tool_result(tool_id):
                await stream.input_stream.send(item)
            assert await output.receive() is None
            await stream.close()

    patch_futures()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, tracer.trace("request") as parent:
            with LLMObs.annotation_context(tags={"origin_context": "submitter"}):
                pool.submit(asyncio.run, run_tool("annotated")).result(timeout=5)

                def submit_sibling():
                    # Share the APM baggage without joining the original annotation scope.
                    with tracer._activate_context(parent.context):
                        return pool.submit(asyncio.run, run_tool("sibling"))

                ExecutionContext().run(submit_sibling).result(timeout=5)
    finally:
        unpatch_futures()

    tools = serialized_tools(llmobs)
    assert "origin_context:submitter" in tools["annotated"]["tags"]
    assert "origin_context:submitter" not in tools["sibling"]["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, RuntimeError("send failed"), asyncio.CancelledError()])
async def test_patched_sdk_finalizes_incomplete_tool_once(monkeypatch, llmobs, failure):
    clock = SimpleNamespace(wall=1_000_000_000, elapsed=1_000_000_000)
    monkeypatch.setattr(
        sonic_module, "time", SimpleNamespace(time_ns=lambda: clock.wall, monotonic_ns=lambda: clock.elapsed)
    )
    events = tool_request("call", sessionId="unresolved-session")
    underlying = await mock_stream(monkeypatch, events)
    async with AsyncBedrockRuntimeClient() as client:
        stream = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
        )
        _, output = await stream.await_output()
        for expected in events:
            assert await output.receive() == expected
        mapping, result = tool_result("call")
        await stream.input_stream.send(mapping)
        await stream.input_stream.close()
        assert not llmobs.enqueue.called
        clock.wall = 500_000_000
        clock.elapsed = 3_000_000_000
        if failure is None:
            await output.close()
        else:
            underlying.input_stream.send.side_effect = failure
            with pytest.raises(type(failure)) as caught:
                await stream.input_stream.send(result)
            assert caught.value is failure
        await stream.close()
    payloads = [call.args[0] for call in llmobs.enqueue.call_args_list]
    root = next(span for span in payloads if span["name"] == "nova sonic audio turn")
    response = next(span for span in payloads if span["name"] == "nova sonic response")
    assert len(payloads) == 3
    assert not any("tool_results" in message for message in response["meta"]["input"]["messages"])
    assert_tool(serialized_tools(llmobs)["call"], root, 1_000_000_000, 2_000_000_000, "incomplete")


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_kind", [None, "workflow", "agent"])
@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize(
    "llmobs",
    [{"_llmobs_sampling_rules": '[{"tags":{"http.client_ip":"192.0.2.1"},"sample_rate":0.25},{"sample_rate":0.5}]'}],
    indirect=True,
)
async def test_late_tool_result_preserves_requesting_turn(monkeypatch, llmobs, tracer, caller_kind, routed):
    now = 1_000_000_000
    monkeypatch.setattr(sonic_module, "time", SimpleNamespace(time_ns=lambda: now, monotonic_ns=lambda: now))
    tool_spans = []
    start_span = AwsSdkBedrockRuntimeIntegration.start_span

    def record_tool_span(integration, name, kind, *args, **kwargs):
        span = start_span(integration, name, kind, *args, **kwargs)
        if kind == "tool":
            tool_spans.append(span)
        return span

    monkeypatch.setattr(AwsSdkBedrockRuntimeIntegration, "start_span", record_tool_span)
    tracer.set_tags({"usr.id": "tracer-default"})
    first = tool_request("late", sessionId="requesting-session") + tool_request("unresolved")
    second = [
        event("userSpeechStart", {"inputAudioOffsetMs": 100}),
        event("userSpeechEnd", {"inputAudioOffsetMs": 500}),
        event("contentStart", {"contentId": "next", "role": "ASSISTANT", "type": "TEXT", "completionId": "shared"}),
        event("textOutput", {"contentId": "next", "content": "next turn", "sessionId": "later-session"}),
    ]
    await mock_stream(monkeypatch, first + second)
    caller_route = LLMObs.routing_context(dd_api_key="requesting-key") if routed else nullcontext()
    provider = LLMObs._instance._llmobs_context_provider
    enrich_on_finish = caller_kind is None and not routed
    origin_tags = {"origin_context": "requesting-turn"}

    def process_span(span):
        if span.get_tag("span.kind") == "tool":
            with tracer._activate_context(Context()), LLMObs.routing_context(dd_api_key="processor-key"):
                with LLMObs.workflow(name="processor-workflow"):
                    pass
        return span

    LLMObs.register_processor(process_span)
    async with AsyncBedrockRuntimeClient() as client:
        with ExitStack() as stack:
            stack.enter_context(caller_route)
            if enrich_on_finish:
                request = stack.enter_context(tracer.trace("request"))
                request.set_tag("http.client_ip", "192.0.2.1")
                request.set_tag("usr.id", "requesting-user")
            caller = (
                stack.enter_context(getattr(LLMObs, caller_kind)(name="caller", agent_service="requesting-app"))
                if caller_kind
                else None
            )
            if caller is not None:
                caller.set_tag("usr.id", "requesting-user")
                caller.context._meta["_dd.p.snapshot_test"] = "original"
                # Seed an APM baggage ID that a later sibling scope can reuse.
                with LLMObs.annotation_context(tags={"expired_context": "unrelated"}):
                    pass
            stack.enter_context(LLMObs.annotation_context(tags=origin_tags))
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
            _, output = await stream.await_output()
            for expected in first:
                assert await output.receive() == expected
        origin_tags["origin_context"] = "reused-dictionary"
        now = 2_000_000_000
        with ExitStack() as sibling:
            if caller is not None:
                sibling.enter_context(tracer.start_span("sibling", child_of=caller.context, activate=True))
                sibling.enter_context(LLMObs.annotation_context(tags={"rollover_context": "unrelated"}))
            for expected in second:
                assert await output.receive() == expected
        root_call = next(
            call for call in llmobs.enqueue.call_args_list if call.args[0]["name"] == "nova sonic audio turn"
        )
        root = root_call.args[0]
        assert root["session_id"] == "requesting-session"
        assert not serialized_tools(llmobs)
        if caller is not None:
            caller.context._meta[PROPAGATED_PARENT_AGENT_NAME_KEY] = "a-later-apm-agent"
            caller.context._meta["_dd.p.snapshot_test"] = "updated"

        async def send_from_another_workflow():
            with ExitStack() as stack:
                stack.enter_context(LLMObs.routing_context(dd_api_key="sender-key"))
                routing = get_routing_context()
                if caller is not None:
                    # A different workflow may still share the original APM trace and its baggage.
                    stack.enter_context(tracer.start_span("sender-request", child_of=caller.context, activate=True))
                sender = stack.enter_context(
                    LLMObs.workflow(name="sender", agent_service="sender-app", session_id="sender-session")
                )
                stack.enter_context(LLMObs.annotation_context(tags={"sender_context": "unrelated"}))
                for item in tool_result("late"):
                    await stream.input_stream.send(item)
                assert provider.active() is sender
                assert tracer.current_span() is sender
                assert get_routing_context() is routing

        now = 4_000_000_000
        await asyncio.create_task(send_from_another_workflow())
        assert set(serialized_tools(llmobs)) == {"late"}
        now = 5_000_000_000
        assert await output.receive() is None
        await stream.close()

    tools = serialized_tools(llmobs)
    assert set(tools) == {"late", "unresolved"}
    assert_tool(tools["late"], root, 1_000_000_000, 3_000_000_000, "result_sent")
    assert_tool(tools["unresolved"], root, 1_000_000_000, 4_000_000_000, "incomplete")
    assert root["parent_id"] == (str(caller.span_id) if caller is not None else "undefined")
    roots = [call.args[0] for call in llmobs.enqueue.call_args_list if call.args[0]["name"] == "nova sonic audio turn"]
    assert len(roots) == 2
    assert roots[-1]["session_id"] == "later-session"
    assert (roots[-1]["trace_id"] == root["trace_id"]) == bool(caller_kind)
    expected_rate = "0.25" if enrich_on_finish else "0.5"
    for tool in tools.values():
        assert tool["_dd"]["sample_rate"] == root["_dd"]["sample_rate"] == expected_rate
        assert tool["_dd"]["sampling_decision"] == root["_dd"]["sampling_decision"]
        expected_app = "requesting-app" if caller_kind else "sonic-test"
        assert f"agent_service:{expected_app}" in tool["tags"]
        assert "sender_context:unrelated" not in tool["tags"]
        assert "rollover_context:unrelated" not in tool["tags"]
        assert "expired_context:unrelated" not in tool["tags"]
        assert "origin_context:requesting-turn" in tool["tags"]
        assert "origin_context:reused-dictionary" not in tool["tags"]
        assert tool.get("usr") == root.get("usr")
        if caller_kind == "agent":
            assert tool["meta"]["agent_attribution"]["pagent_span_id"] == str(caller.span_id)
            assert tool["meta"]["agent_attribution"]["pagent_name"] == "caller"
    if caller_kind or enrich_on_finish:
        assert root["usr"] == {"id": "requesting-user"}
    for span in tool_spans:
        assert span.get_tag(PROPAGATED_PARENT_AGENT_ID_KEY) is None
        assert span.get_tag(PROPAGATED_PARENT_AGENT_NAME_KEY) is None
        assert span.get_tag("usr.id") == "tracer-default"
        if caller is not None:
            assert span.get_tag("_dd.p.snapshot_test") == "original"
    tool_calls = [call for call in llmobs.enqueue.call_args_list if call.args[0]["meta"]["span"]["kind"] == "tool"]
    for call in [root_call] + tool_calls:
        assert list(call.args[1] if len(call.args) > 1 else []) == ([RoutingTarget("requesting-key")] if routed else [])
    processor_workflows = [
        call for call in llmobs.enqueue.call_args_list if call.args[0]["name"] == "processor-workflow"
    ]
    assert len(processor_workflows) == 2
    for call in processor_workflows:
        assert list(call.args[1]) == [RoutingTarget("processor-key")]
        assert not any(tag.startswith("origin_context:") for tag in call.args[0]["tags"])


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_kind", ["none", "apm", "workflow", "workflow_apm"])
async def test_patched_sdk_emits_real_llmobs_tree(monkeypatch, llmobs, tracer, parent_kind):
    events = [
        event("userSpeechStart", {"inputAudioOffsetMs": 100, "sessionId": "provider-session"}),
        event("userSpeechEnd", {"inputAudioOffsetMs": 500, "inputAudioDetectionOffsetMs": 750}),
        event(
            "contentStart",
            {
                "contentId": "user",
                "role": "USER",
                "type": "TEXT",
                "additionalModelFields": json.dumps({"generationStage": "FINAL"}),
            },
        ),
        event("textOutput", {"contentId": "user", "content": "hello"}),
        event("contentEnd", {"contentId": "user"}),
        event(
            "contentStart",
            {
                "contentId": "output",
                "role": "ASSISTANT",
                "type": "AUDIO",
                "audioOutputConfiguration": OUTPUT,
                "completionId": "shared",
            },
        ),
        event("audioOutput", {"contentId": "output", "content": base64.b64encode(bytes(4800)).decode()}),
        event("contentEnd", {"contentId": "output", "stopReason": "END_TURN"}),
        event(
            "contentStart",
            {
                "contentId": "text",
                "role": "ASSISTANT",
                "type": "TEXT",
                "additionalModelFields": json.dumps({"generationStage": "FINAL"}),
            },
        ),
        event("textOutput", {"contentId": "text", "content": "hi"}),
        event("contentEnd", {"contentId": "text", "stopReason": "END_TURN"}),
    ]
    await mock_stream(monkeypatch, events)
    with ExitStack() as stack:
        outer = stack.enter_context(LLMObs.workflow(name="application")) if "workflow" in parent_kind else None
        apm = stack.enter_context(tracer.trace("request")) if "apm" in parent_kind else None
        async with AsyncBedrockRuntimeClient() as client:
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
            assert isinstance(stream, DuplexProxy)
            # Receiver callbacks may run without the caller's active LLMObs context.
            provider = LLMObs._instance._llmobs_context_provider
            saved_context = provider.active()
            provider.activate(None)
            stack.callback(provider.activate, saved_context)
            await stream.input_stream.send(
                event(
                    "contentStart",
                    {
                        "contentName": "mic",
                        "role": "USER",
                        "type": "AUDIO",
                        "audioInputConfiguration": INPUT,
                    },
                )
            )
            await stream.input_stream.send(
                event(
                    "audioInput",
                    {
                        "contentName": "mic",
                        "content": base64.b64encode(bytes(32000)).decode(),
                    },
                )
            )
            await stream.input_stream.close()
            _, receiver = await stream.await_output()
            assert [received async for received in receiver] == events
            await stream.close()
    emitted = [call.args[0] for call in llmobs.enqueue.call_args_list]
    assert len(emitted) == (5 if outer is not None else 4)
    by_name = {span["name"]: span for span in emitted}
    root = by_name["nova sonic audio turn"]
    assert root["parent_id"] == (str(outer.span_id) if outer is not None else "undefined")
    if outer is not None:
        assert root["trace_id"] == by_name["application"]["trace_id"]
    if apm is not None:
        assert root["trace_id"] != f"{apm.trace_id:032x}"
        assert root["_dd"]["apm_trace_id"] == f"{apm.trace_id:032x}"

    assert root["session_id"] == "provider-session"
    for name in ("user speech", "nova sonic response", "agent speech"):
        child = by_name[name]
        assert child["parent_id"] == root["span_id"]
        assert child["trace_id"] == root["trace_id"]
        assert child["session_id"] == root["session_id"]
    response = by_name["nova sonic response"]
    assert response["meta"]["input"]["messages"][-1]["content"] == "hello"
    assert response["meta"]["output"]["messages"][0]["content"] == "hi"
    assert response["meta"]["input"]["messages"][-1]["audio_parts"][0]["mime_type"] == "audio/wav"
    assert response["meta"]["output"]["messages"][0]["audio_parts"][0]["mime_type"] == "audio/wav"


@pytest.mark.asyncio
@pytest.mark.parametrize("model,enabled", [(MODEL, False), ("amazon.nova-sonic-v1:0", True)])
async def test_unrelated_calls_remain_unwrapped(monkeypatch, llmobs, model, enabled):
    if not enabled:
        LLMObs.disable()
    underlying = await mock_stream(monkeypatch, [])
    async with AsyncBedrockRuntimeClient() as client:
        result = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=model)
        )
    assert result is underlying
    assert not llmobs.enqueue.called


@pytest.mark.asyncio
async def test_invoke_failure_emits_error_without_replacing_exception(monkeypatch, llmobs):
    original = RuntimeError("connection failed")
    monkeypatch.setattr(
        aws_sdk_bedrock_runtime.client.RequestPipeline, "duplex_stream", AsyncMock(side_effect=original)
    )
    async with AsyncBedrockRuntimeClient() as client:
        with pytest.raises(RuntimeError) as caught:
            await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
    assert caught.value is original
    emitted = [call.args[0] for call in llmobs.enqueue.call_args_list]
    assert len(emitted) == 2
    assert all(span["status"] == "error" for span in emitted)
    response = next(span for span in emitted if span["name"] == "nova sonic response")
    assert response["metrics"] == {}
    assert response["meta"]["input"]["messages"][0]["content"] == ""
    assert response["meta"]["output"]["messages"][0]["content"] == ""


@pytest.mark.asyncio
async def test_observer_registration_follows_enable_disable(monkeypatch, llmobs, tracer):
    event_name = "aws_sdk_bedrock_runtime.bidirectional_stream"
    assert core.has_listeners(event_name)
    LLMObs.disable()
    assert not core.has_listeners(event_name)
    underlying = await mock_stream(monkeypatch, [])
    async with AsyncBedrockRuntimeClient() as client:
        request = InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
        assert await client.invoke_model_with_bidirectional_stream(request) is underlying
        # Patching before enable must begin observing later calls when LLMObs starts.
        LLMObs.enable(integrations_enabled=False, _tracer=tracer, agentless_enabled=False)
        LLMObs._instance._llmobs_span_writer.stop()
        monkeypatch.setattr(LLMObs._instance._llmobs_span_writer, "enqueue", MagicMock())
        assert core.has_listeners(event_name)
        result = await client.invoke_model_with_bidirectional_stream(request)
        assert isinstance(result, DuplexProxy)
        await result.close()
    LLMObs.disable()
    assert not core.has_listeners(event_name)


@pytest.mark.asyncio
async def test_observer_initialization_failure_preserves_sdk_result(monkeypatch, llmobs):
    underlying = await mock_stream(monkeypatch, [])
    monkeypatch.setattr(core, "dispatch_event", MagicMock(side_effect=RuntimeError("observer failed")))
    async with AsyncBedrockRuntimeClient() as client:
        result = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
        )
    assert result is underlying
    assert not llmobs.enqueue.called


def serialized_turn(llmobs, index=0):
    # Round-trip the writer payload, not Span internals, to assert the consumer contract.
    payloads = json.loads(json.dumps([call.args[0] for call in llmobs.enqueue.call_args_list]))
    roots = sorted((p for p in payloads if p["name"] == "nova sonic audio turn"), key=lambda p: p["start_ns"])
    root = roots[index]
    children = {
        p["name"]: p for p in payloads if p["parent_id"] == root["span_id"] and p["meta"]["span"]["kind"] != "tool"
    }
    assert set(children) == {"user speech", "nova sonic response", "agent speech"}
    assert root["meta"]["span"]["kind"] == "workflow"
    for child in children.values():
        assert child["trace_id"] == root["trace_id"]
        assert child["session_id"] == root["session_id"] == "review-session"
    response = children["nova sonic response"]
    assert response["meta"]["span"]["kind"] == "llm"
    assert all(children[name]["meta"]["span"]["kind"] == "workflow" for name in ("user speech", "agent speech"))
    for phase in (root, children["user speech"], children["agent speech"]):
        assert "audio_parts" not in json.dumps(phase["meta"])
    assert (
        children["agent speech"]["start_ns"]
        - (children["user speech"]["start_ns"] + children["user speech"]["duration"])
        == 500_000_000
    )
    assert response["meta"]["metadata"]["ttfa_boundary"] == "speech_end_event_receipt"
    return root, children, response


def speech_state(input_configuration=INPUT, *, parent=None):
    service = LLMObs._instance
    state = SonicState(
        AwsSdkBedrockRuntimeIntegration(config.aws_sdk_bedrock_runtime),
        MODEL,
        parent or Context(),
        service._llmobs_context_provider,
        capture_context=service._current_trace_context,
        apm_context_provider=service.tracer.context_provider,
    )
    state.sent(
        "contentStart",
        {"contentName": "mic", "role": "USER", "type": "AUDIO", "audioInputConfiguration": input_configuration},
        0,
    )
    state.sent(
        "audioInput", {"contentName": "mic", "content": base64.b64encode(b"\x01\x00" * 16000).decode()}, 1_000_000_000
    )
    state.received("userSpeechStart", {"inputAudioOffsetMs": 100, "sessionId": "review-session"}, 1_100_000_000)
    state.received("userSpeechEnd", {"inputAudioOffsetMs": 500}, 2_500_000_000)
    state.received(
        "contentStart",
        {"contentId": "output", "role": "ASSISTANT", "type": "AUDIO", "audioOutputConfiguration": OUTPUT},
        2_700_000_000,
    )
    return state


def output_chunk(state, now, samples=2400):
    state.received(
        "audioOutput", {"contentId": "output", "content": base64.b64encode(b"\x02\x00" * samples).decode()}, now
    )


@pytest.mark.parametrize(
    "llmobs",
    [{"_llmobs_sampling_rules": '[{"tags":{"http.client_ip":"192.0.2.1"},"sample_rate":1},{"sample_rate":0}]'}],
    indirect=True,
)
def test_completed_tool_preserves_turn_sampling_at_partial_flush_threshold(monkeypatch, llmobs, tracer):
    tracer._span_aggregator.partial_flush_enabled = True
    tracer._span_aggregator.partial_flush_min_spans = 4
    with tracer.trace("request") as parent:
        parent.set_tag("http.client_ip", "192.0.2.1")
    state = speech_state(parent=parent)
    now = 2_800_000_000
    monkeypatch.setattr(sonic_module, "time", SimpleNamespace(time_ns=lambda: now, monotonic_ns=lambda: now))
    for item in tool_request("sampled"):
        state.observe(item)
    for item in tool_result("sampled"):
        state.observe(item, outbound=True)
    now = 3_000_000_000
    output_chunk(state, now)
    state.finish()

    root, phases, _ = serialized_turn(llmobs)
    tool = serialized_tools(llmobs)["sampled"]
    assert_tool(tool, root, 2_800_000_000, 0, "result_sent")
    assert "http.client_ip:192.0.2.1" in root["tags"]
    for span in (root, tool, *phases.values()):
        assert span["_dd"]["sample_rate"] == "1"
        assert span["_dd"]["sampling_decision"] == "1"


def test_completed_tool_is_filtered_with_the_apm_turn(monkeypatch, llmobs, tracer):
    chunks = []

    class FilterTurn(TraceFilter):
        def process_trace(self, trace):
            chunks.append(trace)
            if any(span.name == "nova sonic audio turn" for span in trace):
                return None
            return trace

    monkeypatch.setattr(tracer._span_aggregator, "partial_flush_enabled", False)
    monkeypatch.setattr(tracer._span_aggregator, "user_processors", [FilterTurn()])
    state = speech_state()
    for item in tool_request("filtered"):
        state.observe(item)
    for item in tool_result("filtered"):
        state.observe(item, outbound=True)
    output_chunk(state, 3_000_000_000)
    state.finish()

    assert len(chunks) == 1
    spans = {span.name: span for span in chunks[0]}
    assert spans["lookup"]._parent is spans["nova sonic audio turn"]
    assert not spans["lookup"]._is_top_level
    assert not llmobs.enqueue.called


@pytest.mark.parametrize("scenario", ["routed", "apm-discard", "late-apm-discard", "initializer-error"])
def test_tool_export_after_turn_flush(monkeypatch, llmobs, tracer, scenario):
    discard = scenario in ("apm-discard", "late-apm-discard")
    aggregator = tracer._span_aggregator
    monkeypatch.setattr(aggregator, "partial_flush_enabled", True)
    monkeypatch.setattr(aggregator, "partial_flush_min_spans", 4)
    monkeypatch.setattr(standalone_config, "apm_tracing_enabled", True)
    monkeypatch.setattr(aggregator.writer, "write", MagicMock())
    with tracer.trace("request") as parent:
        parent.context._meta[PROPAGATED_PARENT_AGENT_NAME_KEY] = "inbound-agent"
        parent.context._meta["_dd.p.other"] = "apm-value"
    aggregator.writer.write.reset_mock()

    state = speech_state(parent=parent)
    if discard:
        # The previous request already finished. Clear its decision so the turn can sample.
        parent.context.sampling_priority = None
        monkeypatch.setattr(
            aggregator.sampling_processor,
            "sampler",
            DatadogSampler(rules=[SamplingRule(sample_rate=0.0, discard=True)]),
        )
        monkeypatch.setattr(LLMObs._instance, "_export_mode", LLMObsExportMode.APM_AGENT)
    else:
        core.reset_listeners(SpanContextTagExclusion.event_name)
        SPAN_SUBSCRIBERS.register()
        with LLMObs.routing_context(dd_api_key="requesting-key"):
            state.routing_context = get_routing_context()
        if scenario == "initializer-error":
            state.integration.initialize_tool_span = MagicMock(side_effect=RuntimeError("initialization failed"))

    for item in tool_request("call"):
        state.observe(item)
    output_chunk(state, 3_000_000_000)
    if scenario == "late-apm-discard":
        state._emit(state.current, 3_100_000_000)
        assert not aggregator._traces
        assert not serialized_tools(llmobs)
    for item in tool_result("call"):
        state.observe(item, outbound=True)
    state.finish()

    root, _, _ = serialized_turn(llmobs)
    tools = serialized_tools(llmobs)
    if scenario == "initializer-error":
        assert not tools
        chunks = [call.args[0] for call in aggregator.writer.write.call_args_list]
        assert [len(chunk) for chunk in chunks] == [4, 1]
        apm_tool = chunks[1][0]
        assert apm_tool.parent_id == chunks[0][0].span_id
        assert apm_tool.span_type is None
        assert apm_tool._get_struct_tag(LLMOBS_STRUCT.KEY) is None
        assert apm_tool.get_metric(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY) == 1
        assert apm_tool.get_tag(PROPAGATED_PARENT_AGENT_NAME_KEY) is None
        assert apm_tool.get_tag("_dd.p.other") == "apm-value"
        return
    tool = tools["call"]
    assert tool["parent_id"] == root["span_id"]
    assert tool["_dd"]["sampling_decision"] == root["_dd"]["sampling_decision"]
    if discard:
        aggregator.writer.write.assert_not_called()
    else:
        chunks = [call.args[0] for call in aggregator.writer.write.call_args_list]
        assert [len(chunk) for chunk in chunks] == [4, 1]
        apm_tool = chunks[1][0]
        assert apm_tool.name == "lookup"
        assert apm_tool.get_metric(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY) == 1
        assert apm_tool.parent_id == chunks[0][0].span_id
        assert apm_tool.get_tag(PROPAGATED_PARENT_AGENT_NAME_KEY) is None
        assert apm_tool.get_tag("_dd.p.other") == "apm-value"


@pytest.mark.parametrize("explicit_subject", [None, "custom-subject"])
def test_late_tool_subject_is_visible_to_span_processor(monkeypatch, llmobs, tracer, explicit_subject):
    seen = []

    def filter_tool(span):
        if span.get_tag("span.kind") == "tool":
            subject = span.get_tag(SUBJECT_IDENTIFIER_TAG)
            seen.append(subject)
            if subject == (explicit_subject or "captured-user"):
                return None
        return span

    LLMObs.register_processor(filter_tool)
    if explicit_subject:
        start_span = AwsSdkBedrockRuntimeIntegration.start_span

        def start_with_subject(integration, name, kind, *args, **kwargs):
            span = start_span(integration, name, kind, *args, **kwargs)
            if kind == "tool":
                LLMObs.annotate(span, tags={SUBJECT_IDENTIFIER_TAG: explicit_subject})
            return span

        monkeypatch.setattr(AwsSdkBedrockRuntimeIntegration, "start_span", start_with_subject)

    with tracer.trace("request") as parent:
        parent.set_tag("usr.id", "captured-user")
    state = speech_state(parent=parent)
    for item in tool_request("late"):
        state.observe(item)
    output_chunk(state, 3_000_000_000)
    state._emit(state.current, 3_100_000_000)
    assert len(serialized_tools(llmobs)) == 0

    parent.set_tag("usr.id", "new-user")
    for item in tool_result("late"):
        state.observe(item, outbound=True)
    state.finish()

    assert seen == [explicit_subject or "captured-user"]
    assert not serialized_tools(llmobs)


@pytest.mark.parametrize("gap_seconds,limit", [(1, None), (40, None), (70, None), (0, 6000)])
def test_serialized_audio_placement_and_overflow(monkeypatch, llmobs, gap_seconds, limit):
    if limit is not None:
        monkeypatch.setattr(sonic_module, "MAX_AUDIO", limit)
    state = speech_state()
    output_chunk(state, 3_000_000_000)
    # The second chunk queues after the first, even though it arrives before playback ends.
    output_chunk(state, 3_050_000_000)
    last_start = 3_200_000_000 + gap_seconds * 1_000_000_000
    if gap_seconds:
        # A tool round-trip stays in this logical turn; its silence is real elapsed time.
        state.received("contentStart", {"contentId": "tool", "role": "ASSISTANT", "type": "TOOL"}, 3_100_000_000)
        state.received(
            "toolUse",
            {"contentId": "tool", "toolUseId": "tool-1", "toolName": "lookup", "content": "{}"},
            3_150_000_000,
        )
        state.sent(
            "contentStart",
            {"contentName": "result", "role": "TOOL", "toolResultInputConfiguration": {"toolUseId": "tool-1"}},
            last_start - 2,
        )
        state.sent("toolResult", {"contentName": "result", "content": "done"}, last_start - 1)
    output_chunk(state, last_start)
    state.received("contentEnd", {"contentId": "output", "stopReason": "END_TURN"}, last_start + 10_000_000)
    state.finish()
    root, phases, response = serialized_turn(llmobs)
    inputs = response["meta"]["input"]["messages"]
    if limit is None:
        assert audio(inputs[0]) == (16000, b"\x01\x00" * 6400)
    if gap_seconds:
        assert inputs[1]["tool_results"][0]["tool_id"] == "tool-1"
        assert "audio_parts" not in inputs[1]
    agent = phases["agent speech"]
    assert agent["duration"] == last_start + 100_000_000 - agent["start_ns"]
    assert root["start_ns"] + root["duration"] == last_start + 100_000_000
    message = response["meta"]["output"]["messages"][0]
    if gap_seconds == 70 or limit is not None:
        assert "audio_parts" not in message
        assert response["meta"]["metadata"]["output_audio_omitted_reason"] == "retention_limit"
    else:
        rate, pcm = audio(message)
        assert rate == 24000
        assert pcm == b"\x02\x00" * 4800 + bytes(gap_seconds * 48000) + b"\x02\x00" * 2400
        assert len(pcm) * 1_000_000_000 // (2 * rate) == agent["duration"]
    assert len(json.dumps(response).encode()) < 4 * 1024 * 1024 + 8192


def test_tool_emission_failure_preserves_audio_and_other_tool_spans(monkeypatch, llmobs):
    state = speech_state()
    annotate = sonic_integration._annotate_llmobs_span_data
    attempts = 0

    def fail_first_tool(span, **kwargs):
        nonlocal attempts
        if kwargs.get("kind") == "tool":
            attempts += 1
            if attempts == 1:
                raise RuntimeError("tool telemetry failed")
        return annotate(span, **kwargs)

    monkeypatch.setattr(sonic_integration, "_annotate_llmobs_span_data", fail_first_tool)
    now = 2_800_000_000
    monkeypatch.setattr(sonic_module, "time", SimpleNamespace(time_ns=lambda: now, monotonic_ns=lambda: now))
    for tool_id in ("failed-telemetry", "other-call"):
        for item in tool_request(tool_id):
            state.observe(item)
        for item in tool_result(tool_id):
            state.observe(item, outbound=True)
    output_chunk(state, 3_000_000_000)
    now = 3_100_000_000
    state.finish()
    state.finish()
    root, _, response = serialized_turn(llmobs)
    assert audio(response["meta"]["output"]["messages"][0]) == (24000, b"\x02\x00" * 2400)
    assert len(response["meta"]["output"]["messages"][0]["tool_calls"]) == 2
    assert attempts == 2
    tools = serialized_tools(llmobs)
    assert set(tools) == {"other-call"}
    assert_tool(tools["other-call"], root, 2_800_000_000, 0, "result_sent")


@pytest.mark.parametrize("fields", [{"generationStage": "FINAL"}, "broken{", '["FINAL"]', '"FINAL"', None])
def test_serialized_content_metadata_fallback(llmobs, fields):
    state = speech_state()
    # Invalid optional metadata must not discard an audio block or its timing.
    state.received(
        "contentStart",
        {
            "contentId": "metadata-audio",
            "type": "AUDIO",
            "role": "ASSISTANT",
            "additionalModelFields": fields,
            "audioOutputConfiguration": OUTPUT,
        },
        2_800_000_000,
    )
    state.received(
        "audioOutput",
        {"contentId": "metadata-audio", "content": base64.b64encode(b"\x02\x00" * 2400).decode()},
        3_000_000_000,
    )
    state.received("contentEnd", {"contentId": "metadata-audio", "stopReason": "END_TURN"}, 3_020_000_000)
    state.received(
        "contentStart",
        {"contentId": "text", "type": "TEXT", "role": "ASSISTANT", "additionalModelFields": fields},
        3_030_000_000,
    )
    state.received("textOutput", {"contentId": "text", "content": "retained text"}, 3_040_000_000)
    state.received("contentEnd", {"contentId": "text"}, 3_050_000_000)
    state.finish()
    _, _, response = serialized_turn(llmobs)
    message = response["meta"]["output"]["messages"][0]
    assert message["content"] == "retained text"
    assert audio(message) == (24000, b"\x02\x00" * 2400)


def test_serialized_interruption_ends_before_next_turn(monkeypatch, llmobs):
    state = speech_state()
    output_chunk(state, 3_000_000_000, samples=48000)
    now = 3_100_000_000
    monkeypatch.setattr(sonic_module, "time", SimpleNamespace(time_ns=lambda: now, monotonic_ns=lambda: now))
    for item in tool_request("barge-in"):
        state.observe(item)
    state.received("contentEnd", {"contentId": "output", "stopReason": "INTERRUPTED"}, 3_250_000_000)
    state.received("userSpeechStart", {"inputAudioOffsetMs": 600}, 3_300_000_000)
    now = 3_350_000_000
    for item in tool_result("barge-in"):
        state.observe(item, outbound=True)
    # A decoded FINAL stage arriving after barge-in still belongs to the interrupted turn.
    state.received(
        "contentStart",
        {
            "contentId": "late",
            "type": "TEXT",
            "role": "ASSISTANT",
            "additionalModelFields": {"generationStage": "FINAL"},
        },
        3_400_000_000,
    )
    state.received("textOutput", {"contentId": "late", "content": "late final"}, 3_450_000_000)
    state.received("contentEnd", {"contentId": "late"}, 3_500_000_000)
    state.received("userSpeechEnd", {"inputAudioOffsetMs": 900}, 8_000_000_000)
    state.received(
        "contentStart",
        {"contentId": "next", "type": "AUDIO", "role": "ASSISTANT", "audioOutputConfiguration": OUTPUT},
        8_100_000_000,
    )
    root, phases, response = serialized_turn(llmobs)
    for span in (root, response, phases["agent speech"]):
        assert span["start_ns"] + span["duration"] == 3_250_000_000
    assert response["meta"]["metadata"]["partial"]
    assert response["meta"]["metadata"]["interrupted"]
    assert response["meta"]["output"]["messages"][0]["content"] == "late final"
    assert response["meta"]["output"]["messages"][0]["tool_calls"][0]["tool_id"] == "barge-in"
    assert audio(response["meta"]["input"]["messages"][0]) == (16000, b"\x01\x00" * 6400)
    assert audio(response["meta"]["output"]["messages"][0]) == (24000, b"\x02\x00" * 6000)
    state.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["body", "cleanup", "cancelled", "suppressed", "clean"])
async def test_serialized_input_context_exit(llmobs, failure):
    state = speech_state()
    output_chunk(state, 3_000_000_000)
    error = asyncio.CancelledError() if failure == "cancelled" else RuntimeError("input context failed")
    sender = MagicMock()
    sender.__aenter__ = AsyncMock(return_value=sender)
    sender.__aexit__ = AsyncMock(
        return_value=failure == "suppressed", side_effect=error if failure == "cleanup" else None
    )
    proxy = InputProxy(sender, state)
    if failure in ("body", "cancelled", "cleanup"):
        with pytest.raises(type(error)) as caught:
            async with proxy:
                if failure != "cleanup":
                    raise error
        assert caught.value is error
    else:
        async with proxy:
            if failure == "suppressed":
                raise error
    if failure == "clean":
        assert not llmobs.enqueue.called
        assert not state.closed
        state.received("contentEnd", {"contentId": "output", "stopReason": "END_TURN"}, 3_050_000_000)
        state.finish()
    _, phases, _ = serialized_turn(llmobs)
    assert all(p["status"] == ("ok" if failure == "clean" else "error") for p in phases.values())
    count = llmobs.enqueue.call_count
    state.finish()
    assert llmobs.enqueue.call_count == count


@pytest.mark.parametrize("capture_name,turn_count", [("voice-session-1", 5), ("voice-session-2", 6)])
def test_serialized_capture_turn_contract(monkeypatch, llmobs, capture_name, turn_count):
    with gzip.open(Path(__file__).parent / "fixtures" / (capture_name + ".json.gz"), "rt") as source:
        capture = json.load(source)
    state = SonicState(
        AwsSdkBedrockRuntimeIntegration(config.aws_sdk_bedrock_runtime),
        MODEL,
        Context(),
        LLMObs._instance._llmobs_context_provider,
    )
    now = [1_000_000_000]
    monkeypatch.setattr(sonic_module.time, "time_ns", lambda: now[0])
    speech_ends, audio_starts, interruptions = [], [], []
    for record in capture["events"]:
        now[0] = 1_000_000_000 + record["at_ns"]
        for name, original in record["event"].items():
            data = dict(original)
            if "audio_bytes" in record:
                data["content"] = base64.b64encode(bytes(record["audio_bytes"])).decode()
            if record["direction"] == "inbound":
                if name == "userSpeechEnd":
                    speech_ends.append(now[0])
                elif name == "audioOutput":
                    audio_starts.append(now[0])
                elif name == "contentEnd" and data.get("stopReason") == "INTERRUPTED":
                    interruptions.append(now[0])
                elif name == "textOutput" and data.get("content") == '{"interrupted":true}':
                    interruptions.append(now[0])
            state.observe(event(name, data), outbound=record["direction"] == "outbound")
    state.finish()
    payloads = json.loads(json.dumps([call.args[0] for call in llmobs.enqueue.call_args_list]))
    roots = sorted((p for p in payloads if p["name"] == "nova sonic audio turn"), key=lambda p: p["start_ns"])
    assert len(roots) == turn_count
    assert len(payloads) == turn_count * 4
    assert len({p["session_id"] for p in payloads}) == 1
    responses = [p for p in payloads if p["name"] == "nova sonic response"]
    final_usage = [r["event"]["usageEvent"] for r in capture["events"] if "usageEvent" in r["event"]][-1]
    for direction in ("input", "output"):
        audio_key = direction + "_audio_tokens"
        assert (
            sum(p["metrics"][audio_key] for p in responses)
            == final_usage["details"]["total"][direction]["speechTokens"]
        )
        assert all(0 <= p["metrics"][audio_key] <= p["metrics"][direction + "_tokens"] for p in responses)
    for direction in ("input", "output"):
        text_key = direction + "_text_tokens"
        assert (
            sum(p["metrics"][text_key] for p in responses) == final_usage["details"]["total"][direction]["textTokens"]
        )
    assert sum(p["metrics"]["total_tokens"] for p in responses) == capture["input_tokens"] + capture["output_tokens"]
    for index, root in enumerate(roots):
        children = {p["name"]: p for p in payloads if p["parent_id"] == root["span_id"]}
        assert set(children) == {"user speech", "nova sonic response", "agent speech"}
        assert all(p["trace_id"] == root["trace_id"] for p in children.values())
        user, agent, response = (children[n] for n in ("user speech", "agent speech", "nova sonic response"))
        user_end = user["start_ns"] + user["duration"]
        assert agent["start_ns"] in audio_starts
        expected_user_end = max(t for t in speech_ends if t <= agent["start_ns"])
        assert user_end == pytest.approx(expected_user_end, abs=1)
        assert agent["start_ns"] - user_end == pytest.approx(agent["start_ns"] - expected_user_end, abs=1)
        metadata = response["meta"]["metadata"]
        assert metadata["ttfa_boundary"] == "speech_end_event_receipt"
        input_rate, input_pcm = audio(response["meta"]["input"]["messages"][-1])
        windows = metadata["speech_windows"]
        assert len(input_pcm) == int((windows[-1]["end_ms"] - windows[0]["start_ms"]) * input_rate / 1000) * 2
        output_rate, output_pcm = audio(response["meta"]["output"]["messages"][0])
        # Each PCM chunk rounds to whole nanoseconds; allow sub-microsecond accumulation.
        assert agent["duration"] == pytest.approx(len(output_pcm) * 1e9 / (2 * output_rate), abs=1000)
        assert root["start_ns"] + root["duration"] == pytest.approx(
            max(p["start_ns"] + p["duration"] for p in children.values()), abs=1
        )
        if metadata["interrupted"] and metadata["partial"]:
            cutoff = min(t for t in interruptions if t >= agent["start_ns"])
            assert response["start_ns"] + response["duration"] == pytest.approx(cutoff, abs=1)
            if index + 1 < len(roots):
                next_response = next(
                    p
                    for p in payloads
                    if p["name"] == "nova sonic response" and p["parent_id"] == roots[index + 1]["span_id"]
                )
                assert response["start_ns"] + response["duration"] < next_response["start_ns"]


def test_serialized_shared_payload_budget_keeps_timing(monkeypatch, llmobs):
    monkeypatch.setattr(sonic_module, "LLMOBS_AUDIO_INLINE_MAX_BYTES", 22000)
    state = speech_state()
    output_chunk(state, 3_000_000_000)
    state.received("contentEnd", {"contentId": "output", "stopReason": "END_TURN"}, 3_050_000_000)
    state.finish()
    _, _, response = serialized_turn(llmobs)
    assert audio(response["meta"]["input"]["messages"][-1]) == (16000, b"\x01\x00" * 6400)
    assert "audio_parts" not in response["meta"]["output"]["messages"][0]
    assert response["meta"]["metadata"]["output_audio_omitted_reason"] == "payload_limit"


def test_serialized_invalid_input_retains_provider_speech_boundaries(llmobs):
    state = speech_state(dict(INPUT, sampleSizeBits=8))
    output_chunk(state, 3_000_000_000)
    state.received("contentEnd", {"contentId": "output", "stopReason": "END_TURN"}, 3_050_000_000)
    state.finish()
    _, _, response = serialized_turn(llmobs)
    assert "audio_parts" not in response["meta"]["input"]["messages"][-1]
    assert audio(response["meta"]["output"]["messages"][0]) == (24000, b"\x02\x00" * 2400)


@pytest.mark.parametrize("late_chunk", ["valid", "invalid_base64", "odd_bytes", "changed_rate", "unsupported_format"])
def test_serialized_late_audio_preserves_interrupted_turn(llmobs, late_chunk):
    state = speech_state()
    output_chunk(state, 3_000_000_000, samples=48000)
    state.received(
        "contentStart",
        {
            "contentId": "control",
            "type": "TEXT",
            "role": "ASSISTANT",
            "additionalModelFields": {"generationStage": "FINAL"},
        },
        3_200_000_000,
    )
    state.received("textOutput", {"contentId": "control", "content": '{"interrupted":true}'}, 3_250_000_000)
    configuration = dict(OUTPUT)
    raw = b"\x03\x00" * 2400
    if late_chunk == "changed_rate":
        configuration["sampleRateHertz"] = 48000
    elif late_chunk == "unsupported_format":
        configuration["mediaType"] = "audio/mpeg"
    elif late_chunk == "odd_bytes":
        raw = b"odd"
    content = "invalid!" if late_chunk == "invalid_base64" else base64.b64encode(raw).decode()
    state.received(
        "contentStart",
        {"contentId": "late-audio", "type": "AUDIO", "role": "ASSISTANT", "audioOutputConfiguration": configuration},
        3_300_000_000,
    )
    state.received("audioOutput", {"contentId": "late-audio", "content": content}, 3_350_000_000)
    state.finish()
    root, phases, response = serialized_turn(llmobs)
    for span in (root, phases["agent speech"], response):
        assert span["start_ns"] + span["duration"] == 3_250_000_000
    message = response["meta"]["output"]["messages"][0]
    assert audio(message) == (24000, b"\x02\x00" * 6000)
    metadata = response["meta"]["metadata"]
    assert metadata["interrupted"]
    assert "output_audio_omitted_reason" not in metadata
    assert metadata["generated_output_bytes"] == 96000 + (0 if late_chunk == "invalid_base64" else len(raw))


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_kind", ["workflow", "agent"])
@pytest.mark.parametrize("llmobs", [{"_llmobs_sampling_rules": '[{"sample_rate":0.5}]'}], indirect=True)
async def test_caller_snapshot_survives_export_and_restores_receiver(monkeypatch, llmobs, tracer, caller_kind):
    events = [
        event("contentStart", {"contentId": "answer", "role": "ASSISTANT", "type": "TEXT"}),
        event("textOutput", {"contentId": "answer", "content": "answer"}),
        event("contentEnd", {"contentId": "answer"}),
    ]
    await mock_stream(monkeypatch, events)
    async with AsyncBedrockRuntimeClient() as client:
        with getattr(LLMObs, caller_kind)(name="caller", agent_service="tenant-a") as caller:
            expected_trace = get_llmobs_trace_id(caller)
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
        assert caller._get_struct_tag(LLMOBS_STRUCT.KEY) is None
        caller_event = next(call.args[0] for call in llmobs.enqueue.call_args_list if call.args[0]["name"] == "caller")
        with LLMObs.workflow(name="receiver", agent_service="tenant-b") as receiver:
            provider = LLMObs._instance._llmobs_context_provider
            _, output = await stream.await_output()
            assert [item async for item in output] == events
            assert provider.active() is receiver
            with LLMObs.task(name="after"):
                pass
        await stream.close()
    emitted = [call.args[0] for call in llmobs.enqueue.call_args_list]
    root = next(span for span in emitted if span["name"] == "nova sonic audio turn")
    response = next(span for span in emitted if span["name"] == "nova sonic response")
    after = next(span for span in emitted if span["name"] == "after")
    assert root["parent_id"] == str(caller.span_id)
    assert response["parent_id"] == root["span_id"]
    for span in (root, response):
        assert span["trace_id"] == expected_trace
        assert "agent_service:tenant-a" in span["tags"]
        assert span["_dd"]["sample_rate"] == caller_event["_dd"]["sample_rate"] == "0.5"
        assert span["_dd"]["sampling_decision"] == caller_event["_dd"]["sampling_decision"]
        if caller_kind == "agent":
            assert span["meta"]["agent_attribution"]["pagent_name"] == "caller"
            assert span["meta"]["agent_attribution"]["pagent_span_id"] == str(caller.span_id)
    assert after["parent_id"] == str(receiver.span_id)
    assert "agent_service:tenant-b" in after["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_emission", [False, True])
async def test_unparented_stream_does_not_adopt_or_displace_receiver(monkeypatch, llmobs, fail_emission):
    events = [event("contentStart", {"contentId": "answer", "role": "ASSISTANT", "type": "TEXT"})]
    await mock_stream(monkeypatch, events)
    async with AsyncBedrockRuntimeClient() as client:
        stream = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
        )
        if fail_emission:
            original = AwsSdkBedrockRuntimeIntegration.start_span

            def start_span(self, name, *args):
                if name == "nova sonic response":
                    raise RuntimeError("annotation failed")
                return original(self, name, *args)

            monkeypatch.setattr(AwsSdkBedrockRuntimeIntegration, "start_span", start_span)
        with LLMObs.workflow(name="receiver", agent_service="receiver-app") as receiver:
            _, output = await stream.await_output()
            assert [item async for item in output] == events
            assert LLMObs._instance._llmobs_context_provider.active() is receiver
        await stream.close()
    root = next(
        call.args[0] for call in llmobs.enqueue.call_args_list if call.args[0]["name"] == "nova sonic audio turn"
    )
    assert root["parent_id"] == "undefined"
    assert "agent_service:sonic-test" in root["tags"]


@pytest.mark.asyncio
async def test_propagated_caller_snapshot_is_independent(monkeypatch, llmobs, tracer):
    first = tool_request("inline") + tool_request("late")
    second = [
        event("userSpeechStart", {"inputAudioOffsetMs": 0}),
        event("contentStart", {"contentId": "answer", "role": "ASSISTANT", "type": "TEXT"}),
    ]
    await mock_stream(monkeypatch, first + second)
    context = Context(trace_id=123, span_id=456)
    context._meta.update(
        {
            PROPAGATED_LLMOBS_TRACE_ID_KEY: str(int("ef017ddb6db557ea44fb6ce732fd0687", 16)),
            PROPAGATED_PARENT_ID_KEY: "456",
            PROPAGATED_ML_APP_KEY: "remote-app",
            PROPAGATED_SAMPLE_RATE: "0.25",
            PROPAGATED_SAMPLING_DECISION: "0",
            PROPAGATED_PARENT_AGENT_ID_KEY: "111",
            PROPAGATED_PARENT_AGENT_NAME_KEY: "remote-agent",
        }
    )
    LLMObs.activate_distributed_headers(
        {
            "x-datadog-trace-id": "123",
            "x-datadog-parent-id": "456",
            "x-datadog-sampling-priority": "1",
            "x-datadog-tags": ",".join(f"{key}={value}" for key, value in context._meta.items()),
            "baggage": "llmobs.parent_id=456,llmobs.parent_agent_name=Support%2C%20EMEA",
        }
    )
    provider = LLMObs._instance._llmobs_context_provider
    propagated_context = provider.active()
    async with AsyncBedrockRuntimeClient() as client:
        with tracer.trace("local-request"):
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
        propagated_context._meta.clear()
        provider.activate(None)
        _, output = await stream.await_output()
        for event_ in first:
            assert await output.receive() == event_
        for item in tool_result("inline"):
            await stream.input_stream.send(item)
        for event_ in second:
            assert await output.receive() == event_
        for item in tool_result("late"):
            await stream.input_stream.send(item)
        assert await output.receive() is None
        assert provider.active() is None
        await stream.close()
    emitted = [call.args[0] for call in llmobs.enqueue.call_args_list]
    root = next(span for span in emitted if span["name"] == "nova sonic audio turn")
    assert root["parent_id"] == "456"
    tools = serialized_tools(llmobs)
    assert set(tools) == {"inline", "late"}
    assert all(tool["parent_id"] == root["span_id"] for tool in tools.values())
    for span in emitted:
        assert span["trace_id"] == "ef017ddb6db557ea44fb6ce732fd0687"
        assert "agent_service:remote-app" in span["tags"]
        assert span["meta"]["agent_attribution"]["pagent_span_id"] == "111"
        assert span["meta"]["agent_attribution"]["pagent_name"] == "Support, EMEA"
        assert span["_dd"]["sample_rate"] == "0.25"
        assert span["_dd"]["sampling_decision"] == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("half", ["input", "output", "duplex"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_context_entry_error_finalizes_once(llmobs, half, cancelled):
    state = speech_state()
    output_chunk(state, 3_000_000_000)
    error = asyncio.CancelledError() if cancelled else RuntimeError("context entry failed")
    wrapped = MagicMock()
    wrapped.__aenter__ = AsyncMock(side_effect=error)
    wrapped.input_stream = MagicMock()
    wrapped.output_stream = None
    proxy = {"input": InputProxy, "output": OutputProxy, "duplex": DuplexProxy}[half](wrapped, state)
    with pytest.raises(type(error)) as caught:
        async with proxy:
            pytest.fail("context body must not execute")
    assert caught.value is error
    assert state.closed
    _, phases, _ = serialized_turn(llmobs)
    assert all(span["status"] == "error" for span in phases.values())
    count = llmobs.enqueue.call_count
    state.finish()
    assert llmobs.enqueue.call_count == count
    wrapped.__aexit__.assert_not_called()


@pytest.mark.parametrize("late_end", ["output", "late-audio"])
def test_barge_in_keeps_unfinished_input_and_ignores_late_end(llmobs, late_end):
    state = speech_state()
    output_chunk(state, 3_000_000_000, samples=48000)
    state.received("userSpeechStart", {"inputAudioOffsetMs": 600}, 3_200_000_000)
    state.received(
        "contentStart",
        {
            "contentId": "control",
            "type": "TEXT",
            "role": "ASSISTANT",
            "additionalModelFields": {"generationStage": "FINAL"},
        },
        3_210_000_000,
    )
    state.received("textOutput", {"contentId": "control", "content": '{"interrupted":true}'}, 3_250_000_000)
    state.received(
        "contentStart",
        {
            "contentId": "late-audio",
            "type": "AUDIO",
            "role": "ASSISTANT",
            "audioOutputConfiguration": OUTPUT,
        },
        3_300_000_000,
    )
    state.received(
        "audioOutput", {"contentId": "late-audio", "content": base64.b64encode(bytes(4800)).decode()}, 3_350_000_000
    )
    state.received("contentEnd", {"contentId": late_end, "stopReason": "END_TURN"}, 3_400_000_000)
    assert not llmobs.enqueue.called
    assert state.pending.windows == [{"start_ms": 600}]
    state.received("userSpeechEnd", {"inputAudioOffsetMs": 900}, 3_500_000_000)
    state.received(
        "contentStart",
        {
            "contentId": "next-output",
            "type": "AUDIO",
            "role": "ASSISTANT",
            "audioOutputConfiguration": OUTPUT,
        },
        4_000_000_000,
    )
    state.received(
        "audioOutput", {"contentId": "next-output", "content": base64.b64encode(bytes(4800)).decode()}, 4_000_000_000
    )
    state.received("contentEnd", {"contentId": "next-output", "stopReason": "END_TURN"}, 4_100_000_000)
    state.finish()
    root, phases, response = serialized_turn(llmobs)
    for span in (root, phases["agent speech"], response):
        assert span["start_ns"] + span["duration"] == 3_250_000_000
    assert audio(response["meta"]["output"]["messages"][0]) == (24000, b"\x02\x00" * 6000)
    payloads = [call.args[0] for call in llmobs.enqueue.call_args_list]
    responses = [span for span in payloads if span["name"] == "nova sonic response"]
    assert len(responses) == 2
    assert responses[1]["meta"]["metadata"]["speech_windows"][0]["end_ms"] == 900
    assert audio(responses[1]["meta"]["input"]["messages"][-1])[1] == b"\x01\x00" * 4800


@pytest.mark.parametrize("limit", [4096, 22000, 32768])
def test_configured_event_budget_preserves_transcripts(monkeypatch, llmobs, limit):
    with override_global_config({"_llmobs_event_size_limit": limit}):
        state = speech_state()
        state.sent(
            "promptStart",
            {
                "toolConfiguration": {
                    "tools": [
                        {
                            "toolSpec": {
                                "name": "lookup",
                                "description": "D" * 400,
                                "inputSchema": {"json": {"type": "object"}},
                            }
                        }
                    ]
                }
            },
            2_800_000_000,
        )
        state.current.user_text = "user transcript"
        state.current.final_text = "assistant transcript"
        output_chunk(state, 3_000_000_000, samples=24000)
        state.received("contentEnd", {"contentId": "output", "stopReason": "END_TURN"}, 3_050_000_000)
        state.finish()
        _, _, response = serialized_turn(llmobs)
        assert response["meta"]["tool_definitions"][0]["name"] == "lookup"
        assert response["meta"]["metadata"]["finish_reason"] == "END_TURN"
        assert len(json.dumps(response)) < limit
        # Exercise the writer's real size enforcement, not just its mocked enqueue boundary.
        queued = MagicMock()
        monkeypatch.setattr(llmobs, "_enqueue", queued)
        LLMObsSpanWriter.enqueue(llmobs, response)
        actual = queued.call_args.args[0]
        assert actual["meta"]["input"]["messages"][-1]["content"] == "user transcript"
        assert actual["meta"]["output"]["messages"][0]["content"] == "assistant transcript"
        assert "audio_parts" not in actual["meta"]["output"]["messages"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("llmobs", [{"_llmobs_sampling_rules": '[{"sample_rate":0.5}]'}], indirect=True)
async def test_open_stream_keeps_context_across_llmobs_restart(monkeypatch, llmobs, tracer, started):
    events = [
        event("contentStart", {"contentId": "text", "role": "ASSISTANT", "type": "TEXT"}),
        event("textOutput", {"contentId": "text", "content": "answer"}),
        event("contentEnd", {"contentId": "text"}),
    ]
    await mock_stream(monkeypatch, events)
    async with AsyncBedrockRuntimeClient() as client:
        with LLMObs.workflow(name="caller", agent_service="caller-app") as caller:
            trace_id = get_llmobs_trace_id(caller)
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
        caller_event = next(c.args[0] for c in llmobs.enqueue.call_args_list if c.args[0]["name"] == "caller")
        old_provider = LLMObs._instance._llmobs_context_provider
        _, output = await stream.await_output()
        if started:
            assert await output.receive() is events[0]
        LLMObs.disable()
        LLMObs.enable(integrations_enabled=False, _tracer=tracer, agentless_enabled=False)
        writer = LLMObs._instance._llmobs_span_writer
        writer.stop()
        monkeypatch.setattr(writer, "enqueue", MagicMock())
        provider = LLMObs._instance._llmobs_context_provider
        assert provider is not old_provider
        with LLMObs.workflow(name="receiver", agent_service="receiver-app") as receiver:
            assert old_provider.active() is provider.active() is receiver
            assert [item async for item in output] == events[int(started) :]
            assert provider.active() is receiver
        await stream.close()
    payloads = [call.args[0] for call in writer.enqueue.call_args_list]
    root = next(s for s in payloads if s["name"] == "nova sonic audio turn")
    llm = next(s for s in payloads if s["name"] == "nova sonic response")
    assert root["parent_id"] == str(caller.span_id)
    assert llm["parent_id"] == root["span_id"]
    for span in (root, llm):
        assert span["trace_id"] == trace_id
        assert "agent_service:caller-app" in span["tags"]
        assert span["_dd"]["sample_rate"] == caller_event["_dd"]["sample_rate"] == "0.5"
        assert span["_dd"]["sampling_decision"] == caller_event["_dd"]["sampling_decision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["close", "error", "cancelled"])
async def test_unreported_usage_stays_unknown_on_partial_response(monkeypatch, llmobs, finish):
    events = [
        event("contentStart", {"contentId": "text", "type": "TEXT", "role": "ASSISTANT"}),
        event("textOutput", {"contentId": "text", "content": "partial"}),
    ]
    error = asyncio.CancelledError() if finish == "cancelled" else RuntimeError("stream failed")
    await mock_stream(monkeypatch, events if finish == "close" else events + [error])
    async with AsyncBedrockRuntimeClient() as client:
        stream = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
        )
        _, receiver = await stream.await_output()
        for expected in events:
            assert await receiver.receive() is expected
        if finish == "close":
            await stream.close()
        else:
            with pytest.raises(type(error)) as caught:
                await receiver.receive()
            assert caught.value is error
    response = next(c.args[0] for c in llmobs.enqueue.call_args_list if c.args[0]["name"] == "nova sonic response")
    assert response["metrics"] == {}
    assert response["meta"]["input"]["messages"][0]["content"] == ""
    assert response["meta"]["output"]["messages"][0]["content"] == "partial"


@pytest.mark.parametrize(
    "kind",
    ["tool", "input", "output", "empty-input", "empty-output", "invalid-input", "invalid-output", "omitted-output"],
)
def test_audio_placeholder_requires_observed_unrepresented_audio(monkeypatch, llmobs, kind):
    state = SonicState(
        AwsSdkBedrockRuntimeIntegration(config.aws_sdk_bedrock_runtime),
        MODEL,
        Context(),
        LLMObs._instance._llmobs_context_provider,
    )
    input_audio = kind == "input" or kind.endswith("-input")
    output_audio = kind == "output" or kind.endswith("-output")
    if kind == "omitted-output":
        monkeypatch.setattr(sonic_module, "MAX_AUDIO", 2)
    content = "" if kind.startswith("empty-") else "invalid!" if kind.startswith("invalid-") else "AAAAAA=="
    if input_audio:
        state.observe(
            event(
                "contentStart",
                {"contentName": "mic", "type": "AUDIO", "role": "USER", "audioInputConfiguration": INPUT},
            ),
            outbound=True,
        )
        state.observe(event("audioInput", {"contentName": "mic", "content": content}), outbound=True)
    if output_audio:
        state.observe(
            event(
                "contentStart",
                {"contentId": "output", "type": "AUDIO", "role": "ASSISTANT", "audioOutputConfiguration": OUTPUT},
            )
        )
        state.observe(event("audioOutput", {"contentId": "output", "content": content}))
    else:
        state.observe(event("contentStart", {"contentId": "tool", "type": "TOOL", "role": "ASSISTANT"}))
        state.observe(
            event("toolUse", {"contentId": "tool", "toolName": "lookup", "toolUseId": "call", "content": "{}"})
        )
    state.finish()
    response = next(c.args[0] for c in llmobs.enqueue.call_args_list if c.args[0]["name"] == "nova sonic response")
    user = response["meta"]["input"]["messages"][-1]
    assistant = response["meta"]["output"]["messages"][0]
    assert user["content"] == ("[audio]" if input_audio and kind != "empty-input" else "")
    assert assistant["content"] == ("[audio]" if kind in ("invalid-output", "omitted-output") else "")
    if kind == "output":
        assert "audio_parts" in assistant
    if kind == "tool" or input_audio:
        assert assistant["tool_calls"][0]["tool_id"] == "call"
    if kind == "tool":
        spans = [c.args[0] for c in llmobs.enqueue.call_args_list if c.args[0]["meta"]["span"]["kind"] != "tool"]
        assert {span["name"] for span in spans} == {"nova sonic audio turn", "nova sonic response"}
        assert "audio_parts" not in user
        assert "audio_parts" not in assistant
    assert response["metrics"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller_targets",
    [
        None,
        [{"dd_api_key": "caller-a-key", "dd_site": "datadoghq.eu"}],
        [
            {"dd_api_key": "caller-a-key", "dd_site": "datadoghq.eu"},
            {"dd_api_key": "caller-b-key"},
        ],
    ],
    ids=["default", "single", "dual"],
)
@pytest.mark.parametrize("receiver_routed", [False, True], ids=["receiver-default", "receiver-routed"])
@pytest.mark.parametrize("fail_emission", [False, True], ids=["success", "emission-error"])
async def test_deferred_turn_preserves_caller_routing(
    monkeypatch, llmobs, caller_targets, receiver_routed, fail_emission
):
    clock = SimpleNamespace(now=1_000_000_000)
    monkeypatch.setattr(sonic_module, "time", SimpleNamespace(time_ns=lambda: clock.now))
    timeline = [
        (1_100_000_000, event("userSpeechStart", {"inputAudioOffsetMs": 100, "sessionId": "routing-session"})),
        (2_500_000_000, event("userSpeechEnd", {"inputAudioOffsetMs": 500})),
        (
            2_700_000_000,
            event(
                "contentStart",
                {
                    "contentId": "output",
                    "role": "ASSISTANT",
                    "type": "AUDIO",
                    "audioOutputConfiguration": OUTPUT,
                },
            ),
        ),
        (
            3_000_000_000,
            event("audioOutput", {"contentId": "output", "content": base64.b64encode(bytes(4800)).decode()}),
        ),
        (3_100_000_000, event("contentEnd", {"contentId": "output", "stopReason": "END_TURN"})),
    ]
    await mock_stream(monkeypatch, [item for _, item in timeline])
    # Exercise real span serialization and writer routing; intercept before anything is sent.
    queued = MagicMock()
    monkeypatch.setattr(llmobs, "_enqueue", queued)
    monkeypatch.setattr(llmobs, "enqueue", LLMObsSpanWriter.enqueue.__get__(llmobs))
    if fail_emission:
        original = AwsSdkBedrockRuntimeIntegration.start_span

        def start_span(self, name, *args):
            if name == "agent speech":
                raise RuntimeError("synthetic emission failure")
            return original(self, name, *args)

        monkeypatch.setattr(AwsSdkBedrockRuntimeIntegration, "start_span", start_span)
    async with AsyncBedrockRuntimeClient() as client:
        with LLMObs.routing_context(targets=caller_targets) if caller_targets else nullcontext():
            caller_routing = get_routing_context()
            stream = await client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=MODEL)
            )
        if caller_routing is not None:
            # A retained caller dictionary must not be able to change an open stream's destination.
            caller_routing["targets"][0]["api_key"] = "mutated-key"
        await stream.input_stream.send(
            event(
                "contentStart",
                {"contentName": "mic", "role": "USER", "type": "AUDIO", "audioInputConfiguration": INPUT},
            )
        )
        await stream.input_stream.send(
            event("audioInput", {"contentName": "mic", "content": base64.b64encode(bytes(32000)).decode()})
        )
        await stream.input_stream.close()
        with LLMObs.routing_context(dd_api_key="receiver-key") if receiver_routed else nullcontext():
            receiver_routing = get_routing_context()
            with LLMObs.workflow(name="receiver") as receiver:
                _, output = await stream.await_output()
                for now, item in timeline:
                    clock.now = now
                    assert await output.receive() is item
                assert await output.receive() is None
                await stream.close()
                assert get_routing_context() is receiver_routing
                assert LLMObs._instance._llmobs_context_provider.active() is receiver
                with LLMObs.task(name="after"):
                    pass
            assert get_routing_context() is receiver_routing
    assert get_routing_context() is None
    emitted = {call.args[0]["name"]: (call.args[0], call.args[2] or []) for call in queued.call_args_list}
    expected_targets = [RoutingTarget(t["dd_api_key"], t.get("dd_site")) for t in caller_targets or []]
    nova_names = {"nova sonic audio turn", "nova sonic response", "user speech"}
    if not fail_emission:
        nova_names.add("agent speech")
    assert set(emitted) == nova_names | {"receiver", "after"}
    root = emitted["nova sonic audio turn"][0]
    assert root["parent_id"] == "undefined"
    assert root["meta"]["span"]["kind"] == "workflow"
    for name in nova_names:
        span, targets = emitted[name]
        assert targets == expected_targets
        assert span["trace_id"] == root["trace_id"]
        assert span["session_id"] == "routing-session"
        if name != "nova sonic audio turn":
            assert span["parent_id"] == root["span_id"]
        if name != "nova sonic response":
            assert "audio_parts" not in json.dumps(span["meta"])
    response = emitted["nova sonic response"][0]
    assert response["meta"]["span"]["kind"] == "llm"
    assert audio(response["meta"]["input"]["messages"][-1]) == (16000, bytes(12800))
    assert audio(response["meta"]["output"]["messages"][0]) == (24000, bytes(4800))
    assert response["meta"]["metadata"]["ttfa_boundary"] == "speech_end_event_receipt"
    if not fail_emission:
        user, agent = emitted["user speech"][0], emitted["agent speech"][0]
        assert agent["start_ns"] - (user["start_ns"] + user["duration"]) == 500_000_000
    for name in ("receiver", "after"):
        assert emitted[name][1] == ([RoutingTarget("receiver-key")] if receiver_routed else [])
    assert emitted["after"][0]["parent_id"] == emitted["receiver"][0]["span_id"]
    serialized = json.dumps([span for span, _ in emitted.values()])
    assert all(key not in serialized for key in ("caller-a-key", "caller-b-key", "receiver-key", "mutated-key"))
