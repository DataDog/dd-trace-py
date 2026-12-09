"""Manual benchmark for response observation, microphone traffic and playback cleanup.

Run with scripts/run-benchmarks --scenario openai_realtime_playback.
"""

import base64
from collections.abc import Callable
from collections.abc import Generator
import os
import time
from typing import Any

import bm


class _Span:
    def __init__(self) -> None:
        self.start_ns = time.time_ns()
        self.error = 0

    def finish(self, finish_time: float | None = None) -> None:
        pass


class _Integration:
    def trace(self, *args: Any, **kwargs: Any) -> _Span:
        return _Span()

    def _llmobs_set_tags_from_realtime_response(self, *args: Any, **kwargs: Any) -> None:
        pass

    def _llmobs_set_tags_from_realtime_workflow(self, *args: Any, **kwargs: Any) -> None:
        pass


class OpenAIRealtimePlayback(bm.Scenario):
    interrupted: bool
    cprofile_loops: int = 0

    def run(self) -> Generator[Callable[[int], None], None, None]:
        os.environ["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "false"
        os.environ["DD_REMOTE_CONFIGURATION_ENABLED"] = "false"
        os.environ["DD_TRACE_ENABLED"] = "false"
        from ddtrace.llmobs._integrations.openai_realtime import _RealtimeState

        integration = _Integration()
        audio = base64.b64encode(b"\x02\x00" * (24 * 19650)).decode()
        microphone = {"type": "input_audio_buffer.append", "audio": base64.b64encode(b"\x01\x00" * 240).decode()}
        output = {"type": "response.output_audio.delta", "response_id": "r", "item_id": "a", "delta": audio}
        cutoff = {"type": "conversation.item.truncate", "item_id": "a", "audio_end_ms": 7700}

        def observe(loops: int) -> None:
            for _ in range(loops):
                # Reset state for each synthetic conversation; neither version makes network calls.
                state = _RealtimeState(integration, model="benchmark")
                state._input_audio_mime = state._output_audio_mime = "audio/pcm"
                state.on_server_event({"type": "response.created", "response": {"id": "r"}})
                state.on_server_event(output)
                state.on_server_event({"type": "response.done", "response": {"id": "r", "status": "completed"}})
                for _ in range(100):
                    state.on_client_event(microphone)
                if self.interrupted:
                    state.on_client_event(cutoff)
                state.finish_session()

        yield observe
