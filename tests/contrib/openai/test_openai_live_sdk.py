"""Primary Live SDK transport coverage; all network traffic uses local fake sockets."""

import asyncio
import base64
import gc
import io
import json
import struct
from types import SimpleNamespace
import wave

import pytest

from ddtrace.contrib.internal.openai import _live
from ddtrace.llmobs._integrations import openai_live
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct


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

    original = sdk_live.LiveConnectionManager._connect_ws.__wrapped__
    unpatch()
    assert sdk_live.LiveConnectionManager._connect_ws is original
    patch()
    wrapped = sdk_live.LiveConnectionManager.__dict__["_connect_ws"]
    patch()
    assert sdk_live.LiveConnectionManager.__dict__["_connect_ws"] is wrapped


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
