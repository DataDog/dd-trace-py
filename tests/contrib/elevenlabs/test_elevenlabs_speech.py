import asyncio
import base64
import io
import json
import time
import wave

from elevenlabs import AsyncElevenLabs
from elevenlabs import AudioFormat
from elevenlabs import CommitStrategy
from elevenlabs import ElevenLabs
from elevenlabs import realtime_tts
from elevenlabs.core.api_error import ApiError
import httpx
import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedOK
from websockets.frames import Close

from ddtrace import config
from ddtrace.contrib.internal.elevenlabs.patch import patch
from ddtrace.contrib.internal.elevenlabs.patch import unpatch
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._integrations import elevenlabs_scribe
from ddtrace.llmobs._integrations import elevenlabs_speech
from ddtrace.llmobs._prompts.prompt import ManagedPrompt
from tests.contrib.elevenlabs.test_elevenlabs_llmobs import rows


PCM = b"\x01\x00" * 160
ENCODED = base64.b64encode(PCM).decode()
TRANSCRIPT = {"text": "hello", "language_code": "eng", "language_probability": 0.99, "words": []}


def _wav():
    value = io.BytesIO()
    with wave.open(value, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(PCM)
    return value.getvalue()


def _http(request):
    path = request.url.path
    if path.endswith("/speech-to-text"):
        content = request.read()
        if b'name="webhook"\r\n\r\ntrue' in content:
            payload = {"message": "accepted", "request_id": "queued"}
        elif b'name="use_multi_channel"\r\n\r\ntrue' in content:
            payload = {"transcripts": [{**TRANSCRIPT, "channel_index": 0}, {**TRANSCRIPT, "channel_index": 1}]}
        else:
            payload = {**TRANSCRIPT, "transcription_id": "stt-1", "audio_duration_secs": 0.01}
        return httpx.Response(200, json=payload)
    if path.endswith("/stream/with-timestamps"):
        return httpx.Response(
            200,
            content=json.dumps({"audio_base64": ENCODED}) + "\n",
            headers={"character-cost": "3", "content-type": "application/json"},
        )
    if path.endswith("/with-timestamps"):
        return httpx.Response(200, json={"audio_base64": ENCODED}, headers={"character-cost": "3"})
    if path.endswith("/error/stream"):
        return httpx.Response(429, json={"detail": "rate limited"})
    return httpx.Response(200, content=PCM, headers={"character-cost": "3", "content-type": "audio/pcm"})


def _assert_wav(message):
    part = message["audio_parts"][0]
    assert part["mime_type"] == "audio/wav"
    with wave.open(io.BytesIO(base64.b64decode(part["content"])), "rb") as wav:
        assert wav.getframerate() == 16000
        assert wav.readframes(wav.getnframes()) == PCM


async def _tts_response(method, response, asynchronous):
    if method == "convert_with_timestamps":
        data = await response if asynchronous else response
        return base64.b64decode(data.audio_base_64)
    chunks = [chunk async for chunk in response] if asynchronous else list(response)
    if method == "stream_with_timestamps":
        return b"".join(base64.b64decode(chunk.audio_base_64) for chunk in chunks)
    return b"".join(chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("method", ["convert", "stream", "convert_with_timestamps", "stream_with_timestamps"])
async def test_http_tts_keeps_payload_and_parent(tracer, test_spans, asynchronous, method):
    transport = httpx.MockTransport(_http)
    if asynchronous:
        client = AsyncElevenLabs(api_key="test", httpx_client=httpx.AsyncClient(transport=transport))
    else:
        client = ElevenLabs(api_key="test", httpx_client=httpx.Client(transport=transport))
    with LLMObs.workflow(name="caller", session_id="app-session") as parent:
        response = getattr(client.text_to_speech, method)(
            "voice",
            text="hello",
            model_id="flash",
            output_format="pcm_16000",
        )
        result = await _tts_response(method, response, asynchronous)
        assert result == PCM
        assert LLMObs._instance._current_span() is parent
    captured = rows(test_spans)
    span, row = next((span, row) for span, row in captured if row["name"] == "elevenlabs text to speech")
    assert span.parent_id == parent.span_id
    assert row["parent_id"] == str(parent.span_id)
    assert row["session_id"] == "app-session"
    assert row["meta"]["metadata"]["operation"] == "text_to_speech." + method
    assert row["meta"]["metadata"]["character_cost"] == 3
    assert row["meta"]["input"]["messages"][0]["content"] == "hello"
    assert row["meta"]["model_name"] == "flash"
    _assert_wav(row["meta"]["output"]["messages"][0])
    assert len(captured) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_batch_stt_shapes_and_cursor(test_spans, asynchronous):
    transport = httpx.MockTransport(_http)
    if asynchronous:
        client = AsyncElevenLabs(api_key="test", httpx_client=httpx.AsyncClient(transport=transport))
    else:
        client = ElevenLabs(api_key="test", httpx_client=httpx.Client(transport=transport))
    with LLMObs.workflow(name="batch"):
        source = io.BytesIO(_wav())
        source.seek(12)
        response = client.speech_to_text.convert(model_id="scribe_v2", file=("test.wav", source, "audio/wav"))
        response = await response if asynchronous else response
        assert response.text == "hello"
        assert source.tell() == len(_wav())
        stereo = client.speech_to_text.convert(model_id="scribe_v2", file=_wav(), use_multi_channel=True)
        stereo = await stereo if asynchronous else stereo
        assert len(stereo.transcripts) == 2
        webhook = client.speech_to_text.with_raw_response.convert(
            model_id="scribe_v2",
            cloud_storage_url="https://example.test/secret?token=secret",
            webhook=True,
        )
        webhook = await webhook if asynchronous else webhook
        assert webhook.data.request_id == "queued"

    events = [row["meta"] for _, row in rows(test_spans) if row["name"] == "elevenlabs speech to text"]
    single = next(meta for meta in events if meta["metadata"].get("transcription_id") == "stt-1")
    assert single["metadata"]["audio_duration_secs"] == 0.01
    _assert_wav(single["input"]["messages"][0])
    assert single["output"]["messages"][0]["content"] == "hello"
    multi = next(meta for meta in events if meta["metadata"].get("use_multi_channel"))
    assert multi["metadata"]["transcript_channel_indices"] == [0, 1]
    assert len(multi["output"]["messages"]) == 2
    queued = next(meta for meta in events if meta["metadata"].get("webhook"))
    assert queued["metadata"]["transcription_status"] == "submitted"
    assert queued["metadata"]["audio_source"] == "url"
    assert "messages" not in queued.get("output", {})
    assert "secret" not in json.dumps(queued)


@pytest.mark.parametrize(
    "options",
    [
        {"enable_logging": False},
        {"enable_logging": True, "request_options": {"additional_query_parameters": {"enable_logging": False}}},
        {"request_options": {"additional_query_parameters": {"enable_logging": "false"}}},
    ],
)
def test_http_logging_opt_out_excludes_audio_transcripts_and_managed_prompt(test_spans, options):
    def transport(request):
        assert request.url.params["enable_logging"] == "false"
        return _http(request)

    client = ElevenLabs(api_key="test", httpx_client=httpx.Client(transport=httpx.MockTransport(transport)))
    prompt = ManagedPrompt(id="tts-prompt", version="1", label=None, source="registry", template="Say {{name}}")
    assert list(
        client.text_to_speech.stream(
            "voice", text=prompt.format(name="private-value"), output_format="pcm_16000", **options
        )
    ) == [PCM]
    assert client.speech_to_text.convert(model_id="scribe_v2", file=_wav(), **options).text == "hello"

    events = [row["meta"] for _, row in rows(test_spans)]
    assert len(events) == 2
    for meta in events:
        assert "messages" not in meta.get("input", {})
        assert "messages" not in meta.get("output", {})
        assert "audio_parts" not in json.dumps(meta)
        assert "tts-prompt" not in json.dumps(meta)
        assert "private-value" not in json.dumps(meta)
        assert "hello" not in json.dumps(meta)


@pytest.mark.parametrize(
    ("fmt", "encoded", "sample"), [("ulaw_8000", b"\xff", b"\x00\x00"), ("alaw_8000", b"\xd5", b"\x08\x00")]
)
def test_telephony_audio_decodes_in_bounded_chunks(monkeypatch, fmt, encoded, sample):
    sizes = []
    decode = elevenlabs_speech.g711_to_pcm16

    def tracked_decode(data, codec):
        sizes.append(len(data))
        return decode(data, codec)

    monkeypatch.setattr(elevenlabs_speech, "g711_to_pcm16", tracked_decode)
    sample_count = 32769
    part = elevenlabs_speech.audio_part(encoded * sample_count, fmt)
    assert part["mime_type"] == "audio/wav"
    with wave.open(io.BytesIO(base64.b64decode(part["content"])), "rb") as wav:
        assert wav.getframerate() == 8000
        assert wav.readframes(wav.getnframes()) == sample * sample_count
    assert len(sizes) > 1 and max(sizes) <= 16 * 1024


def test_stream_no_consumption_early_close_unpatch_and_failure(test_spans):
    transport = httpx.MockTransport(_http)
    client = ElevenLabs(api_key="test", httpx_client=httpx.Client(transport=transport))
    with LLMObs.workflow(name="caller") as parent:
        unused = client.text_to_speech.convert("voice", text="unused")
        unused.close()
        stream = client.text_to_speech.stream("voice", text="hello", output_format="pcm_16000")
        assert next(stream) == PCM
        assert LLMObs._instance._current_span() is parent
        unpatch()
        try:
            stream.close()
            assert list(client.text_to_speech.stream("voice", text="unpatched")) == [PCM]
        finally:
            patch()
        with pytest.raises(ApiError):
            list(client.text_to_speech.stream("error", text="provider error", request_options={"max_retries": 0}))
    speech = [(span, row) for span, row in rows(test_spans) if row["name"] == "elevenlabs text to speech"]
    assert len(speech) == 2
    partial, failed = sorted(speech, key=lambda pair: pair[0].start_ns)
    assert partial[1]["meta"]["metadata"]["stream_incomplete"] is True
    assert not partial[0].error
    assert failed[0].error


def test_raw_stream_preserves_response_and_default_audio_format(test_spans):
    client = ElevenLabs(api_key="test", httpx_client=httpx.Client(transport=httpx.MockTransport(_http)))
    with client.text_to_speech.with_raw_response.stream_with_timestamps("voice", text="hello") as response:
        assert response.status_code == 200
        assert response.headers["character-cost"] == "3"
        assert next(response.data).audio_base_64 == ENCODED
    [(span, row)] = rows(test_spans)
    assert span.resource == "text_to_speech.stream_with_timestamps"
    assert row["meta"]["output"]["messages"][0]["audio_parts"][0]["mime_type"] == "audio/mpeg"
    assert row["meta"]["model_name"] == "eleven_multilingual_v2"


@pytest.mark.asyncio
async def test_async_tts_cancellation_after_audio(test_spans):
    read_started = asyncio.Event()
    release = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield PCM
            read_started.set()
            await release.wait()

    def respond(request):
        return httpx.Response(200, stream=Body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = AsyncElevenLabs(api_key="test", httpx_client=http)
        response = client.text_to_speech.stream("voice", text="hello", request_options={"chunk_size": len(PCM)})
        assert await response.__anext__() == PCM
        task = asyncio.create_task(response.__anext__())
        await asyncio.wait_for(read_started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await response.aclose()
    [(span, row)] = rows(test_spans)
    assert span.error
    assert row["meta"]["metadata"]["stream_incomplete"] is True


def test_realtime_tts_observes_text_and_audio_lazily(monkeypatch, test_spans):
    sent = []
    consumed = []

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send(self, raw):
            sent.append(json.loads(raw)["text"])

        def recv(self, *args):
            if len(sent) == 4:
                # Both the SDK and the instrumentation must handle normal end.
                raise ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True)
            return json.dumps({"audio": ENCODED})

    monkeypatch.setattr(realtime_tts, "connect", lambda *args, **kwargs: Socket())

    def text():
        for word in ("one ", "two "):
            consumed.append(word)
            yield word

    client = ElevenLabs(api_key="test")
    result = client.text_to_speech.convert_realtime("voice", text=text(), output_format="pcm_16000", model_id="flash")
    assert consumed == []
    assert list(result) == [PCM, PCM]
    assert sent[0] == " " and sent[-1] == ""
    assert [chunk.strip() for chunk in sent[1:-1]] == ["one", "two"]
    [(_, row)] = rows(test_spans)
    assert row["meta"]["input"]["messages"][0]["content"] == "one two "
    assert row["meta"]["metadata"]["operation"] == "text_to_speech.convert_realtime"


@pytest.mark.asyncio
@pytest.mark.parametrize("timed", [False, True])
@pytest.mark.parametrize("leading_empty", [False, True])
@pytest.mark.parametrize("clip_limit", [1, 2])
async def test_realtime_stt_sdk_commits_identical_segments(monkeypatch, test_spans, timed, leading_empty, clip_limit):
    monkeypatch.setattr(elevenlabs_scribe, "RAW_AUDIO_LIMIT", len(PCM) * 3 // 2)
    monkeypatch.setattr(elevenlabs_scribe, "LLMOBS_AUDIO_INLINE_MAX_BYTES", clip_limit * len(base64.b64encode(_wav())))
    half_audio = base64.b64encode(PCM[: len(PCM) // 2]).decode()
    transcripts = ["", "hello", "hello"] if leading_empty else ["hello", "hello"]

    async def provider(socket):
        await socket.send(
            json.dumps(
                {
                    "message_type": "session_started",
                    "session_id": "stt-session",
                    "config": {"audio_format": "pcm_16000", "model_id": "scribe_v2_realtime"},
                }
            )
        )
        count = 0
        async for raw in socket:
            message = json.loads(raw)
            if not message["commit"]:
                continue
            text = transcripts[count]
            await socket.send(json.dumps({"message_type": "partial_transcript", "text": text[:2]}))
            await socket.send(json.dumps({"message_type": "committed_transcript", "text": text}))
            if timed:
                await socket.send(
                    json.dumps(
                        {
                            "message_type": "committed_transcript_with_timestamps",
                            "text": text,
                            "language_code": "eng",
                            "words": [{"start": count / 100, "end": (count + 1) / 100}] if text else [],
                        }
                    )
                )
            count += 1

    async with serve(provider, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = ElevenLabs(api_key="test", base_url=f"http://127.0.0.1:{port}")
        with LLMObs.workflow(name="caller", session_id="app-session") as parent:
            connection = await client.speech_to_text.realtime.connect(
                {
                    "model_id": "scribe_v2_realtime",
                    "audio_format": AudioFormat.PCM_16000,
                    "sample_rate": 16000,
                    "commit_strategy": CommitStrategy.MANUAL,
                    "include_timestamps": timed,
                }
            )
            delivered = asyncio.Queue()
            connection.on(
                "committed_transcript_with_timestamps" if timed else "committed_transcript", delivered.put_nowait
            )
            for text in transcripts:
                await connection.send({"audio_base_64": half_audio})
                await connection.send({"audio_base_64": half_audio})
                await connection.commit()
                assert (await asyncio.wait_for(delivered.get(), 2))["text"] == text
                assert LLMObs._instance._current_span() is parent
            await connection.close()
    captured = rows(test_spans)
    root, session = next((span, row) for span, row in captured if row["name"] == "elevenlabs realtime transcription")
    segments = [(span, row) for span, row in captured if row["name"] == "elevenlabs realtime speech to text"]
    assert session["parent_id"] == str(parent.span_id)
    assert session["meta"]["metadata"]["provider_session_id"] == "stt-session"
    assert session["meta"]["metadata"]["committed_segments"] == 2
    assert session["meta"]["span"]["kind"] == "llm"
    assert session["meta"]["model_provider"] == "elevenlabs"
    assert session["meta"]["model_name"] == "scribe_v2_realtime"
    assert session["meta"]["metadata"]["audio_segment_indices"] == list(range(1, clip_limit + 1))
    clips = session["meta"]["input"]["messages"][0]["audio_parts"]
    assert len(clips) == clip_limit
    for clip in clips:
        _assert_wav({"audio_parts": [clip]})
    assert not root.error
    assert len(segments) == 2
    assert {row["meta"]["metadata"]["segment_index"] for _, row in segments} == {1, 2}
    for span, row in segments:
        assert span.parent_id == root.span_id
        assert row["parent_id"] == str(root.span_id)
        assert row["session_id"] == "app-session"
        assert row["meta"]["span"]["kind"] == "workflow"
        assert "model_name" not in row["meta"]
        assert row["meta"]["output"]["value"] == "hello"
        assert "messages" not in row["meta"].get("input", {})
        metadata = row["meta"]["metadata"]
        if metadata["segment_index"] <= clip_limit:
            assert metadata["audio_timing_source"] == "manual_commit"
        else:
            assert metadata["audio_omitted"]
        if timed:
            assert row["meta"]["metadata"]["language_code"] == "eng"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_one_clip", [False, True])
async def test_realtime_stt_recovers_after_unsolicited_empty_commit(monkeypatch, test_spans, limit_one_clip):
    if limit_one_clip:
        monkeypatch.setattr(config, "_llmobs_event_size_limit", 8192 + len(base64.b64encode(_wav())) + 80)
    release_second_commit = asyncio.Event()
    transcripts = iter(("boundary", "second", "third"))

    async def provider(socket):
        await socket.send(json.dumps({"message_type": "session_started", "session_id": "scribe"}))
        await socket.recv()
        await socket.send(json.dumps({"message_type": "committed_transcript", "text": ""}))
        async for raw in socket:
            if not json.loads(raw)["commit"]:
                continue
            text = next(transcripts)
            if text == "second":
                await release_second_commit.wait()
            await socket.send(json.dumps({"message_type": "committed_transcript", "text": text}))

    async with serve(provider, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = ElevenLabs(api_key="test", base_url=f"http://127.0.0.1:{port}")
        connection = await client.speech_to_text.realtime.connect(
            {
                "model_id": "scribe_v2_realtime",
                "audio_format": AudioFormat.PCM_16000,
                "sample_rate": 16000,
                "commit_strategy": CommitStrategy.MANUAL,
            }
        )
        delivered = asyncio.Queue()
        connection.on("committed_transcript", delivered.put_nowait)

        await connection.send({"audio_base_64": ENCODED})
        assert (await asyncio.wait_for(delivered.get(), 2))["text"] == ""
        await connection.send({"audio_base_64": ENCODED})
        await connection.commit()
        assert (await asyncio.wait_for(delivered.get(), 2))["text"] == "boundary"

        await connection.send({"audio_base_64": ENCODED})
        await connection.commit()
        await connection.send({"audio_base_64": ENCODED})
        third_sent_ns = time.time_ns()
        release_second_commit.set()
        assert (await asyncio.wait_for(delivered.get(), 2))["text"] == "second"
        await connection.commit()
        assert (await asyncio.wait_for(delivered.get(), 2))["text"] == "third"
        await connection.close()

    captured = rows(test_spans)
    [session] = [row for _, row in captured if row["name"] == "elevenlabs realtime transcription"]
    segments = {
        row["meta"]["output"]["value"]: (span, row["meta"]["metadata"])
        for span, row in captured
        if row["name"] == "elevenlabs realtime speech to text"
    }
    assert set(segments) == {"boundary", "second", "third"}
    assert segments["boundary"][1]["audio_omitted"]
    assert segments["second"][1]["audio_timing_source"] == "manual_commit"
    third, third_meta = segments["third"]
    assert third.start_ns <= third_sent_ns
    assert third.duration_ns > 0
    expected_indices = [2] if limit_one_clip else [2, 3]
    assert session["meta"]["metadata"]["audio_segment_indices"] == expected_indices
    clips = session["meta"]["input"]["messages"][0]["audio_parts"]
    assert len(clips) == len(expected_indices)
    for clip in clips:
        _assert_wav({"audio_parts": [clip]})
    if limit_one_clip:
        assert third_meta["audio_omitted"]


def test_oversized_stt_audio_keeps_transcript(monkeypatch, test_spans):
    monkeypatch.setattr(elevenlabs_speech, "RAW_AUDIO_LIMIT", 16)
    client = ElevenLabs(api_key="test", httpx_client=httpx.Client(transport=httpx.MockTransport(_http)))
    assert client.speech_to_text.convert(model_id="scribe_v2", file=_wav()).text == "hello"
    [(_, row)] = rows(test_spans)
    assert row["meta"]["metadata"]["audio_omitted"]
    assert "audio_parts" not in row["meta"]["input"]["messages"][0]
    assert row["meta"]["output"]["messages"][0]["content"] == "hello"


@pytest.mark.asyncio
async def test_realtime_stt_ambiguous_enrichment_and_later_provider_error(test_spans):
    async def provider(socket):
        await socket.send(json.dumps({"message_type": "session_started", "session_id": "scribe"}))
        await socket.recv()
        for event in (
            {"message_type": "committed_transcript", "text": "repeat"},
            {"message_type": "committed_transcript", "text": "repeat"},
            {
                "message_type": "committed_transcript_with_timestamps",
                "text": "repeat",
                "language_code": "eng",
                "words": [{"start": 0, "end": 0.01}],
            },
            {"message_type": "transcriber_error"},
        ):
            await socket.send(json.dumps(event))
        await socket.close()

    async with serve(provider, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = AsyncElevenLabs(api_key="test", base_url=f"http://127.0.0.1:{port}")
        connection = await client.speech_to_text.realtime.connect(
            {
                "model_id": "scribe_v2_realtime",
                "audio_format": AudioFormat.PCM_16000,
                "sample_rate": 16000,
                "commit_strategy": CommitStrategy.VAD,
                "include_timestamps": True,
            }
        )
        closed = asyncio.Event()
        connection.on("close", lambda *args: closed.set())
        await connection.send({"audio_base_64": ENCODED})
        await asyncio.wait_for(closed.wait(), 2)
        await connection.close()

    captured = rows(test_spans)
    [root] = [(span, row) for span, row in captured if row["name"] == "elevenlabs realtime transcription"]
    assert root[0].error
    assert root[1]["meta"]["span"]["kind"] == "llm"
    assert root[1]["meta"]["metadata"]["error_type"] == "transcriber_error"
    segments = [(span, row) for span, row in captured if row["name"] == "elevenlabs realtime speech to text"]
    assert len(segments) == 2
    assert all(not span.error for span, _ in segments)
    assert all(row["session_id"] == "scribe" for _, row in segments)
    assert all(row["meta"]["metadata"]["audio_omitted"] for _, row in segments)
    assert all("language_code" not in row["meta"]["metadata"] for _, row in segments)
