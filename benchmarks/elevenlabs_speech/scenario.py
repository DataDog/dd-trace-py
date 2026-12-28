"""Measure standalone speech tracing with deterministic SDK transport responses."""

import asyncio
import base64
import json

import bm
from bm.utils import drop_telemetry_events
from bm.utils import drop_traces


def _tts():
    from elevenlabs import ElevenLabs
    import httpx

    payload = b"\x01\x00" * 16_000 * 5
    http = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload)))
    client = ElevenLabs(api_key="benchmark", httpx_client=http)

    def run(loops):
        for _ in range(loops):
            for _ in client.text_to_speech.stream("voice", text="Synthetic speech.", output_format="pcm_16000"):
                pass

    return run, http.close


def _stt():
    from elevenlabs import AudioFormat
    from elevenlabs import ElevenLabs
    from elevenlabs.realtime import scribe

    audio = base64.b64encode(b"\x01\x00" * 3200).decode()
    started = json.dumps({"message_type": "session_started", "session_id": "benchmark"})
    committed = json.dumps({"message_type": "committed_transcript", "text": "Synthetic speech."})
    end = object()

    class Socket:
        def __init__(self):
            self.events = asyncio.Queue()
            self.events.put_nowait(started)

        def __aiter__(self):
            return self

        async def __anext__(self):
            value = await self.events.get()
            if value is end:
                raise StopAsyncIteration
            return value

        async def send(self, raw):
            if '"commit": true' in raw:
                self.events.put_nowait(committed)

        async def close(self, *args):
            self.events.put_nowait(end)

    async def connect(*args, **kwargs):
        return Socket()

    original = scribe.websocket_connect
    scribe.websocket_connect = connect
    client = ElevenLabs(api_key="benchmark")
    loop = asyncio.new_event_loop()

    async def receive(loops):
        for _ in range(loops):
            connection = await client.speech_to_text.realtime.connect(
                {
                    "model_id": "scribe_v2_realtime",
                    "audio_format": AudioFormat.PCM_16000,
                    "sample_rate": 16000,
                }
            )
            received = asyncio.Event()
            connection.on("committed_transcript", lambda _: received.set())
            for _ in range(5):
                for _ in range(25):
                    await connection.send({"audio_base_64": audio})
                await connection.commit()
                await received.wait()
                received.clear()
            await connection.close()

    def run(loops):
        loop.run_until_complete(receive(loops))

    def close():
        loop.close()
        scribe.websocket_connect = original

    return run, close


class ElevenLabsSpeech(bm.Scenario):
    mode: str

    def run(self):
        from ddtrace import patch
        from ddtrace.llmobs import LLMObs
        from ddtrace.trace import tracer

        LLMObs.enable(ml_app="speech-benchmark", agentless_enabled=False, integrations_enabled=False)
        writer = LLMObs._instance._llmobs_span_writer
        writer.stop()
        # Discard events after serialization without retaining buffers across loops.
        writer.enqueue = lambda *args, **kwargs: None
        drop_traces(tracer)
        drop_telemetry_events()
        patch(elevenlabs=True)
        run, cleanup = _tts() if self.mode == "tts" else _stt()
        try:
            yield run
        finally:
            cleanup()
            LLMObs.disable()
