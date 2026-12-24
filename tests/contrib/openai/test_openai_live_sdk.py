"""Primary Live SDK transport coverage; all network traffic uses local fake sockets."""

import asyncio
import base64
from fractions import Fraction
import gc
import io
import json
import os
import struct
import subprocess
import sys
from types import SimpleNamespace
import wave

import pytest

from ddtrace._trace._span_link import SpanLink
from ddtrace.contrib.internal.openai import _live
from ddtrace.llmobs._integrations import openai_live
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.trace import Context
from tests.llmobs._utils import assert_llmobs_span_data


def b64(sample=1000, rate=24000):
    return base64.b64encode(struct.pack("<h", sample) * (rate // 10)).decode()


def events(rate=24000):
    return [
        {
            "type": "session.started",
            "session": {
                "id": "live-sdk-test",
                "model": "gpt-live-1.1",
                "audio": {"format": {"type": "audio/pcm", "rate": rate}},
            },
        },
        {"type": "session.input_transcript.delta", "delta": "Hello", "start_ms": 0, "end_ms": 100},
        {"type": "session.output_audio.delta", "delta": b64(2000, rate)},
        {"type": "session.output_transcript.delta", "delta": "Hi", "start_ms": 0, "end_ms": 100},
        {"type": "session.usage.updated", "usage": {"seconds": 1.2}},
        {"type": "session.closed", "reason": "close_requested", "usage": {"seconds": 1.3}},
    ]


def mock_sync_connect(monkeypatch, connect):
    pytest.importorskip("websockets")
    # Newer SDKs use their own synchronous connector for redirect handling.
    monkeypatch.setattr("websockets.sync.client.connect", connect)
    monkeypatch.setattr("openai.lib._websocket._connect_sync", connect, raising=False)


class Socket:
    def __init__(self, messages):
        self.messages = [json.dumps(message).encode() for message in messages]
        self.sent = []
        self.closed = False

    def send(self, data, **kwargs):
        self.sent.append(data)

    def recv(self, **kwargs):
        return self.messages.pop(0)

    def close(self, **kwargs):
        self.closed = True


class AsyncSocket(Socket):
    async def send(self, data, **kwargs):
        return super().send(data, **kwargs)

    async def recv(self, **kwargs):
        return super().recv(**kwargs)

    async def close(self, **kwargs):
        return super().close(**kwargs)


def spans(test_spans):
    return [
        span
        for trace in test_spans.pop_traces()
        for span in trace
        if "Live" in span.resource or span.resource in ("gpt live audio turn", "user speech", "agent speech")
    ]


def assert_turn(captured, rate=24000):
    assert len(captured) == 4
    data = {_get_llmobs_data_metastruct(span)["name"]: (span, _get_llmobs_data_metastruct(span)) for span in captured}
    root = data["gpt live audio turn"][0]
    llm = data["OpenAI.createLiveResponse"][1]
    assert llm["meta"]["input"]["messages"][0]["content"] == "Hello"
    assert llm["meta"]["output"]["messages"][0]["content"] == "Hi"
    assert "metrics" not in llm or not llm["metrics"]
    for name, (span, payload) in data.items():
        assert payload["meta"]["metadata"]["ttfa_eligible"] is False
        assert payload["meta"]["metadata"]["timing_basis"] == "estimated_sdk_transport"
        assert payload["session_id"] == "live-sdk-test"
        if name != "gpt live audio turn":
            assert span.parent_id == root.span_id
            assert payload["parent_id"] == str(root.span_id)
    for direction in ("input", "output"):
        part = llm["meta"][direction]["messages"][0]["audio_parts"][0]
        with wave.open(io.BytesIO(base64.b64decode(part["content"]))) as wav:
            assert wav.getframerate() == rate
            assert wav.getnframes() == rate // 10


@pytest.fixture(scope="module")
def sdk_live():
    return pytest.importorskip("openai.resources.live.live")


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("rate", [16000, 24000])
def test_live_sdk_sync_auto_observes_queued_and_raw_events(
    openai, openai_llmobs, test_spans, sdk_live, monkeypatch, queued, rate
):
    socket = Socket(events(rate))
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    client = openai.OpenAI()
    manager = client.live.connect()
    start = {
        "type": "session.start",
        "session": {"model": "gpt-live-1.1", "audio": {"format": {"type": "audio/pcm", "rate": rate}}},
    }
    if queued:
        manager.send(start)
        manager.send({"type": "session.input_audio.append", "audio": b64(rate=rate)})
    with manager as connection:
        if not queued:
            connection.send(start)
        connection.recv()
        if not queued:
            connection.session.input_audio.append(audio=b64(rate=rate))
        connection.recv()
        # Direct bytes + manual parsing must not observe the same output twice.
        output = connection.recv_bytes()
        connection.parse_event(output)
        for _ in range(3):
            connection.recv()
    assert socket.closed
    assert len(socket.sent) == 2
    assert_turn(spans(test_spans), rate)


@pytest.mark.asyncio
async def test_live_sdk_async_auto_observes(openai, openai_llmobs, test_spans, sdk_live, monkeypatch):
    pytest.importorskip("websockets")
    socket = AsyncSocket(events())

    async def connect(*args, **kwargs):
        return socket

    monkeypatch.setattr("openai.lib._websocket._WebSocketConnect", connect)
    client = openai.AsyncOpenAI()
    manager = client.live.connect()
    manager.send({"type": "session.start", "session": {"model": "gpt-live-1.1"}})
    async with manager as connection:
        await connection.recv()
        await connection.session.input_audio.append(audio=b64())
        for _ in range(5):
            await connection.recv()
    assert_turn(spans(test_spans))


def test_live_disabled_does_not_proxy_transport(openai, sdk_live, monkeypatch):
    socket = Socket([])
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai.OpenAI().live.connect() as connection:
        assert connection._connection is socket


def test_live_patch_and_unpatch_is_symmetric(openai, sdk_live):
    from ddtrace.contrib.internal.openai.patch import patch
    from ddtrace.contrib.internal.openai.patch import unpatch

    cls = sdk_live.LiveConnectionManager
    methods = ("__init__", "__enter__", "enter", "_connect_ws")
    originals = {name: getattr(cls, name).__wrapped__ for name in methods}
    unpatch()
    assert all(getattr(cls, name) is original for name, original in originals.items())
    patch()
    wrapped = {name: cls.__dict__[name] for name in methods}
    patch()
    assert all(cls.__dict__[name] is method for name, method in wrapped.items())


def test_live_failed_send_and_observer_errors_preserve_sdk_behavior():
    observed = []

    class Observer:
        def on_client_event(self, event):
            observed.append(event)
            raise ValueError("instrumentation failure")

        def finish_session(self):
            pass

    socket = Socket([])
    proxy = _live._LiveTransport(socket, Observer())
    proxy.send("{}")
    assert socket.sent == ["{}"]
    assert observed == ["{}"]
    socket.send = lambda *args, **kwargs: (_ for _ in ()).throw(OSError("send failed"))
    with pytest.raises(OSError, match="send failed"):
        proxy.send("unsent")
    assert observed == ["{}"]


@pytest.mark.asyncio
async def test_live_cancelled_send_is_not_captured():
    observed = []
    observer = SimpleNamespace(on_client_event=observed.append, finish_session=lambda: None)

    async def blocked(data):
        await asyncio.sleep(60)

    socket = SimpleNamespace(send=blocked)
    proxy = _live._AsyncLiveTransport(socket, observer)
    task = asyncio.create_task(proxy.send("unsent"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed == []


def test_live_observer_malformed_frame_does_not_drop_later_audio(openai_llmobs, test_spans):
    from ddtrace import config
    from ddtrace.llmobs._integrations.openai import OpenAIIntegration

    observer = openai_live.OpenAILiveObserver(OpenAIIntegration(config.openai))
    observer.on_server_event(b"not-json")
    observer.on_server_event(events()[0])
    observer.on_client_event({"type": "session.input_audio.append", "audio": b64()})
    for event in events()[1:]:
        observer.on_server_event(event)
    captured = spans(test_spans)
    assert_turn(captured)
    assert all(
        _get_llmobs_data_metastruct(span)["meta"]["metadata"]["capture_gaps_cumulative"] == 1 for span in captured
    )


def test_live_reconnect_observes_fresh_socket_before_queue_flush(
    openai, openai_llmobs, test_spans, sdk_live, monkeypatch
):
    sockets = [Socket(events()), Socket(events())]
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: sockets.pop(0))
    manager = openai.OpenAI().live.connect(on_reconnecting=lambda event: {}, initial_delay=0, max_delay=0)
    with manager as connection:
        first = connection._connection
        connection.recv()
        connection.session.input_audio.append(audio=b64())
        for _ in range(5):
            connection.recv()
        connection._send_queue.enqueue(json.dumps({"type": "session.start", "session": {"model": "gpt-live-1.1"}}))
        connection._send_queue.enqueue(json.dumps({"type": "session.input_audio.append", "audio": b64()}))
        assert connection._reconnect(OSError("wire failure"))
        assert connection._connection is not first
        assert len(connection._connection._transport.sent) == 2
        for _ in range(6):
            connection.recv()
    assert len(spans(test_spans)) == 8


def test_live_fork_manager_is_observed(openai, openai_llmobs, test_spans, sdk_live, monkeypatch):
    socket = Socket(events())
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai.OpenAI().live.forks.connect(session_id="source-session") as connection:
        connection.recv()
        connection.send_raw(json.dumps({"type": "session.input_audio.append", "audio": b64()}))
        for _ in range(5):
            connection.recv()
    assert_turn(spans(test_spans))


def test_live_inflight_observer_survives_unpatch(openai, openai_llmobs, test_spans, sdk_live, monkeypatch):
    from ddtrace.contrib.internal.openai.patch import unpatch

    socket = Socket(events())
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai.OpenAI().live.connect() as connection:
        connection.recv()
        connection.session.input_audio.append(audio=b64())
        unpatch()
        for _ in range(5):
            connection.recv()
    assert_turn(spans(test_spans))


def test_live_deferred_emission_retains_routing(openai, openai_llmobs, sdk_live, monkeypatch):
    from ddtrace.llmobs._routing import get_routing_context

    socket = Socket(events())
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        connection = openai.OpenAI().live.connect().enter()
        connection.recv()
        connection.session.input_audio.append(audio=b64())
    with openai_llmobs.routing_context(dd_api_key="receiver-placeholder", dd_site="datadoghq.com"):
        before = get_routing_context()
        for _ in range(5):
            connection.recv()
        connection.close()
        assert get_routing_context() == before
    calls = openai_llmobs._instance._llmobs_span_writer.enqueue.call_args_list
    assert len(calls) == 4
    for call in calls:
        assert call.args[1][0].api_key == "owner-placeholder"
        assert call.args[1][0].site == "datad0g.com"


def test_live_observer_retains_parent_and_restores_receivers_context(
    openai, openai_llmobs, test_spans, sdk_live, monkeypatch
):
    socket = Socket(events())
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai_llmobs.workflow(name="owner") as owner:
        connection = openai.OpenAI().live.connect().enter()
        connection.recv()
        connection.session.input_audio.append(audio=b64())
    with openai_llmobs.workflow(name="receiver") as receiver:
        for _ in range(5):
            connection.recv()
        assert openai_llmobs._instance._llmobs_context_provider.active() is receiver
        connection.close()
    captured = spans(test_spans)
    root = next(span for span in captured if span.resource == "gpt live audio turn")
    assert root.parent_id == owner.span_id
    assert _get_llmobs_data_metastruct(root)["parent_id"] == str(owner.span_id)


def test_live_sdk_preserves_parent_context_state(openai, openai_llmobs, test_spans, sdk_live, monkeypatch):
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket(events()))
    tracer = openai_llmobs._instance.tracer
    link = SpanLink(trace_id=123, span_id=456)
    parent = Context(trace_id=100, span_id=200, span_links=[link], is_remote=False, baggage={"owner": "live"})

    class OpaqueBaggage:
        def __deepcopy__(self, memo):
            raise TypeError("cannot deep-copy application state")

    opaque = OpaqueBaggage()
    parent.set_baggage_item("opaque", opaque)
    parent._otel_sampling_state_data = 0.25
    previous = tracer.context_provider.active()
    tracer.context_provider.activate(parent)
    try:
        connection = openai.OpenAI().live.connect().enter()
    finally:
        tracer.context_provider.activate(previous)
    try:
        snapshot = connection._connection._observer.capture_context.apm_parent
        assert snapshot.trace_id == parent.trace_id
        assert snapshot.span_id == parent.span_id
        assert snapshot._is_remote is False
        assert snapshot._otel_sampling_state_data == 0.25
        parent._baggage["owner"] = "changed"
        assert snapshot._baggage["owner"] == "live"
        assert snapshot.get_baggage_item("opaque") is opaque
        consume_live_session(connection)
    finally:
        connection.close()
    root = next(span for span in spans(test_spans) if span.resource == "gpt live audio turn")
    assert root.parent_id == parent.span_id
    assert root._get_links() == [link]


def test_live_dropped_socket_finalizes_once(openai, openai_llmobs, test_spans, sdk_live, monkeypatch):
    socket = Socket(events())
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    connection = openai.OpenAI().live.connect().enter()
    connection.recv()
    connection.session.input_audio.append(audio=b64())
    del connection
    gc.collect()
    first = spans(test_spans)
    gc.collect()
    assert len(first) == 3
    assert spans(test_spans) == []


@pytest.mark.parametrize("rate,mime,raw", [(8000, "audio/pcmu", b"\x00" * 800), (8000, "audio/pcma", b"\x00" * 800)])
def test_live_telephony_formats_are_decoded(openai, openai_llmobs, test_spans, sdk_live, monkeypatch, rate, mime, raw):
    messages = events(rate)
    messages[0]["session"]["audio"]["format"] = {"type": mime, "rate": rate}
    messages[2]["delta"] = base64.b64encode(raw).decode()
    socket = Socket(messages)
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai.OpenAI().live.connect() as connection:
        connection.recv()
        connection.session.input_audio.append(audio=base64.b64encode(raw).decode())
        for _ in range(5):
            connection.recv()
    assert_turn(spans(test_spans), rate)


def observer_with_clock(monkeypatch, rate=24000):
    clock = [0]
    monkeypatch.setattr(
        openai_live,
        "time",
        SimpleNamespace(time_ns=lambda: 1_000_000_000, monotonic=lambda: Fraction(clock[0], 1000)),
    )
    observer = openai_live.OpenAILiveObserver(SimpleNamespace())
    emitted = []
    monkeypatch.setattr(observer, "_emit", lambda turn, metadata: emitted.append((turn, metadata)))
    observer.on_client_event(
        {"type": "session.start", "session": {"audio": {"format": {"type": "audio/pcm", "rate": rate}}}}
    )
    return observer, clock, emitted


def turn_pcm(turn, role):
    messages = turn.fixture("s", 0)["spans"][1]["input_messages" if role == "user" else "output_messages"]
    with wave.open(io.BytesIO(base64.b64decode(messages[0]["audio_parts"][0]["content"]))) as wav:
        return wav.readframes(wav.getnframes())


@pytest.mark.parametrize("frame_ms", [20, 100])
def test_live_observer_reanchors_paused_input_without_fragmenting_each_send(monkeypatch, frame_ms):
    observer, clock, emitted = observer_with_clock(monkeypatch)
    frame = base64.b64encode(struct.pack("<h", 1000) * (24 * frame_ms)).decode()
    clock[0] = frame_ms
    observer.on_client_event({"type": "session.input_audio.append", "audio": frame})
    clock[0] = 5000
    observer.on_server_event({"type": "session.usage.updated", "usage": {"seconds": 5}})
    assert len(emitted) == 1

    for index in range(1000 // frame_ms):
        clock[0] = 10000 + (index + 1) * frame_ms
        observer.on_client_event({"type": "session.input_audio.append", "audio": frame})
    assert len(emitted) == 1
    observer.on_server_event(
        {"type": "session.input_transcript.delta", "delta": "Second utterance", "start_ms": 10000, "end_ms": 11000}
    )
    clock[0] = 12000
    observer.finish_session()
    assert len(emitted) == 2
    turn = emitted[1][0]
    assert (turn.audio["user"].speech_start_ms, turn.audio["user"].speech_end_ms) == (10000, 11000)
    assert turn.text["user"] == ["Second utterance"]
    assert turn_pcm(turn, "user") == base64.b64decode(frame) * (1000 // frame_ms)


def test_live_observer_preserves_input_sample_continuity_through_jitter_and_queued_sends(monkeypatch):
    observer, clock, emitted = observer_with_clock(monkeypatch)
    for now in (100, 210, 220):
        clock[0] = now
        observer.on_client_event({"type": "session.input_audio.append", "audio": b64()})
    observer.finish_session()
    assert len(emitted) == 1
    turn = emitted[0][0]
    assert (turn.start_ms, turn.end_ms) == (0, 300)
    assert turn.audio["user"].inserted_silence_ms == 0
    assert turn_pcm(turn, "user") == base64.b64decode(b64()) * 3


def test_live_observer_closes_inactivity_before_resumed_audio_without_other_traffic(monkeypatch):
    observer, clock, emitted = observer_with_clock(monkeypatch)
    observer.on_server_event({"type": "session.output_audio.delta", "delta": b64()})
    clock[0] = 10000
    observer.on_server_event({"type": "session.output_audio.delta", "delta": b64(2000)})
    assert len(emitted) == 1
    assert (emitted[0][0].start_ms, emitted[0][0].end_ms) == (0, 100)
    observer.finish_session()
    assert len(emitted) == 2
    second = emitted[1][0]
    assert (second.start_ms, second.end_ms) == (10000, 10100)
    assert second.continuation_of is None
    assert second.audio["assistant"].inserted_silence_ms == 0
    assert turn_pcm(second, "assistant") == base64.b64decode(b64(2000))


def test_live_observer_keeps_queued_playback_open_during_transport_inactivity(monkeypatch):
    observer, clock, emitted = observer_with_clock(monkeypatch)
    long_audio = base64.b64encode(struct.pack("<h", 2000) * 48000).decode()
    observer.on_server_event({"type": "session.output_audio.delta", "delta": long_audio})
    clock[0] = 1500
    observer.on_client_event({"type": "session.input_audio.append", "audio": b64()})
    observer.finish_session()
    assert len(emitted) == 1
    turn = emitted[0][0]
    assert (turn.audio["assistant"].speech_start_ms, turn.audio["assistant"].speech_end_ms) == (0, 2000)
    assert (turn.audio["user"].speech_start_ms, turn.audio["user"].speech_end_ms) == (1400, 1500)
    assert turn_pcm(turn, "assistant") == base64.b64decode(long_audio)


@pytest.mark.parametrize("rate", [16000, 24000])
def test_live_observer_reanchors_fractional_output_and_preserves_samples(monkeypatch, rate):
    observer, clock, emitted = observer_with_clock(monkeypatch, rate)
    first = struct.pack("<h", 4000) * (rate // 10 + 1)
    second = struct.pack("<h", 5000) * (rate // 10)
    observer.on_server_event({"type": "session.output_audio.delta", "delta": base64.b64encode(first).decode()})
    clock[0] = 5000
    observer.on_server_event({"type": "session.usage.updated", "usage": {"seconds": 5}})
    clock[0] = 5100
    observer.on_server_event({"type": "session.output_audio.delta", "delta": base64.b64encode(second).decode()})
    observer.on_server_event(
        {"type": "session.output_transcript.delta", "delta": "Later response", "start_ms": 5100, "end_ms": 5200}
    )
    clock[0] = 6000
    observer.finish_session()
    assert len(emitted) == 2
    later, metadata = emitted[1]
    assert later.audio["assistant"].speech_start_ms == 5100
    assert later.text["assistant"] == ["Later response"]
    padding = rate * 2 // 1000 - 2
    assert metadata["audio_padding_bytes"] == {"user": 0, "assistant": padding}
    assert turn_pcm(emitted[0][0], "assistant") + turn_pcm(later, "assistant") == first + second + bytes(padding)


def consume_live_session(connection):
    connection.recv()
    connection.session.input_audio.append(audio=b64())
    for _ in range(5):
        connection.recv()


def live_enqueues(writer):
    return [
        call
        for call in writer.enqueue.call_args_list
        if call.args[0].get("meta", {}).get("metadata", {}).get("segmentation") == "joint_audio_inactivity_v1"
    ]


@pytest.mark.parametrize("forked", [False, True])
def test_live_reconnect_keeps_owner_routing_and_parent(
    openai, openai_llmobs, test_spans, sdk_live, monkeypatch, forked
):
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket(events()))
    resource = openai.OpenAI().live
    manager = (
        resource.forks.connect(
            session_id="source-session", on_reconnecting=lambda event: {}, initial_delay=0, max_delay=0
        )
        if forked
        else resource.connect(on_reconnecting=lambda event: {}, initial_delay=0, max_delay=0)
    )
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai_llmobs.workflow(name="owner") as owner:
            connection = manager.enter()
            consume_live_session(connection)

    with openai_llmobs.routing_context(dd_api_key="receiver-placeholder", dd_site="datadoghq.com"):
        with openai_llmobs.workflow(name="receiver") as receiver:
            assert connection._reconnect(OSError("wire failure"))
            consume_live_session(connection)
            assert openai_llmobs._instance._llmobs_context_provider.active() is receiver
            connection.close()
    calls = live_enqueues(openai_llmobs._instance._llmobs_span_writer)
    assert len(calls) == 8
    assert all(call.args[1][0].api_key == "owner-placeholder" for call in calls)
    assert all(call.args[1][0].site == "datad0g.com" for call in calls)
    roots = [span for span in spans(test_spans) if span.resource == "gpt live audio turn"]
    assert len(roots) == 2
    assert all(span.parent_id == owner.span_id for span in roots)


@pytest.mark.asyncio
async def test_live_async_reconnect_keeps_owner_routing_and_parent(
    openai, openai_llmobs, test_spans, sdk_live, monkeypatch
):
    pytest.importorskip("websockets")

    async def connect(*args, **kwargs):
        return AsyncSocket(events())

    monkeypatch.setattr("openai.lib._websocket._WebSocketConnect", connect)
    manager = openai.AsyncOpenAI().live.connect(on_reconnecting=lambda event: {}, initial_delay=0, max_delay=0)
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai_llmobs.workflow(name="owner") as owner:
            connection = await manager.enter()
            await connection.recv()
            await connection.session.input_audio.append(audio=b64())
            for _ in range(5):
                await connection.recv()
    with openai_llmobs.routing_context(dd_api_key="receiver-placeholder", dd_site="datadoghq.com"):
        with openai_llmobs.workflow(name="receiver") as receiver:
            assert await connection._reconnect(OSError("wire failure"))
            await connection.recv()
            await connection.session.input_audio.append(audio=b64())
            for _ in range(5):
                await connection.recv()
            assert openai_llmobs._instance._llmobs_context_provider.active() is receiver
            await connection.close()
    calls = live_enqueues(openai_llmobs._instance._llmobs_span_writer)
    assert len(calls) == 8
    assert all(call.args[1][0].api_key == "owner-placeholder" for call in calls)
    assert all(call.args[1][0].site == "datad0g.com" for call in calls)
    roots = [span for span in spans(test_spans) if span.resource == "gpt live audio turn"]
    assert len(roots) == 2
    assert all(span.parent_id == owner.span_id for span in roots)


@pytest.mark.parametrize("entry", ["__enter__", "enter"])
def test_live_manager_reentry_captures_fresh_owner(openai, openai_llmobs, sdk_live, monkeypatch, entry):
    from ddtrace.llmobs._routing import get_routing_context

    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket([]))
    manager = openai.OpenAI().live.connect()
    snapshots = []
    for key in ("first-placeholder", "second-placeholder"):
        with openai_llmobs.routing_context(dd_api_key=key, dd_site="datad0g.com"):
            connection = getattr(manager, entry)()
            observer = connection._connection._observer
            assert observer._routing == get_routing_context()
            snapshots.append(observer.capture_context)
            connection.close()
    assert snapshots[0] is not snapshots[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["__aenter__", "enter"])
async def test_live_async_manager_reentry_captures_fresh_owner(openai, openai_llmobs, sdk_live, monkeypatch, entry):
    from ddtrace.llmobs._routing import get_routing_context

    pytest.importorskip("websockets")

    async def connect(*args, **kwargs):
        return AsyncSocket([])

    monkeypatch.setattr("openai.lib._websocket._WebSocketConnect", connect)
    manager = openai.AsyncOpenAI().live.connect()
    snapshots = []
    for key in ("first-placeholder", "second-placeholder"):
        with openai_llmobs.routing_context(dd_api_key=key, dd_site="datad0g.com"):
            connection = await getattr(manager, entry)()
            observer = connection._connection._observer
            assert observer._routing == get_routing_context()
            snapshots.append(observer.capture_context)
            await connection.close()
    assert snapshots[0] is not snapshots[1]


_FORK_CAPTURE_PROGRAM = """
import base64
import gc
import os
import signal
import struct
import sys
import threading
import time
from types import SimpleNamespace

from ddtrace.contrib.internal.openai._live import _LiveTransport
from ddtrace.llmobs._integrations.openai_live import OpenAILiveObserver

read_fd, write_fd = os.pipe()
observer = OpenAILiveObserver(SimpleNamespace())
observer._emit = lambda turn, metadata: os.write(write_fd, b"x")
observer._state.audio("user", base64.b64encode(struct.pack("<h", 1000) * 2400).decode(), 0)
proxy = _LiveTransport(SimpleNamespace(), observer)
held, release = threading.Event(), threading.Event()
thread = None
if sys.argv[1] == "locked":
    def hold():
        with observer._lock:
            held.set()
            release.wait()
    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
pid = os.fork()
if pid == 0:
    del proxy
    gc.collect()
    os._exit(0)
release.set()
if thread is not None:
    thread.join(5)
    assert not thread.is_alive()
deadline = time.monotonic() + 5
status = None
while time.monotonic() < deadline:
    finished, result = os.waitpid(pid, os.WNOHANG)
    if finished:
        status = result
        break
    time.sleep(0.01)
if status is None:
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    raise AssertionError("child finalizer hung on inherited capture")
assert status == 0, status
os.set_blocking(read_fd, False)
try:
    child_data = os.read(read_fd, 1024)
except BlockingIOError:
    child_data = b""
assert child_data == b"", "child replayed parent capture"
del proxy
gc.collect()
assert os.read(read_fd, 1024) == b"x", "parent capture must still finish once"
os.close(read_fd)
os.close(write_fd)
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
@pytest.mark.parametrize("lock_state", ["idle", "locked"])
def test_live_inherited_capture_is_not_flushed_or_locked_in_child(lock_state):
    env = dict(os.environ)
    env.update(
        DD_LLMOBS_ENABLED="false",
        DD_APM_TRACING_ENABLED="false",
        DD_REMOTE_CONFIGURATION_ENABLED="false",
        DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
    )
    result = subprocess.run(
        [sys.executable, "-c", _FORK_CAPTURE_PROGRAM, lock_state],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("rate", [16000, 24000])
def test_live_fractional_output_uses_the_same_short_gap_playback_clock(monkeypatch, rate):
    observer, clock, emitted = observer_with_clock(monkeypatch, rate)
    first = struct.pack("<h", 4000) * (rate // 10 + 1)
    second = struct.pack("<h", 5000) * (rate // 10)
    observer.on_server_event({"type": "session.output_audio.delta", "delta": base64.b64encode(first).decode()})
    clock[0] = 500
    observer.on_server_event({"type": "session.output_audio.delta", "delta": base64.b64encode(second).decode()})
    clock[0] = 1000
    observer.finish_session()
    assert len(emitted) == 1
    turn = emitted[0][0]
    assert (turn.start_ms, turn.end_ms) == (0, 601)
    assert turn.audio["assistant"].inserted_silence_ms == 400
    width = rate * 2 // 1000
    split = rate // 10 * 2
    expected = first[:split] + bytes(400 * width) + first[split:] + second + bytes(width - 2)
    assert turn_pcm(turn, "assistant") == expected


@pytest.mark.parametrize("gaps", [(1100,), (500, 600)])
def test_live_input_pauses_below_inactivity_do_not_fragment_on_delayed_server_events(monkeypatch, gaps):
    observer, clock, emitted = observer_with_clock(monkeypatch)
    cursor = 0
    expected = bytearray()
    captions = []
    for burst in range(len(gaps) + 1):
        if burst:
            cursor += gaps[burst - 1]
            expected.extend(bytes(48 * gaps[burst - 1]))
        for chunk in range(10):
            clock[0] = cursor + 100
            if chunk:
                text = "word "
                captions.append(text)
                observer.on_server_event(
                    {
                        "type": "session.input_transcript.delta",
                        "delta": text,
                        "start_ms": cursor - 100,
                        "end_ms": cursor,
                    }
                )
            observer.on_client_event({"type": "session.input_audio.append", "audio": b64()})
            expected.extend(base64.b64decode(b64()))
            cursor += 100
        clock[0] = cursor + 50
        captions.append("last ")
        observer.on_server_event(
            {"type": "session.input_transcript.delta", "delta": "last ", "start_ms": cursor - 100, "end_ms": cursor}
        )
    clock[0] = cursor + 100
    observer.finish_session()
    assert len(emitted) == 1
    turn = emitted[0][0]
    assert (turn.start_ms, turn.end_ms) == (0, cursor)
    assert turn.text["user"] == captions
    assert turn_pcm(turn, "user") == expected
    assert observer._state.late_transcripts == 0


def test_live_input_send_stall_is_recorded_as_a_pause(monkeypatch):
    observer, clock, emitted = observer_with_clock(monkeypatch)
    frame = struct.pack("<h", 2000) * 480
    encoded = base64.b64encode(frame).decode()
    for now_ms in range(20, 1001, 20):
        clock[0] = now_ms
        observer.on_client_event({"type": "session.input_audio.append", "audio": encoded})
    clock[0] = 1300
    for _ in range(15):
        observer.on_client_event({"type": "session.input_audio.append", "audio": encoded})
    observer.finish_session()
    assert len(emitted) == 1
    turn = emitted[0][0]
    assert (turn.start_ms, turn.end_ms) == (0, 1580)
    assert turn_pcm(turn, "user") == frame * 50 + bytes(280 * 48) + frame * 15


@pytest.mark.parametrize("finalization", ["traffic", "close", "gc"])
def test_live_disabled_mid_session_does_not_create_apm_payload_spans(
    openai, openai_llmobs, test_spans, sdk_live, monkeypatch, finalization
):
    clock = [0]
    monkeypatch.setattr(
        openai_live,
        "time",
        SimpleNamespace(time_ns=lambda: 1_000_000_000, monotonic=lambda: Fraction(clock[0], 1000)),
    )
    socket = Socket(events())
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    connection = openai.OpenAI().live.connect().enter()
    connection.recv()
    connection.session.input_audio.append(audio=b64())
    for _ in range(3):
        connection.recv()
    writer = openai_llmobs._instance._llmobs_span_writer
    openai_llmobs.disable()
    writer.enqueue.reset_mock()
    clock[0] = 5000
    if finalization == "traffic":
        connection.recv()
        connection.close()
    elif finalization == "close":
        connection.close()
    else:
        del connection
        gc.collect()
    assert spans(test_spans) == []
    writer.enqueue.assert_not_called()


def delegation_created(delegation_id="delegation-a", response_id="response-a"):
    return {
        "type": "session.delegation.created",
        "offset_ms": 0,
        "delegation": {"id": delegation_id, "target": "responses", "response_id": response_id},
    }


def backend_event(kind, delegation_id="delegation-a", **fields):
    return {"type": "response.event", "delegation_id": delegation_id, "event": {"type": kind, **fields}}


def backend_snapshot(response_id, **fields):
    return {"id": response_id, "model": "model-for-delegation", "output": [], **fields}


def backend_spans(llmobs):
    calls = llmobs._instance._llmobs_span_writer.enqueue.call_args_list
    return [call.args[0] for call in calls if "delegation_id" in call.args[0]["meta"].get("metadata", {})]


@pytest.mark.parametrize("replay", [False, True])
def test_live_delegation_meters_responses_once_across_tool_continuation(
    openai, openai_llmobs, sdk_live, monkeypatch, replay
):
    monkeypatch.setattr(openai_live, "time", SimpleNamespace(time_ns=lambda: 1_000_000_000, monotonic=lambda: 0))
    first_delta = backend_event("response.output_text.delta", item_id="text-a", sequence_number=6, delta="Looking up.")
    before_tool_result = [
        event for event in events() if event["type"] not in ("session.closed", "session.usage.updated")
    ] + [
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
        first_delta,
        backend_event(
            "response.output_item.done",
            item={
                "id": "item-a",
                "call_id": "call-a",
                "type": "function_call",
                "name": "lookup_order",
                "arguments": '{"sensitive":"do not export"}',
            },
        ),
        backend_event(
            "response.completed",
            response=backend_snapshot("response-a", usage={"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}),
        ),
    ]
    after_tool_result = [
        backend_event("response.created", response=backend_snapshot("response-b")),
        backend_event("response.output_text.delta", sequence_number=2, delta="Your order "),
        backend_event("response.output_text.delta", sequence_number=3, delta="shipped."),
        backend_event(
            "response.completed",
            response=backend_snapshot(
                "response-b",
                usage={
                    "input_tokens": 18,
                    "output_tokens": 5,
                    "total_tokens": 23,
                    "input_tokens_details": {"cached_tokens": 2},
                    "output_tokens_details": {"reasoning_tokens": 1},
                },
            ),
        ),
    ]
    if replay:
        before_tool_result += before_tool_result[4:]
        after_tool_result[1:1] = [first_delta, *after_tool_result[1:3]]
        after_tool_result += after_tool_result[:]
    socket = Socket(before_tool_result + after_tool_result + [events()[-1]])
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: socket)
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai_llmobs.workflow(name="application") as application:
            with openai.OpenAI().live.connect() as connection:
                connection.recv_bytes()
                connection.session.input_audio.append(audio=b64())
                for _ in before_tool_result[1:]:
                    connection.recv_bytes()
                assert not backend_spans(openai_llmobs)
                connection.send(
                    {
                        "type": "response.item.create",
                        "item": {"type": "function_call_output", "call_id": "call-a", "output": "private tool result"},
                    }
                )
                connection.send({"type": "response.create"})
                for _ in after_tool_result:
                    connection.recv_bytes()
                connection.recv_bytes()
    payloads = backend_spans(openai_llmobs)
    by_name = {e["name"] for e in payloads}
    assert by_name == {"OpenAI Live delegation", "OpenAI.createResponse"}
    assert len(payloads) == 3
    workflow = next(e for e in payloads if e["name"] == "OpenAI Live delegation")
    response_a, response_b = sorted(
        (e for e in payloads if e["name"] == "OpenAI.createResponse"),
        key=lambda e: e["meta"]["metadata"]["response_id"],
    )
    for e in (response_a, response_b):
        assert e["parent_id"] == workflow["span_id"]
        assert e["trace_id"] == workflow["trace_id"]
        assert e["session_id"] == workflow["session_id"] == "live-sdk-test"
    assert workflow["parent_id"] == "undefined"
    assert any(link["span_id"] == str(application.span_id) for link in workflow["span_links"])
    assert_llmobs_span_data(
        workflow, span_kind="workflow", metadata={"response_count": 2, "tool_count": 1, "partial": False}
    )
    metadata = workflow["meta"]["metadata"]
    assert metadata["tools"][0]["name"] == "lookup_order"
    assert metadata["tools"][0]["status"] == "result_sent"
    assert response_a["metrics"] == {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
    assert response_b["metrics"] == {
        "input_tokens": 18,
        "output_tokens": 5,
        "total_tokens": 23,
        "cache_read_input_tokens": 2,
        "reasoning_output_tokens": 1,
    }
    assert_llmobs_span_data(
        response_a, span_kind="llm", output_messages=[{"role": "assistant", "content": "Looking up."}]
    )
    assert_llmobs_span_data(
        response_b, span_kind="llm", output_messages=[{"role": "assistant", "content": "Your order shipped."}]
    )
    assert "sensitive" not in json.dumps(payloads)
    assert "private tool result" not in json.dumps(payloads)
    voice_spans = [call.args[0] for call in live_enqueues(openai_llmobs._instance._llmobs_span_writer)]
    assert len(voice_spans) == 4
    voice_workflow = next(e for e in voice_spans if e["name"] == "gpt live audio turn")
    assert any(
        (link["trace_id"], link["span_id"]) == (voice_workflow["trace_id"], voice_workflow["span_id"])
        for link in workflow["span_links"]
    )


@pytest.mark.asyncio
async def test_live_delegation_interleaved_responses_have_independent_spans(
    openai, openai_llmobs, sdk_live, monkeypatch
):
    pytest.importorskip("websockets")
    messages = [
        events()[0],
        delegation_created(),
        delegation_created("delegation-b", "response-b"),
        backend_event("response.created", response=backend_snapshot("response-a")),
        backend_event("response.created", "delegation-b", response=backend_snapshot("response-b")),
        # A mismatched envelope and an unassociated response must not create children.
        backend_event("response.failed", "delegation-b", response=backend_snapshot("response-a")),
        backend_event("response.completed", None, response=backend_snapshot("unknown")),
        backend_event("response.completed", None, response=backend_snapshot("response-a")),
        backend_event(
            "response.failed", "delegation-b", response=backend_snapshot("response-b", error={"code": "backend_error"})
        ),
        events()[-1],
    ]

    async def connect(*args, **kwargs):
        return AsyncSocket(messages)

    monkeypatch.setattr("openai.lib._websocket._WebSocketConnect", connect)
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        async with openai.AsyncOpenAI().live.connect() as connection:
            for _ in messages:
                await connection.recv_bytes()
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 4
    for delegation_id, status in (("delegation-a", "ok"), ("delegation-b", "error")):
        group = [e for e in payloads if e["meta"]["metadata"]["delegation_id"] == delegation_id]
        root = next(e for e in group if e["name"] == "OpenAI Live delegation")
        response = next(e for e in group if e["name"] == "OpenAI.createResponse")
        assert root["status"] == response["status"] == status
        assert response["parent_id"] == root["span_id"]


@pytest.mark.parametrize("forked", [False, True])
def test_live_delegation_survives_iterator_eof_and_same_session_reconnect(
    openai, openai_llmobs, sdk_live, monkeypatch, forked
):
    pytest.importorskip("websockets")
    from websockets.exceptions import ConnectionClosedError

    class DisconnectingSocket(Socket):
        def recv(self, **kwargs):
            if not self.messages:
                raise ConnectionClosedError(None, None)
            return super().recv(**kwargs)

    initial = [
        events()[0],
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
        backend_event(
            "response.output_item.done",
            item={"id": "item-a", "call_id": "call-a", "type": "function_call", "name": "lookup_order"},
        ),
        backend_event("response.completed", response=backend_snapshot("response-a")),
    ]
    continued = initial + [
        backend_event("response.created", response=backend_snapshot("response-b")),
        backend_event("response.completed", response=backend_snapshot("response-b")),
        events()[-1],
    ]

    class FailedFlushSocket(Socket):
        def send(self, data, **kwargs):
            raise ConnectionClosedError(None, None)

    failed = FailedFlushSocket([])
    replacement = Socket(continued)
    sockets = iter([DisconnectingSocket(initial), failed, replacement])
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: next(sockets))

    def on_reconnecting(event):
        for index in range(32):
            connection.send_raw(
                json.dumps(
                    {
                        "type": "response.item.create",
                        "item": {"type": "function_call_output", "call_id": f"unknown-{index}", "output": "ok"},
                    }
                )
            )
        # The real SDK buffers this send and flushes it on the replacement
        # transport before reading the provider's session.started event.
        connection.send(
            {
                "type": "response.item.create",
                "item": {"type": "function_call_output", "call_id": "call-a", "output": "ok"},
            }
        )
        return {}

    resource = openai.OpenAI().live
    options = {"on_reconnecting": on_reconnecting, "initial_delay": 0, "max_delay": 0}
    manager = resource.forks.connect(session_id="source-session", **options) if forked else resource.connect(**options)
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with manager as connection:
            stream = iter(connection)
            for _ in initial:
                next(stream)
            assert next(stream).type == "session.started"
            assert failed.closed
            assert replacement.sent
            assert not backend_spans(openai_llmobs)
            for _ in continued[1:]:
                next(stream)
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 3
    assert {e["meta"]["metadata"].get("response_id") for e in payloads} == {None, "response-a", "response-b"}
    root = next(e for e in payloads if e["name"] == "OpenAI Live delegation")
    assert root["meta"]["metadata"]["tools"][0]["status"] == "result_sent"
    assert root["meta"]["metadata"]["partial"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_live_delegation_flushes_once_on_async_disconnect(
    openai, openai_llmobs, sdk_live, monkeypatch, reconnect
):
    pytest.importorskip("websockets")
    from websockets.exceptions import ConnectionClosedError

    class DisconnectingSocket(AsyncSocket):
        async def recv(self, **kwargs):
            if not self.messages:
                raise ConnectionClosedError(None, None)
            return await super().recv(**kwargs)

    initial = [
        events()[0],
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
    ]
    sockets = iter([DisconnectingSocket(initial), DisconnectingSocket([events()[0]])])

    async def connect(*args, **kwargs):
        return next(sockets)

    reads = []

    def on_reconnecting(event):
        reads.append(asyncio.create_task(read_outside_iterator()))
        return {}

    async def read_outside_iterator():
        await read_ready.wait()
        await connection.recv_bytes()

    read_ready = asyncio.Event()
    monkeypatch.setattr("openai.lib._websocket._WebSocketConnect", connect)
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        async with openai.AsyncOpenAI().live.connect(
            on_reconnecting=on_reconnecting if reconnect else None, initial_delay=0, max_delay=0
        ) as connection:
            stream = connection.__aiter__()
            for _ in initial:
                await stream.__anext__()
            if reconnect:
                assert (await stream.__anext__()).type == "session.started"
                assert not backend_spans(openai_llmobs)
                read_ready.set()
            with pytest.raises(ConnectionClosedError):
                if reconnect:
                    await reads[0]
                else:
                    await stream.__anext__()
            assert len(backend_spans(openai_llmobs)) == 2
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 2
    assert all(e["meta"]["metadata"]["partial"] for e in payloads)
    response = next(e for e in payloads if e["name"] == "OpenAI.createResponse")
    assert response["duration"] == 0


def test_live_delegation_flushes_once_on_explicit_close(openai, openai_llmobs, sdk_live, monkeypatch):
    messages = [
        events()[0],
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
    ]
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket(messages))
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai.OpenAI().live.connect() as connection:
            for _ in messages:
                connection.recv_bytes()
            connection.close()
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 2
    assert all(e["meta"]["metadata"]["partial"] for e in payloads)
    assert all(not e["metrics"] for e in payloads)


def test_live_delegation_records_hosted_tools_without_extra_llm_spans(openai, openai_llmobs, sdk_live, monkeypatch):
    initial = events()[0]
    tools = [{"id": f"search-{i}", "type": "web_search_call", "status": "in_progress"} for i in range(3)]
    messages = [
        initial,
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
        *(backend_event("response.output_item.added", item=tool) for tool in tools),
        *(backend_event("response.web_search_call.completed", item_id=tool["id"]) for tool in tools),
        backend_event("response.completed", response=backend_snapshot("response-a")),
        events()[-1],
    ]
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket(messages))
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai.OpenAI().live.connect() as connection:
            for _ in messages:
                connection.recv_bytes()
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 2
    root = next(e for e in payloads if e["name"] == "OpenAI Live delegation")
    assert root["meta"]["metadata"]["tool_count"] == 3
    assert [tool["status"] for tool in root["meta"]["metadata"]["tools"]] == ["completed"] * 3


@pytest.mark.parametrize("submit_result", [False, True])
def test_live_delegation_tool_status_follows_execution_mode(
    openai, openai_llmobs, sdk_live, monkeypatch, submit_result
):
    tool_items = [
        {
            "type": "shell_call",
            "id": "shell",
            "call_id": "call-shell",
            "status": "completed",
            "environment": {"type": "container_reference"},
        },
        {
            "type": "tool_search_call",
            "id": "search",
            "call_id": "call-search",
            "status": "completed",
            "execution": "client",
        },
    ]
    messages = [
        events()[0],
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
        *(backend_event("response.output_item.done", item=item) for item in tool_items),
        backend_event("response.completed", response=backend_snapshot("response-a")),
        events()[-1],
    ]
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket(messages))
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai.OpenAI().live.connect() as connection:
            for _ in messages[:-1]:
                connection.recv_bytes()
            if submit_result:
                connection.send_raw(
                    json.dumps(
                        {
                            "type": "response.item.create",
                            "item": {"type": "tool_search_output", "call_id": "call-search", "tools": []},
                        }
                    )
                )
            connection.recv_bytes()
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 2
    root = next(e for e in payloads if e["name"] == "OpenAI Live delegation")
    assert_llmobs_span_data(
        root,
        span_kind="workflow",
        metadata={"pending_tool_results": int(not submit_result), "partial": not submit_result},
    )
    assert [tool["status"] for tool in root["meta"]["metadata"]["tools"]] == [
        "completed",
        "result_sent" if submit_result else "requested",
    ]


def test_live_delegation_uses_updated_model_and_distributed_context(openai, openai_llmobs, sdk_live, monkeypatch):
    started = events()[0]
    started["session"]["delegation"] = {"responses": {"model": "initial-model"}}
    messages = [
        started,
        {"type": "session.updated", "session": {"delegation": {"responses": {"model": "updated-model"}}}},
        delegation_created(),
        events()[-1],
    ]
    upstream_trace_id = "000000000000000000000000000000ab"
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: Socket(messages))
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        openai_llmobs.activate_distributed_headers(
            {"baggage": f"llmobs.parent_id=123,llmobs.trace_id={upstream_trace_id},llmobs.ml_app=upstream"}
        )
        try:
            with openai.OpenAI().live.connect() as connection:
                for _ in messages:
                    connection.recv_bytes()
        finally:
            openai_llmobs.activate_distributed_headers({})
    (root,) = backend_spans(openai_llmobs)
    assert_llmobs_span_data(
        root,
        span_kind="workflow",
        metadata={"backend_model": "updated-model", "backend_model_source": "session", "response_count": 0},
    )
    assert "ml_app:upstream" in root["tags"]
    assert root["trace_id"] != upstream_trace_id
    assert any((link["trace_id"], link["span_id"]) == (upstream_trace_id, "123") for link in root["span_links"])


def test_live_delegation_separates_replacement_session_ids(openai, openai_llmobs, sdk_live, monkeypatch):
    initial = [
        events()[0],
        delegation_created(),
        backend_event("response.created", response=backend_snapshot("response-a")),
    ]
    started = events()[0]
    started["session"]["id"] = "replacement-session"
    second = [
        started,
        *initial[1:],
        backend_event("response.completed", response=backend_snapshot("response-a")),
        events()[-1],
    ]
    sockets = iter([Socket(initial), Socket(second)])
    mock_sync_connect(monkeypatch, lambda *args, **kwargs: next(sockets))
    with openai_llmobs.routing_context(dd_api_key="owner-placeholder", dd_site="datad0g.com"):
        with openai.OpenAI().live.connect(on_reconnecting=lambda event: {}, initial_delay=0, max_delay=0) as connection:
            for _ in initial:
                connection.recv_bytes()
            assert connection._reconnect(OSError("wire failure"))
            for _ in second:
                connection.recv_bytes()
    payloads = backend_spans(openai_llmobs)
    assert len(payloads) == 4
    assert {e["session_id"]: e["meta"]["metadata"]["partial"] for e in payloads} == {
        "live-sdk-test": True,
        "replacement-session": False,
    }
