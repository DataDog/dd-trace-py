"""Tests for OpenAI Realtime API LLMObs instrumentation.

The Realtime API is a bidirectional WebSocket event stream, so there are no VCR cassettes. Instead
we drive the `_RealtimeState` machine directly with scripted events (unit tests), and drive a real
patched `RealtimeConnection` backed by a fake websocket (integration test).
"""

import asyncio
import base64
from contextlib import nullcontext
from contextvars import copy_context
import gc
import inspect
import json
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from ddtrace.contrib.internal.openai import _realtime
from ddtrace.internal.threads import Thread
from ddtrace.internal.threads import original_Event
from ddtrace.llmobs._integrations import openai_realtime
from ddtrace.llmobs._integrations.openai_realtime import _RealtimeState
from ddtrace.llmobs._integrations.utils import g711_to_pcm16
from ddtrace.llmobs._integrations.utils import pcm16_to_wav


try:
    from openai.resources.realtime.realtime import AsyncRealtimeConnection
    from openai.resources.realtime.realtime import RealtimeConnection
except ImportError:
    try:
        from openai.resources.beta.realtime.realtime import AsyncRealtimeConnection
        from openai.resources.beta.realtime.realtime import RealtimeConnection
    except ImportError:
        AsyncRealtimeConnection = None
        RealtimeConnection = None


def _ns(**kwargs):
    return SimpleNamespace(**kwargs)


def _b64(raw):
    return base64.b64encode(raw).decode("utf-8")


def _wav_b64(raw, sample_rate=24000):
    """Expected base64 of raw PCM16 bytes wrapped in a WAV container."""
    return base64.b64encode(pcm16_to_wav(raw, sample_rate)).decode("utf-8")


class _FakeSpan:
    def __init__(self, resource):
        self.resource = resource
        self.error = 0
        self.finished = False

    def finish(self, finish_time=None):
        self.finished = True
        # Real ddtrace Span.finish takes an optional epoch-seconds end; the state machine back-dates
        # phase/turn spans. Record it (ns) when given so tests can assert durations/ordering.
        self.finish_ns = int(finish_time * 1e9) if finish_time is not None else None


class _RecordingIntegration:
    """Stand-in for OpenAIIntegration that records the realtime tagging calls."""

    def __init__(self):
        self.responses = []
        # Workflow spans (the turn root + user-speech/agent-speech windows) recorded by name.
        self.workflows = []

    def trace(self, operation_id, **kwargs):
        return _FakeSpan(operation_id)

    def _llmobs_set_tags_from_realtime_response(
        self,
        span,
        model_name,
        input_messages,
        output_messages,
        metadata,
        metrics,
        session_id=None,
        parent_span=None,
    ):
        self.responses.append(
            {
                "span": span,
                "model_name": model_name,
                "input_messages": input_messages,
                "output_messages": output_messages,
                "metadata": metadata,
                "metrics": metrics,
                "session_id": session_id,
                "parent_span": parent_span,
            }
        )

    def _llmobs_set_tags_from_realtime_workflow(
        self, span, name, session_id=None, parent_span=None, input_value=None, output_value=None, metadata=None
    ):
        self.workflows.append(
            {
                "span": span,
                "name": name,
                "session_id": session_id,
                "parent_span": parent_span,
                "input_value": input_value,
                "output_value": output_value,
                "metadata": metadata,
            }
        )


def _new_state(model=None):
    integration = _RecordingIntegration()
    state = _RealtimeState(integration, client=None, model=model)
    return integration, state


def _session_created(input_mime="audio/pcm", output_mime="audio/pcm", transcription=True):
    return _ns(
        type="session.created",
        session=_ns(
            model="gpt-realtime",
            instructions="be brief",
            output_modalities=["audio"],
            audio=_ns(
                input=_ns(
                    format=_ns(type=input_mime),
                    transcription=_ns(model="whisper-1") if transcription else None,
                ),
                output=_ns(format=_ns(type=output_mime), voice="alloy"),
            ),
        ),
    )


def _drive_turn(state, input_mime="audio/pcm", output_mime="audio/pcm"):
    """Complete the tiny synthetic playback used by extraction tests."""
    state.on_server_event(_session_created(input_mime, output_mime))
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_client_event({"type": "input_audio_buffer.commit"})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="item_1"))
    state.on_server_event(
        _ns(
            type="conversation.item.input_audio_transcription.completed",
            item_id="item_1",
            transcript="what time is it?",
        )
    )
    state.on_server_event(_ns(type="response.created", response=_ns(id="resp_1")))
    state.on_server_event(_ns(type="response.output_audio.delta", response_id="resp_1", delta=_b64(b"\x03\x04")))
    state.on_server_event(_ns(type="response.output_audio_transcript.delta", response_id="resp_1", delta="It's "))
    state.on_server_event(
        _ns(type="response.output_audio_transcript.done", response_id="resp_1", transcript="It's noon.")
    )
    state.on_server_event(
        _ns(
            type="response.done",
            response=_ns(
                id="resp_1",
                model="gpt-realtime-2025",
                status="completed",
                usage=_ns(input_tokens=10, output_tokens=20, total_tokens=30),
            ),
        )
    )
    state._flush_playing(force=True)


def test_realtime_state_pcm_turn_wraps_audio_as_wav():
    """A raw-PCM turn surfaces the transcript as content and the audio as a WAV-wrapped audio_part."""
    integration, state = _new_state()
    _drive_turn(state)

    assert len(integration.responses) == 1
    resp = integration.responses[0]
    assert resp["model_name"] == "gpt-realtime-2025"
    assert resp["input_messages"] == [
        {
            "role": "user",
            "content": "what time is it?",
            "audio_parts": [{"mime_type": "audio/wav", "content": _wav_b64(b"\x01\x02")}],
        }
    ]
    assert resp["output_messages"] == [
        {
            "role": "assistant",
            "content": "It's noon.",
            "audio_parts": [{"mime_type": "audio/wav", "content": _wav_b64(b"\x03\x04")}],
        }
    ]
    assert resp["metrics"] == {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30}
    # response span finished on response.done
    assert resp["span"].finished is True


def test_realtime_state_audio_turn_emits_phase_spans():
    """An audio turn emits the phase span tree - a workflow turn root with user-speech, llm, and
    agent-speech children - with the turn's timing carried on the span boundaries (start/finish).
    """
    integration, state = _new_state()
    _drive_turn(state)

    wf = {w["name"]: w for w in integration.workflows}
    assert {"realtime audio turn", "user speech", "agent speech"} <= set(wf)
    root, user, agent = wf["realtime audio turn"], wf["user speech"], wf["agent speech"]
    llm = integration.responses[0]

    # Nesting: the root is parentless; user-speech, llm, and agent-speech all hang off the root span.
    assert root["parent_span"] is None
    assert user["parent_span"] is root["span"]
    assert agent["parent_span"] is root["span"]
    assert llm["parent_span"] is root["span"]

    # Timing lives on the span boundaries now (no separate metadata): each span has start <= finish,
    # the user speaks before the agent, and generation (llm) starts no earlier than the user began.
    for span in (root["span"], user["span"], agent["span"], llm["span"]):
        assert span.start_ns is not None and span.finish_ns is not None
        assert span.start_ns <= span.finish_ns
    assert user["span"].start_ns <= agent["span"].start_ns
    assert llm["span"].start_ns >= user["span"].start_ns


def test_realtime_state_text_only_turn_emits_no_speech_spans():
    """A turn with no audio (text in, text out) emits the turn root and llm span but no user-speech
    or agent-speech workflow spans (nothing was spoken to bracket).
    """
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_client_event(
        {
            "type": "conversation.item.create",
            "item": _ns(type="message", role="user", content=[_ns(type="input_text", text="hi")]),
        }
    )
    state.on_server_event(_ns(type="response.created", response=_ns(id="r")))
    state.on_server_event(_ns(type="response.output_text.delta", response_id="r", delta="hello"))
    state.on_server_event(_ns(type="response.output_text.done", response_id="r", text="hello"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r", status="completed")))

    names = [w["name"] for w in integration.workflows]
    assert "realtime audio turn" in names
    assert "user speech" not in names
    assert "agent speech" not in names


def test_realtime_state_turn_carries_session_metadata_and_id():
    """Each turn span carries the session config as metadata and a stable session_id (no session span)."""
    integration, state = _new_state()
    _drive_turn(state)

    resp = integration.responses[0]
    assert resp["metadata"]["voice"] == "alloy"
    assert resp["metadata"]["input_audio_format"] == "audio/pcm"
    assert resp["metadata"]["output_audio_format"] == "audio/pcm"
    assert resp["metadata"]["instructions"] == "be brief"
    assert resp["metadata"]["output_modalities"] == ["audio"]
    # session_id groups turns into one conversation; it's stable for the connection.
    assert resp["session_id"] == state._session_id
    assert resp["session_id"]


def test_realtime_state_session_id_stable_across_turns():
    """All turns on one connection share the same session_id so the UI groups them."""
    integration, state = _new_state()
    _drive_turn(state)
    _drive_turn(state)
    assert len(integration.responses) == 2
    assert integration.responses[0]["session_id"] == integration.responses[1]["session_id"]


def test_realtime_state_renderable_audio_emits_audio_parts():
    """When the configured format is renderable (e.g. wav), audio_parts are emitted on both sides."""
    integration, state = _new_state()
    _drive_turn(state, input_mime="audio/wav", output_mime="audio/wav")

    resp = integration.responses[0]
    input_msg = resp["input_messages"][0]
    output_msg = resp["output_messages"][0]
    assert input_msg["audio_parts"] == [{"mime_type": "audio/wav", "content": _b64(b"\x01\x02")}]
    assert output_msg["audio_parts"] == [{"mime_type": "audio/wav", "content": _b64(b"\x03\x04")}]
    # transcripts are still surfaced as content alongside the audio
    assert input_msg["content"] == "what time is it?"
    assert output_msg["content"] == "It's noon."


def test_realtime_state_failed_response_marks_error():
    """A failed response status flags both the llm span and the turn root as errors.

    The root is the trace root, so flagging only the llm child surfaces a successful turn containing a
    failed generation, and error filters and error-rate metrics keyed on the root miss the failure.
    """
    integration, state = _new_state(model="gpt-realtime")
    state.on_server_event(_ns(type="response.created", response=_ns(id="resp_err")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="resp_err", status="failed")))

    assert integration.responses[0]["span"].error == 1
    root = {w["name"]: w for w in integration.workflows}["realtime audio turn"]
    assert root["span"].error == 1, "the turn root must report the failure too"


def test_realtime_state_close_is_idempotent():
    """Closing twice doesn't re-finalize turns or raise."""
    integration, state = _new_state()
    _drive_turn(state)  # one fully-finalized turn
    state.finish_session()
    state.finish_session()
    assert len(integration.responses) == 1


def test_realtime_state_pcm_audio_only_wraps_as_wav_without_transcript():
    """Raw PCM audio with no transcript is still captured as a WAV audio_part (no marker needed)."""
    integration, state = _new_state(model="gpt-realtime")
    state.on_server_event(_session_created())
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="response.created", response=_ns(id="r")))
    state.on_server_event(_ns(type="response.output_audio.delta", response_id="r", delta=_b64(b"\x03")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r", status="completed")))

    state.finish_session()
    resp = integration.responses[0]
    assert resp["input_messages"] == [
        {"role": "user", "content": "", "audio_parts": [{"mime_type": "audio/wav", "content": _wav_b64(b"\x01\x02")}]}
    ]
    assert resp["output_messages"] == [
        {"role": "assistant", "content": "", "audio_parts": [{"mime_type": "audio/wav", "content": _wav_b64(b"\x03")}]}
    ]


def test_realtime_state_g711_input_wrapped_as_wav():
    """G.711 telephony audio (audio/pcmu) is decoded to PCM16 and WAV-wrapped at 8kHz."""
    integration, state = _new_state()
    state.on_server_event(_session_created(input_mime="audio/pcmu", output_mime="audio/pcmu", transcription=False))
    raw = b"\xff\xff\x7f\x7f"
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(raw)})
    state.on_server_event(_ns(type="response.created", response=_ns(id="r")))
    state.on_server_event(_ns(type="response.output_audio_transcript.done", response_id="r", transcript="hello"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r", status="completed")))

    expected = base64.b64encode(pcm16_to_wav(g711_to_pcm16(raw, "ulaw"), 8000)).decode("utf-8")
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": expected}
    ]


def test_realtime_state_function_call_captured():
    """A function call (and the result the app feeds back) is captured as tool_calls/tool_results."""
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    # Turn 1: the model calls a function (no speech) -> response.done carries a function_call item.
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(
        _ns(
            type="response.done",
            response=_ns(
                id="r1",
                status="completed",
                output=[_ns(type="function_call", name="get_weather", arguments='{"city": "Paris"}', call_id="call_1")],
            ),
        )
    )
    out1 = integration.responses[0]["output_messages"]
    assert out1 == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"name": "get_weather", "arguments": {"city": "Paris"}, "tool_id": "call_1", "type": "function"}
            ],
        }
    ]

    # App returns the tool result, then the model speaks the answer.
    state.on_client_event(
        {
            "type": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": "call_1", "output": "sunny"},
        }
    )
    state.on_server_event(_ns(type="response.created", response=_ns(id="r2")))
    state.on_server_event(_ns(type="response.output_audio_transcript.done", response_id="r2", transcript="It's sunny."))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r2", status="completed")))
    resp2 = integration.responses[1]
    # The result is labeled with the originating call's function name (carried over by call_id), so
    # the UI shows "Tool result: get_weather" rather than "unknown".
    assert resp2["input_messages"] == [
        {
            "role": "user",
            "content": "",
            "tool_results": [
                {"tool_id": "call_1", "result": "sunny", "type": "function_call_output", "name": "get_weather"}
            ],
        }
    ]
    assert resp2["output_messages"] == [{"role": "assistant", "content": "It's sunny."}]


def test_realtime_state_mcp_call_captured():
    """An MCP call is captured as a tool_call plus its inline server-side result as a tool_result."""
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(
        _ns(
            type="response.done",
            response=_ns(
                id="r1",
                status="completed",
                output=[
                    _ns(
                        type="mcp_call",
                        id="mcp_1",
                        name="search",
                        arguments='{"q": "x"}',
                        output="result text",
                        error=None,
                    )
                ],
            ),
        )
    )
    out = integration.responses[0]["output_messages"][0]
    assert out["tool_calls"] == [{"name": "search", "arguments": {"q": "x"}, "tool_id": "mcp_1", "type": "mcp_call"}]
    assert out["tool_results"] == [
        {"name": "search", "result": "result text", "tool_id": "mcp_1", "type": "mcp_tool_result"}
    ]


def test_realtime_state_unwrappable_audio_fallback_marker():
    """Audio in a format we can't wrap (not PCM16/G.711) with no transcript surfaces an [audio] marker."""
    integration, state = _new_state(model="gpt-realtime")
    state.on_server_event(_session_created(input_mime="audio/basic", output_mime="audio/basic", transcription=False))
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="response.created", response=_ns(id="r")))
    state.on_server_event(_ns(type="response.output_audio.delta", response_id="r", delta=_b64(b"\x03")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r", status="completed")))

    resp = integration.responses[0]
    assert resp["input_messages"] == [{"role": "user", "content": "[audio]"}]
    assert resp["output_messages"] == [{"role": "assistant", "content": "[audio]"}]


def test_realtime_state_close_tags_in_flight_response():
    """Closing mid-turn (before response.done) tags and finishes the in-flight response span."""
    integration, state = _new_state(model="gpt-realtime")
    state.on_server_event(_session_created())
    state.on_server_event(
        _ns(
            type="conversation.item.input_audio_transcription.completed",
            item_id="item_1",
            transcript="partial question",
        )
    )
    # snapshot the pending input into the response turn, then stream a partial transcript
    state.on_server_event(_ns(type="response.created", response=_ns(id="resp_1")))
    state.on_server_event(_ns(type="response.output_audio_transcript.delta", response_id="resp_1", delta="partial "))
    # no response.done — connection closes mid-turn
    state.finish_session()

    assert len(integration.responses) == 1, "in-flight response span should still be tagged"
    resp = integration.responses[0]
    assert resp["output_messages"] == [{"role": "assistant", "content": "partial "}]
    assert resp["span"].finished is True


def test_realtime_state_defers_finalization_until_transcript():
    """If input transcription lands after response.done, the span is held then finalized with it."""
    integration, state = _new_state()
    state.on_server_event(_session_created())
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="item_1"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(_ns(type="response.output_audio_transcript.done", response_id="r1", transcript="noon"))
    state.on_server_event(
        _ns(
            type="response.done",
            response=_ns(id="r1", status="completed", usage=_ns(input_tokens=1, output_tokens=2, total_tokens=3)),
        )
    )
    # transcription hasn't arrived yet -> the turn is held, not finalized
    assert integration.responses == []

    # the late transcription arrives -> the held turn is finalized with it
    state.on_server_event(
        _ns(
            type="conversation.item.input_audio_transcription.completed",
            item_id="item_1",
            transcript="what time is it?",
        )
    )
    assert len(integration.responses) == 1
    resp = integration.responses[0]
    assert resp["input_messages"][0]["content"] == "what time is it?"
    assert resp["span"].finished is True


def test_realtime_state_awaiting_flushed_on_next_turn():
    """A turn still awaiting a transcription is flushed when the next turn starts (no hang)."""
    integration, state = _new_state()
    state.on_server_event(_session_created())
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="item_1"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r1", status="completed")))
    assert integration.responses == []  # held, awaiting transcription

    # next turn begins -> the prior turn is finalized (without a transcript; audio kept)
    state.on_server_event(_ns(type="response.created", response=_ns(id="r2")))
    assert len(integration.responses) == 1
    assert integration.responses[0]["input_messages"][0]["audio_parts"][0]["mime_type"] == "audio/wav"


def test_realtime_state_awaiting_flushed_on_close():
    """A turn awaiting a transcription is flushed on session close."""
    integration, state = _new_state()
    state.on_server_event(_session_created())
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="item_1"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r1", status="completed")))
    assert integration.responses == []

    state.finish_session()
    assert len(integration.responses) == 1


def test_realtime_state_input_buffer_clear_discards_audio():
    """An input_audio_buffer.clear drops buffered audio so it isn't attributed to the next turn."""
    integration, state = _new_state(model="gpt-realtime")
    state.on_server_event(_session_created())
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_client_event({"type": "input_audio_buffer.clear"})
    state.on_server_event(_ns(type="response.created", response=_ns(id="r")))
    state.on_server_event(_ns(type="response.output_audio_transcript.done", response_id="r", transcript="hi"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r", status="completed")))

    # no leftover input audio -> no input message (cleared) ; output transcript captured
    assert integration.responses[0]["input_messages"] == []
    assert integration.responses[0]["output_messages"] == [{"role": "assistant", "content": "hi"}]


def test_realtime_state_absorb_input_item_skips_non_user_role():
    """conversation.item.create for a non-user item is not captured as user input."""
    integration, state = _new_state(model="gpt-realtime")
    state.on_server_event(_session_created())
    state.on_client_event(
        {"type": "conversation.item.create", "item": {"role": "assistant", "content": [{"type": "text", "text": "x"}]}}
    )
    state.on_client_event(
        {
            "type": "conversation.item.create",
            "item": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        }
    )
    state.on_server_event(_ns(type="response.created", response=_ns(id="r")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r", status="completed")))

    assert integration.responses[0]["input_messages"] == [{"role": "user", "content": "hello"}]


def test_realtime_state_no_defer_when_transcription_disabled():
    """With input transcription off, a turn finalizes at response.done (not held for a transcript)."""
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="item_1"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(_ns(type="response.output_audio_transcript.done", response_id="r1", transcript="hi"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r1", status="completed")))

    # Finalized immediately — not parked in _awaiting waiting for a transcript that never comes.
    assert len(integration.responses) == 1
    assert state._awaiting == []


def test_realtime_state_transcription_failed_finalizes_awaiting():
    """A transcription.failed event finalizes the turn waiting on that item (no indefinite hang)."""
    integration, state = _new_state()
    state.on_server_event(_session_created())  # transcription enabled
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x02")})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="item_1"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r1", status="completed")))
    assert integration.responses == []  # awaiting the transcript

    state.on_server_event(_ns(type="conversation.item.input_audio_transcription.failed", item_id="item_1"))
    assert len(integration.responses) == 1
    assert state._awaiting == []


def test_realtime_state_input_transcripts_no_leak():
    """The input-transcript cache doesn't accumulate across normal turns."""
    integration, state = _new_state()
    _drive_turn(state)
    _drive_turn(state)
    assert len(integration.responses) == 2
    assert state._input_transcripts == {}


def test_realtime_state_usage_total_tokens_fallback():
    """When usage omits total_tokens, it's derived from input + output."""
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(
        _ns(
            type="response.done",
            response=_ns(id="r1", status="completed", usage=_ns(input_tokens=4, output_tokens=6, total_tokens=None)),
        )
    )
    assert integration.responses[0]["metrics"] == {"input_tokens": 4, "output_tokens": 6, "total_tokens": 10}


@pytest.mark.parametrize("value", [0, 2, None, -1, True, False, 1.5, "2"])
def test_realtime_usage_named_counts(value):
    details = {
        "input_token_details": {
            "text_tokens": value,
            "image_tokens": value,
            "cached_tokens_details": {"text_tokens": value, "image_tokens": value},
        },
        "output_token_details": {"text_tokens": value},
    }
    expected = {"input_tokens": 4, "output_tokens": 6, "total_tokens": 10}
    if type(value) is int and value >= 0:
        expected.update(
            {
                key: value
                for key in (
                    "input_text_tokens",
                    "input_image_tokens",
                    "output_text_tokens",
                    "cache_text_read_tokens",
                    "cache_image_read_tokens",
                )
            }
        )
    assert openai_realtime._usage_metrics({"input_tokens": 4, "output_tokens": 6, **details}) == expected


@pytest.mark.parametrize(
    "details, expected",
    [
        ({}, {}),
        ({"input_token_details": None, "output_token_details": None}, {}),
        (
            {"input_token_details": {"audio_tokens": 4, "cached_tokens": 3}},
            {"input_audio_tokens": 4, "cache_read_input_tokens": 3},
        ),
        (
            {
                "input_token_details": {
                    "audio_tokens": 0,
                    "cached_tokens": 0,
                    "cached_tokens_details": {"audio_tokens": 0},
                },
                "output_token_details": {"audio_tokens": 0},
            },
            {
                "input_audio_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_audio_read_tokens": 0,
                "output_audio_tokens": 0,
            },
        ),
        (
            {
                "input_token_details": {
                    "audio_tokens": -1,
                    "cached_tokens": True,
                    "cached_tokens_details": {"audio_tokens": "3"},
                },
                "output_token_details": {"audio_tokens": 1.5},
            },
            {},
        ),
    ],
)
def test_realtime_usage_preserves_missing_and_zero_audio_counts(details, expected):
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(
        _ns(
            type="response.done",
            response=_ns(id="r1", status="completed", usage={"input_tokens": 4, "output_tokens": 6, **details}),
        )
    )
    assert integration.responses[0]["metrics"] == {
        "input_tokens": 4,
        "output_tokens": 6,
        "total_tokens": 10,
        **expected,
    }


# ---- speech-window timing (server VAD, continuously streaming client) ----

# One mic block: 10 ms of PCM16 mono @ 24 kHz (48 bytes/ms).
_BLOCK_MS = 10
_BLOCK_BYTES = 480


class _Clock:
    """Fake `time.time_ns` that only moves when the test says so, so wall-clock assertions on the
    span boundaries are exact.
    """

    def __init__(self, now=1_700_000_000_000_000_000):
        self.now = now

    def __call__(self):
        return self.now

    def advance_ms(self, ms):
        self.now += int(ms * 1_000_000)


class _Mic:
    """A client that streams the microphone continuously, the way a server-VAD app does: audio is
    appended in real time whether or not anyone is speaking, so the input buffer is open from the
    moment the previous turn was committed.
    """

    def __init__(self, state, clock):
        self.state = state
        self.clock = clock
        self.blocks = []  # every raw block appended this session, in order
        self.buffer_ms = 0  # offset on the session's input-audio-buffer timeline
        self.onset_index = 0  # index into `blocks` of the first block after the last speech onset

    def stream(self, ms):
        """Append `ms` of mic audio, advancing the clock in lockstep (real-time streaming)."""
        for _ in range(ms // _BLOCK_MS):
            block = bytes([len(self.blocks) % 256, 0]) * (_BLOCK_BYTES // 2)
            self.blocks.append(block)
            self.state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(block)})
            self.buffer_ms += _BLOCK_MS
            self.clock.advance_ms(_BLOCK_MS)

    def speech_started(self):
        """VAD detects speech starting at the current buffer head (everything streamed so far was
        pre-speech listening).
        """
        self.onset_index = len(self.blocks)
        self.state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=self.buffer_ms))

    def speech_blocks(self):
        """The blocks appended since the last onset - what should survive the pre-speech trim."""
        return b"".join(self.blocks[self.onset_index :])


def _agent_pcm(ms):
    """`ms` of agent audio as PCM16 mono @ 24 kHz (48 bytes per ms)."""
    return b"\x02\x00" * (24 * ms)


def _truncate(state, response_id, audio_end_ms):
    """The client reporting how far the listener actually got into that response's audio before
    cutting it off - what a barge-in-capable client sends when the user interrupts.
    """
    state.on_client_event(
        {
            "type": "conversation.item.truncate",
            "item_id": "audio_" + response_id,
            "content_index": 0,
            "audio_end_ms": audio_end_ms,
        }
    )


def _respond(state, mic, response_id, agent_audio_ms, playback_ms=None, transcript="ok"):
    """Commit the pending input and drive a full response: 100 ms of model latency, then the agent's
    audio streamed down fast and played out over `agent_audio_ms`. The mic keeps streaming
    throughout, as it would for a continuous client. `playback_ms` cuts the wall clock short of the
    full playback (an interruption).
    """
    item_id = "item_" + response_id
    state.on_server_event(_ns(type="input_audio_buffer.speech_stopped", audio_end_ms=mic.buffer_ms))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id=item_id))
    state.on_server_event(
        _ns(type="conversation.item.input_audio_transcription.completed", item_id=item_id, transcript="question")
    )
    state.on_server_event(_ns(type="response.created", response=_ns(id=response_id)))
    mic.stream(100)  # model latency; the buffer has reopened, so this audio is the next turn's
    # The model streams the whole clip down faster than it plays - one delta here.
    state.on_server_event(
        _ns(
            type="response.output_audio.delta",
            response_id=response_id,
            item_id="audio_" + response_id,
            delta=_b64(_agent_pcm(agent_audio_ms)),
        )
    )
    state.on_server_event(
        _ns(type="response.output_audio_transcript.done", response_id=response_id, transcript=transcript)
    )
    state.on_server_event(_ns(type="response.done", response=_ns(id=response_id, status="completed")))
    mic.stream(agent_audio_ms if playback_ms is None else playback_ms)  # the agent's audio plays out
    state.on_server_event(_ns(type="rate_limits.updated", rate_limits=[]))  # observation at the final playback boundary


def _windows(integration):
    """The (start, end) wall-clock window of every workflow span emitted, by name, in order."""
    return [(w["name"], w["span"].start_ns, w["span"].finish_ns) for w in integration.workflows]


def _assert_ns(actual, expected, tolerance_ns=1_000):
    """Compare two ns timestamps loosely.

    Span starts are set as integer ns, but ends go through `Span.finish(finish_time=<epoch
    seconds>)` - and a float64 can only resolve ~256 ns at unix-epoch magnitudes. That rounding is
    immaterial next to audio timings measured in milliseconds, so don't assert on it.
    """
    assert abs(actual - expected) <= tolerance_ns, f"{actual} != {expected} (within {tolerance_ns} ns)"


def test_realtime_state_user_speech_anchored_on_vad_onset(monkeypatch):
    """The user-speech window starts at the VAD speech onset, not at the first buffered chunk.

    A continuously-streaming client opens the buffer the instant the previous turn was committed, so
    anchoring on the first append would report the whole listening window as speech. The pre-speech
    lead-in is trimmed off the captured audio too, so the clip covers the window the span reports.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    listening_start = clock.now
    mic.stream(200)  # mic open, nobody speaking
    onset = clock.now - _BLOCK_MS * 1_000_000  # onset offset points at the last block we appended
    mic.speech_started()
    mic.stream(300)  # the user speaks
    speech_end = clock.now
    spoken = mic.speech_blocks()
    _respond(state, mic, "r1", agent_audio_ms=500)

    user = {w["name"]: w for w in integration.workflows}["user speech"]
    assert user["span"].start_ns == onset, "user speech must start at the VAD onset"
    assert user["span"].start_ns > listening_start, "not at the first append (the listening window)"
    _assert_ns(user["span"].finish_ns, speech_end)  # the commit
    # Only the audio from the onset on is kept, so the clip matches the reported window.
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(spoken)}
    ]


def test_realtime_state_consecutive_turns_do_not_overlap(monkeypatch):
    """Two sequential spoken turns (no barge-in) produce non-overlapping windows on one timeline.

    Regression test: the user-speech window used to open at the previous turn's commit, so turn N+1's
    user speech spanned the whole of turn N's agent response.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    mic.stream(200)
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r1", agent_audio_ms=500)
    mic.stream(200)  # a beat after the agent finishes, then the user speaks again
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r2", agent_audio_ms=400)

    windows = _windows(integration)
    assert [name for name, _, _ in windows] == [
        "realtime audio turn",
        "user speech",
        "agent speech",
        "realtime audio turn",
        "user speech",
        "agent speech",
    ]
    speech = sorted([w for w in windows if w[0] != "realtime audio turn"], key=lambda w: w[1])
    assert [name for name, _, _ in speech] == ["user speech", "agent speech", "user speech", "agent speech"]
    for (_, _, prev_end), (name, start, _) in zip(speech, speech[1:]):
        assert start >= prev_end, f"{name} starts before the previous window ended"
    # The turn roots (whole perceived turns) don't overlap either.
    turns = [w for w in windows if w[0] == "realtime audio turn"]
    assert turns[1][1] >= turns[0][2]


def test_realtime_state_barge_in_windows_still_overlap(monkeypatch):
    """When the user genuinely talks over the agent, the windows overlap - the fix reflects real
    speech timing rather than forcing turns apart.

    This is a client that never truncates: it plays out every byte it received, so the listener did
    hear the agent over their own speech and the reported overlap is the true one.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    mic.stream(200)
    mic.speech_started()
    mic.stream(300)
    # The user cuts in 300 ms into the agent's 500 ms answer.
    _respond(state, mic, "r1", agent_audio_ms=500, playback_ms=300)
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r2", agent_audio_ms=400)

    windows = _windows(integration)
    agent1 = [w for w in windows if w[0] == "agent speech"][0]
    user2 = [w for w in windows if w[0] == "user speech"][1]
    assert user2[1] < agent1[2], "a barge-in must still show the user speaking over the agent"


def test_realtime_state_segment_keeps_the_format_its_audio_arrived_under(monkeypatch):
    """A turn's audio is timed with the format it arrived under, not one the session switched to later.

    `session.update` can change the audio format mid-connection, while a turn is finalized later -
    held for a transcript, or for playback. Reading the session's current format at that point would
    retime bytes that arrived under the old one: the PCM16 here read at G.711's byte rate would
    overstate the agent-speech window six-fold.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    mic.stream(200)
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r1", agent_audio_ms=500, playback_ms=0)
    assert len(state._playing) == 1, "the turn is held while its audio plays out"

    # The session switches its output to G.711: 8 kHz at 1 byte per sample, a sixth of the byte rate
    # of the PCM16 this turn's audio actually arrived as.
    state.on_server_event(
        _ns(type="session.updated", session=_ns(audio=_ns(output=_ns(format=_ns(type="audio/pcmu")))))
    )
    assert state._output_audio_mime == "audio/pcmu", "expected the session format to have changed"
    state.finish_session()

    agent = [w for w in _windows(integration) if w[0] == "agent speech"][0]
    _assert_ns(agent[2] - agent[1], 500 * 1_000_000)
    # The stored audio is still WAV-wrapped as PCM16 rather than decoded as G.711.
    assert integration.responses[0]["output_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(500))}
    ]


@pytest.mark.parametrize("generated_ms,played_ms,generation_ms", [(19650, 7700, 3500), (23400, 12000, 4000)])
def test_realtime_first_interruption_after_generation_caps_stored_audio_and_phase(
    monkeypatch, generated_ms, played_ms, generation_ms
):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="first_input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="first")))
    state.on_server_event(
        _ns(
            type="response.output_audio.delta",
            response_id="first",
            item_id="audio_first",
            delta=_b64(_agent_pcm(generated_ms)),
        )
    )
    started_ns = clock.now
    clock.advance_ms(generation_ms)
    state.on_server_event(_ns(type="response.done", response=_ns(id="first", status="completed")))
    assert not integration.responses, "the first response must remain amendable during playback"
    mic = _Mic(state, clock)
    mic.stream(played_ms - generation_ms)
    _truncate(state, "first", played_ms)
    assert len(integration.responses) == 1
    assert integration.responses[0]["output_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(played_ms))}
    ]
    agent = next(w["span"] for w in integration.workflows if w["name"] == "agent speech")
    assert agent.start_ns == started_ns
    _assert_ns(agent.finish_ns, started_ns + played_ms * 1_000_000)
    assert integration.responses[0]["span"].finish_ns == started_ns + generation_ms * 1_000_000


@pytest.mark.parametrize("cut_ms", [0, 137])
def test_realtime_first_truncation_rejects_late_generated_audio(monkeypatch, cut_ms):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="early")))
    delta = _ns(
        type="response.output_audio.delta", response_id="early", item_id="audio_early", delta=_b64(_agent_pcm(500))
    )
    state.on_server_event(delta)
    _truncate(state, "early", cut_ms)
    state.on_server_event(delta)  # already queued when the listener stopped playback
    state.on_server_event(
        _ns(type="response.output_audio_transcript.done", response_id="early", transcript="generated text")
    )
    clock.advance_ms(200)
    state.on_server_event(_ns(type="response.done", response=_ns(id="early", status="completed")))
    state.on_server_event(_ns(type="conversation.item.truncated", item_id="audio_early", audio_end_ms=cut_ms))
    state.finish_session()
    assert len(integration.responses) == 1
    message = integration.responses[0]["output_messages"][0]
    assert message["content"] == "generated text"
    phases = [w["span"] for w in integration.workflows if w["name"] == "agent speech"]
    if cut_ms:
        assert message["audio_parts"] == [{"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(cut_ms))}]
        _assert_ns(phases[0].finish_ns - phases[0].start_ns, cut_ms * 1_000_000)
    else:
        assert "audio_parts" not in message
        assert not phases


def test_realtime_playback_finalization_is_claimed_once_outside_lock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(100)
    mic.speech_started()
    _respond(state, mic, "held", agent_audio_ms=1000, playback_ms=0)
    held = state._playing[0]
    entered, release, second_done = (original_Event() for _ in range(3))
    original = integration._llmobs_set_tags_from_realtime_response
    timed_out = []

    def tag(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            timed_out.append(True)
        return original(*args, **kwargs)

    def finalize_again():
        state._finalize_turn(held, force=True)
        second_done.set()

    monkeypatch.setattr(integration, "_llmobs_set_tags_from_realtime_response", tag)
    first = Thread(target=lambda: state._flush_playing(force=True))
    second = Thread(target=finalize_again)
    first.start()
    try:
        assert entered.wait(5)
        second.start()
        assert second_done.wait(2), "export callbacks must not hold the state lock"
    finally:
        release.set()
        first.join(5)
        if entered.is_set():
            second.join(5)
    assert not timed_out
    state.finish_session()
    assert len(integration.responses) == 1


def test_realtime_state_truncation_caps_agent_speech_to_what_was_heard(monkeypatch):
    """The first and later interruptions cap both stored audio and the speech window."""
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    # The first observed interruption is just as authoritative as later ones.
    mic.stream(200)
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r1", agent_audio_ms=500, playback_ms=200)
    assert not integration.responses, "first-turn audio stays amendable through playback"
    mic.speech_started()
    _truncate(state, "r1", audio_end_ms=200)
    agent1 = [w for w in _windows(integration) if w[0] == "agent speech"][0]
    _assert_ns(agent1[2] - agent1[1], 200 * 1_000_000)
    assert integration.responses[0]["output_messages"][0]["audio_parts"][0]["content"] == _wav_b64(_agent_pcm(200))

    # Later responses preserve the same behavior.
    mic.stream(300)
    _respond(state, mic, "r2", agent_audio_ms=400, playback_ms=150)
    assert len(integration.responses) == 1, "turn 2 is held while its audio is still playing"
    agent_start = clock.now - 150 * 1_000_000
    mic.speech_started()
    _truncate(state, "r2", audio_end_ms=150)

    assert len(integration.responses) == 2, "the truncation ends the wait and submits the turn"
    agent2 = [w for w in _windows(integration) if w[0] == "agent speech"][1]
    assert agent2[1] == agent_start, "the window still starts at the first audio (TTFA is unchanged)"
    _assert_ns(agent2[2], agent_start + 150 * 1_000_000)  # ...and now ends where playback stopped
    # The stored audio stops where playback did, so the clip is what the listener heard.
    assert integration.responses[1]["output_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(150))}
    ]


def test_realtime_state_held_turn_submitted_when_playback_ends(monkeypatch):
    """A held turn that is never interrupted is still submitted once its audio finishes playing,
    without waiting for the next turn or for close - and with its audio intact.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    mic.stream(200)
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r1", agent_audio_ms=500, playback_ms=0)
    assert integration.responses == [], "held until the agent's audio has played out"
    assert len(state._playing) == 1

    mic.stream(600)  # the audio plays out; the mic keeps streaming, and one of those events flushes
    assert len(integration.responses) == 1
    assert state._playing == []
    agent = [w for w in _windows(integration) if w[0] == "agent speech"][0]
    _assert_ns(agent[2] - agent[1], 500 * 1_000_000)
    assert integration.responses[0]["output_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(500))}
    ]


def test_realtime_state_first_response_held_until_playback_ends(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(200)
    mic.speech_started()
    mic.stream(300)
    _respond(state, mic, "r1", agent_audio_ms=500, playback_ms=0)
    assert not integration.responses
    assert len(state._playing) == 1
    mic.stream(600)
    assert len(integration.responses) == 1
    assert not state._playing


def test_realtime_state_long_response_outlives_the_old_short_deadline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(100)
    mic.speech_started()
    mic.stream(200)
    _respond(state, mic, "r1", agent_audio_ms=30000, playback_ms=100)
    held = state._playing[0]
    assert held.playback_end_ns == held.audio.start_ns + 30000 * 1_000_000
    mic.stream(6000)
    assert not integration.responses
    _truncate(state, "r1", 6100)
    assert len(integration.responses) == 1
    assert integration.responses[0]["output_messages"][0]["audio_parts"][0]["content"] == _wav_b64(_agent_pcm(6100))


def test_realtime_state_user_speech_falls_back_to_first_append_without_vad(monkeypatch):
    """With client-side turn detection there are no VAD events and the client only appends while the
    user talks, so the first buffered chunk is the onset and nothing is trimmed.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    speech_start = clock.now
    mic.stream(300)
    spoken = b"".join(mic.blocks)
    _respond(state, mic, "r1", agent_audio_ms=200)

    user = {w["name"]: w for w in integration.workflows}["user speech"]
    assert user["span"].start_ns == speech_start
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(spoken)}
    ]


def _vad_onset(state, mic, prefix_padding_ms):
    """Fire the VAD onset with the offset pointing `prefix_padding_ms` *behind* the buffer head.

    Real server VAD reports `audio_start_ms` including the session's `prefix_padding_ms`, so some
    speech is already buffered when the event lands. `_Mic.speech_started` instead points at the
    head exactly, which makes the pre-onset run cover everything buffered and sends `trim_leading`
    down its reset-outright branch - so it cannot exercise the partial trim that the padding causes in
    practice.
    """
    mic.onset_index = len(mic.blocks) - prefix_padding_ms // _BLOCK_MS
    state.on_server_event(
        _ns(type="input_audio_buffer.speech_started", audio_start_ms=mic.buffer_ms - prefix_padding_ms)
    )


def test_realtime_state_long_lead_in_does_not_discard_the_users_speech(monkeypatch):
    """A pre-speech lead-in that spends the byte cap must not cost the turn its actual speech.

    A continuously-streaming client holds the buffer open across the whole previous agent response, so
    on a long one the lead-in alone can exceed the accumulation cap - and `append` frees the buffered
    chunks when it trips. Trimming that lead-in at the onset has to reopen the accumulator, or every
    chunk of the speech that follows is rejected by a cap the discarded audio filled and the turn
    surfaces nothing but an `[audio]` marker.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    # 300 ms of lead-in is 14400 bytes at 48 B/ms, so a 12000-byte cap trips before the onset while
    # still leaving room for the 200 ms of speech (9600 bytes) that follows.
    monkeypatch.setattr(openai_realtime, "_AUDIO_ACCUM_MAX_BYTES", 12_000)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)

    mic.stream(300)  # mic open through the previous agent response; nobody speaking
    assert state._pending_input.audio.oversize, "test needs the cap to trip during the lead-in"
    _vad_onset(state, mic, prefix_padding_ms=50)
    assert not state._pending_input.audio.oversize, "the trim must reopen the accumulator"
    speech_index = len(mic.blocks)
    mic.stream(200)  # the user speaks
    # The cap discarded the prefix padding. Preserve newly captured speech internally, but
    # do not place this suffix at an onset that precedes its first retained sample.
    spoken = b"".join(mic.blocks[speech_index:])
    assert b"".join(base64.b64decode(c) for c in state._pending_input.audio.chunks) == spoken
    _respond(state, mic, "r1", agent_audio_ms=100)
    assert "audio_parts" not in integration.responses[0]["input_messages"][0]
    assert integration.responses[0]["metadata"]["input_audio_alignment"] == "unavailable"


@pytest.mark.parametrize("raw_len", [0, 1, 2, 3, 4, 159, 160, 161, 1920, 3199])
def test_realtime_decoded_b64_len_is_exact(raw_len):
    """The decoded-length estimate has to be exact, padding included.

    It sizes the speech windows, the per-item audio offsets and the barge-in cut point. PCM16 chunks
    are even-length, so most of them encode with padding; counting that padding as data drifts the
    timeline and lands the cut on an odd byte, splitting a sample.
    """
    raw = b"\x01\x02" * (raw_len // 2) + b"\x03" * (raw_len % 2)
    assert openai_realtime._decoded_b64_len(_b64(raw)) == raw_len


def test_realtime_state_trim_leading_keeps_the_byte_cap_consistent():
    """After a partial trim the running cap must equal what is still buffered.

    The trim drops whole chunks, so a cap tracked by subtraction drifts from the surviving chunks
    whenever `append` has already freed them.
    """
    accumulator = openai_realtime._AudioAccumulator()
    for _ in range(10):
        accumulator.append(_b64(b"\x01\x02" * 240))  # 480 bytes each
    accumulator.trim_leading(480 * 3)

    assert len(accumulator.chunks) == 7
    assert accumulator._bytes == sum(openai_realtime._decoded_b64_len(c) for c in accumulator.chunks)
    assert not accumulator.oversize


@pytest.mark.parametrize("delayed_format", [0, 100, 200])
@pytest.mark.parametrize("onset_ms", [100, 137])
@pytest.mark.parametrize("clear_buffer", [False, True])
def test_realtime_first_input_alignment(monkeypatch, delayed_format, onset_ms, clear_buffer):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    mic = _Mic(state, clock)
    if not delayed_format:
        state.on_server_event(_session_created())
    if clear_buffer:
        mic.stream(100)
        state.on_client_event({"type": "input_audio_buffer.clear"})
    start_ms = mic.buffer_ms
    if delayed_format:
        mic.stream(delayed_format)
        state.on_server_event(_session_created())
        mic.stream(200 - delayed_format)
    else:
        mic.stream(200)
    # Confirmation at 200 ms has no subsequent append: onset must recover the clock too.
    onset = start_ms + onset_ms
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=onset))
    expected = b"".join(mic.blocks)[int(onset * 48) :]
    assert state._pending_input.audio.total_decoded_bytes == len(expected)
    assert b"".join(base64.b64decode(c) for c in state._pending_input.audio.chunks) == expected
    expected_start = state._input_buffer_ms_at_ns - (200 - onset_ms) * 1_000_000
    expected_end = clock.now
    _respond(state, mic, "aligned", agent_audio_ms=100)
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(expected)}
    ]
    user = next(w["span"] for w in integration.workflows if w["name"] == "user speech")
    _assert_ns(user.start_ns, expected_start)
    _assert_ns(user.finish_ns, expected_end)


@pytest.mark.parametrize("mime", ["", "audio/unsupported"])
def test_realtime_unknown_input_alignment_omits_recording(monkeypatch, mime):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(input_mime=mime))
    mic = _Mic(state, clock)
    mic.stream(200)
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=100))
    _respond(state, mic, "unknown", agent_audio_ms=100)
    response = integration.responses[0]
    assert response["metadata"]["input_audio_alignment"] == "unavailable"
    assert "audio_parts" not in response["input_messages"][0]
    assert response["input_messages"][0]["content"]


@pytest.mark.parametrize("offset", [None, float("nan"), float("inf"), -1])
def test_realtime_invalid_onset_omits_recording(monkeypatch, offset):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(200)
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=offset))
    _respond(state, mic, "invalid", agent_audio_ms=100)
    assert integration.responses[0]["metadata"]["input_audio_alignment"] == "unavailable"
    assert "audio_parts" not in integration.responses[0]["input_messages"][0]


@pytest.mark.parametrize("initial_ms,onset", [(0, None), (0, 0), (100, 200), (100, 400)])
def test_realtime_deferred_onset_resolves_only_when_audio_catches_up(monkeypatch, initial_ms, onset):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(initial_ms)
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=onset))
    mic.stream(200)
    input_end_ms = mic.buffer_ms
    recorded = b"".join(mic.blocks)
    _respond(state, mic, "unmappable", agent_audio_ms=100)
    response = integration.responses[0]
    if onset is None or onset > input_end_ms:
        assert response["metadata"]["input_audio_alignment"] == "unavailable"
        assert "audio_parts" not in response["input_messages"][0]
    else:
        assert "input_audio_alignment" not in response["metadata"]
        expected = recorded[onset * 48 :]
        assert response["input_messages"][0]["audio_parts"] == [
            {"mime_type": "audio/wav", "content": _wav_b64(expected)}
        ]


def test_realtime_capped_input_cannot_export_a_misaligned_suffix(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    monkeypatch.setattr(openai_realtime, "_AUDIO_ACCUM_MAX_BYTES", _BLOCK_BYTES * 2)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(200)
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=100))
    mic.stream(50)
    _respond(state, mic, "capped", agent_audio_ms=100)
    assert integration.responses[0]["metadata"]["input_audio_alignment"] == "unavailable"
    assert "audio_parts" not in integration.responses[0]["input_messages"][0]


def test_realtime_replacement_state_recovers_its_own_input_origin(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    _, previous = _new_state()
    previous.on_server_event(_session_created())
    _Mic(previous, clock).stream(500)
    integration, state = _new_state()
    mic = _Mic(state, clock)
    mic.stream(200)
    state.on_server_event(_session_created())
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=100))
    expected = b"".join(mic.blocks)[4800:]
    _respond(state, mic, "replacement", agent_audio_ms=100)
    assert integration.responses[0]["input_messages"][0]["audio_parts"][0]["content"] == _wav_b64(expected)


def test_realtime_onset_before_retained_buffer_preserves_aligned_audio(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(100)
    mic.speech_started()
    mic.stream(200)
    _respond(state, mic, "first", agent_audio_ms=100)
    pending = state._pending_input
    retained = b"".join(base64.b64decode(c) for c in pending.audio.chunks)
    first_sample_ns = pending.audio.start_ns
    state._on_speech_started(pending.audio_base_ms - 50)
    assert pending.speech_start_ns == first_sample_ns
    _respond(state, mic, "second", agent_audio_ms=100)
    assert integration.responses[1]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(retained)}
    ]


def test_realtime_clock_recovery_is_atomic_with_microphone_append(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    first = b"\x01\x00" * 2400
    second = b"\x02\x00" * 2400
    state._append_input_audio(_b64(first))
    state.on_server_event(_session_created())
    clock.advance_ms(100)
    source, start = inspect.getsourcelines(_RealtimeState._advance_input_buffer_clock)
    reset_line = start + next(i for i, line in enumerate(source) if line.strip() == "self._pending_input_bytes = 0")
    paused, release, entered, received, sent = (original_Event() for _ in range(5))
    errors = []

    def preempt(frame, event, arg):
        if (
            frame.f_code is _RealtimeState._advance_input_buffer_clock.__code__
            and event == "line"
            and frame.f_lineno == reset_line
            and not paused.is_set()
        ):
            paused.set()
            if not release.wait(5):
                raise RuntimeError("sender gate timed out")
        return preempt

    def send():
        try:
            sys.settrace(preempt)
            state._append_input_audio(_b64(second))
        except BaseException as error:
            errors.append(error)
        finally:
            sys.settrace(None)
            sent.set()

    def receive():
        entered.set()
        try:
            state._on_speech_started(100)
        except BaseException as error:
            errors.append(error)
        finally:
            received.set()

    sender, receiver = Thread(target=send), Thread(target=receive)
    sender.start()
    try:
        assert paused.wait(5)
        receiver.start()
        assert entered.wait(5)
        assert not received.wait(0.05), "onset must wait for the complete input append transaction"
    finally:
        release.set()
        sender.join(5)
        if entered.is_set():
            receiver.join(5)
    assert sent.is_set() and received.is_set()
    assert not errors
    assert state._input_buffer_ms == 200
    assert state._pending_input.audio_base_ms == 0
    assert b"".join(base64.b64decode(c) for c in state._pending_input.audio.chunks) == second
    assert state._pending_input.audio._bytes == len(second)


def test_realtime_detaches_input_before_span_callbacks(monkeypatch):
    integration, state = _new_state()
    state.on_server_event(_session_created())
    chunk = _b64(_agent_pcm(100))
    state._append_input_audio(chunk)
    captured = state._pending_input
    trace = integration.trace
    completed = []

    def capture_during_trace(*args, **kwargs):
        done = original_Event()

        def append():
            state._append_input_audio(chunk)
            done.set()

        sender = Thread(target=append)
        sender.start()
        sender.join(2)
        completed.append(done.is_set())
        return trace(*args, **kwargs)

    monkeypatch.setattr(integration, "trace", capture_during_trace)
    state._start_response("detached")
    assert completed == [True, True]
    assert state._responses["detached"].input is captured
    assert captured.audio.total_decoded_bytes == 4800
    assert state._pending_input.audio.total_decoded_bytes == 9600


def test_realtime_state_input_buffer_clock_survives_a_late_session_format(monkeypatch):
    """Audio appended before the session's audio format is known must not cost the whole session.

    Client sends are observed as they happen, but `session.created` is only seen when the app parses
    it - a client streaming from its own thread routinely wins that race. Writing the buffer origin off
    at that point disabled the VAD-offset projection, and with it the lead-in trimming, for every turn
    that followed rather than just the first.
    """
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    mic = _Mic(state, clock)

    mic.stream(100)  # streaming before session.created: the format, and so the byte rate, is unknown
    assert state._input_buffer_ms_at_ns is None, "the clock cannot be live yet"
    state.on_server_event(_session_created())
    mic.stream(100)  # a rate is known now, so the backlog converts and the clock goes live
    assert state._input_buffer_ms_at_ns is not None, "the origin must survive the race"
    _assert_ns(state._input_buffer_ms, 200, tolerance_ns=1)  # ms: both streams are on the timeline

    # First turn: consume the pre-format audio so the next turn starts with a live clock throughout.
    _respond(state, mic, "r1", agent_audio_ms=100)

    # Second turn: the lead-in is trimmed, which the lost origin used to prevent for the whole session.
    mic.stream(300)  # mic open through r1's response; nobody speaking
    _vad_onset(state, mic, prefix_padding_ms=50)
    mic.stream(200)  # the user speaks
    # The onset offset lands on a chunk boundary here, so the 50 ms of padding survives the
    # whole-chunk trim alongside the speech. Snapshot before `_respond` streams into the next turn.
    kept = mic.speech_blocks()
    _respond(state, mic, "r2", agent_audio_ms=100)

    assert integration.responses[1]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(kept)}
    ], "the pre-speech lead-in must still be trimmed after a late session format"


# ---- integration test: real patched RealtimeConnection over a fake websocket ----


class _FakeWebSocket:
    """Minimal sync websocket double: yields scripted server messages, records sends."""

    def __init__(self, server_messages):
        self._messages = list(server_messages)
        self.sent = []

    def recv(self, decode=False):
        # The real SDK calls recv(decode=False) and (in openai>=1.66) asserts it returns bytes.
        msg = self._messages.pop(0)
        if isinstance(msg, BaseException):
            raise msg
        return msg.encode("utf-8") if isinstance(msg, str) else msg

    def send(self, data):
        self.sent.append(data)

    def close(self, code=1000, reason=""):
        self.closed = True


def _server_messages():
    return [
        json.dumps(
            {
                "type": "session.created",
                "event_id": "e0",
                "session": {
                    "type": "realtime",
                    "model": "gpt-realtime",
                    "instructions": "be brief",
                    "output_modalities": ["audio"],
                    "audio": {
                        "input": {"format": {"type": "audio/pcm"}},
                        "output": {"format": {"type": "audio/pcm"}, "voice": "alloy"},
                    },
                },
            }
        ),
        json.dumps({"type": "input_audio_buffer.committed", "event_id": "e1", "item_id": "item_1"}),
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "event_id": "e2",
                "item_id": "item_1",
                "content_index": 0,
                "transcript": "what time is it?",
            }
        ),
        json.dumps({"type": "response.created", "event_id": "e3", "response": {"id": "resp_1"}}),
        json.dumps(
            {
                "type": "response.output_audio_transcript.done",
                "event_id": "e4",
                "response_id": "resp_1",
                "item_id": "item_2",
                "output_index": 0,
                "content_index": 0,
                "transcript": "It's noon.",
            }
        ),
        json.dumps(
            {
                "type": "response.done",
                "event_id": "e5",
                "response": {
                    "id": "resp_1",
                    "model": "gpt-realtime-2025",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 5000,
                        "output_tokens": 1300,
                        "total_tokens": 6300,
                        "input_token_details": {
                            "text_tokens": 200,
                            "audio_tokens": 4800,
                            "cached_tokens": 4000,
                            "image_tokens": 0,
                            "cached_tokens_details": {"text_tokens": 100, "audio_tokens": 3900, "image_tokens": 0},
                        },
                        "output_token_details": {"text_tokens": 100, "audio_tokens": 1200},
                    },
                },
            }
        ),
    ]


def _by_operation(spans):
    """Spans keyed by operation (resource); a turn emits at most one span per phase."""
    by_operation = {s.resource: s for s in spans}
    assert len(by_operation) == len(spans), f"unexpected duplicate phase spans: {[s.resource for s in spans]}"
    return by_operation


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_integration_spans(openai, openai_llmobs, test_spans):
    """A full realtime turn over the patched connection produces the turn's phase span tree."""
    messages = _server_messages()
    fake_ws = _FakeWebSocket(messages)
    conn = RealtimeConnection(fake_ws)

    client = openai.OpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)

    # client event flows through the patched send (records onto the fake socket)
    conn.input_audio_buffer.append(audio=_b64(b"\x01\x02"))
    assert fake_ws.sent, "expected the client event to reach the websocket"

    for _ in range(len(messages)):
        conn.recv()
    conn.close()

    spans = _by_operation([s for trace in test_spans.pop_traces() for s in trace])
    # The turn root, the llm (generation) span, and the user-speech window. No agent-speech span:
    # this turn's response carried a transcript but no output audio.
    assert sorted(spans) == ["createRealtimeResponse", "createRealtimeTurn", "createRealtimeUserSpeech"]
    root = spans["createRealtimeTurn"]
    llm = spans["createRealtimeResponse"]
    user = spans["createRealtimeUserSpeech"]

    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
    from tests.llmobs._utils import assert_llmobs_span_data

    data = _get_llmobs_data_metastruct(llm)
    assert_llmobs_span_data(
        data,
        span_kind="llm",
        name="OpenAI.createRealtimeResponse",
        parent_id=str(root.span_id),
        model_name="gpt-realtime-2025",
        model_provider="openai",
        input_messages=[
            {
                "role": "user",
                "content": "what time is it?",
                "audio_parts": [{"mime_type": "audio/wav", "content": _wav_b64(b"\x01\x02")}],
            }
        ],
        output_messages=[{"role": "assistant", "content": "It's noon."}],
        metrics={
            "input_tokens": 5000,
            "output_tokens": 1300,
            "total_tokens": 6300,
            "input_audio_tokens": 4800,
            "output_audio_tokens": 1200,
            "cache_read_input_tokens": 4000,
            "cache_audio_read_tokens": 3900,
            "input_text_tokens": 200,
            "input_image_tokens": 0,
            "output_text_tokens": 100,
            "cache_text_read_tokens": 100,
            "cache_image_read_tokens": 0,
        },
        # session config rides on each turn span as metadata now.
        metadata={"voice": "alloy", "output_audio_format": "audio/pcm", "input_audio_format": "audio/pcm"},
    )
    # The phase spans are workflow-kind timing regions under the root; the audio rides on the llm span.
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(root),
        span_kind="workflow",
        name="realtime audio turn",
        input_value="what time is it?",
        output_value="It's noon.",
    )
    assert_llmobs_span_data(
        _get_llmobs_data_metastruct(user),
        span_kind="workflow",
        name="user speech",
        parent_id=str(root.span_id),
        output_value="what time is it?",
    )
    # The root opens with the user speech and closes no earlier than its children.
    assert root.start_ns == user.start_ns
    assert llm.start_ns >= user.start_ns
    assert root.start_ns + root.duration_ns >= llm.start_ns + llm.duration_ns

    # The turn is grouped into a conversation via session_id.
    assert data.get("session_id")


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("parented", [False, True])
# The snapshot agent compares meta_struct opaquely; its IDs and audio are checked below.
@pytest.mark.snapshot(ignores=["meta.llmobs_parent_id", "meta.llmobs_trace_id", "meta_struct"])
def test_realtime_aligned_recording_preserves_trace_tree(openai, openai_llmobs, test_spans, monkeypatch, parented):
    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct

    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    messages = _server_messages()
    messages.insert(
        1,
        json.dumps(
            {"type": "input_audio_buffer.speech_started", "event_id": "vad", "item_id": "item_1", "audio_start_ms": 137}
        ),
    )
    messages.insert(
        -1,
        json.dumps(
            {
                "type": "response.output_audio.delta",
                "event_id": "audio",
                "response_id": "resp_1",
                "item_id": "item_2",
                "output_index": 0,
                "content_index": 0,
                "delta": _b64(_agent_pcm(100)),
            }
        ),
    )
    context = openai_llmobs.workflow(name="caller") if parented else nullcontext()
    with context as caller:
        conn = RealtimeConnection(_FakeWebSocket(messages))
        _realtime._attach_session(SimpleNamespace(_dd_client=openai.OpenAI(), _dd_model="gpt-realtime"), conn)
        raw = b"\x01\x00" * 2400 + b"\x02\x00" * 2400
        conn.input_audio_buffer.append(audio=_b64(raw[:4800]))
        clock.advance_ms(100)
        conn.input_audio_buffer.append(audio=_b64(raw[4800:]))
        for _ in messages:
            clock.advance_ms(1)
            conn.recv()
        conn.close()
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    phases = {span.resource: span for span in spans if span.resource.startswith("createRealtime")}
    assert set(phases) == {
        "createRealtimeTurn",
        "createRealtimeResponse",
        "createRealtimeUserSpeech",
        "createRealtimeAgentSpeech",
    }
    root = phases["createRealtimeTurn"]
    root_data = _get_llmobs_data_metastruct(root)
    assert root_data["meta"]["span"]["kind"] == "workflow"
    assert root.parent_id == (caller.span_id if parented else None)
    if parented:
        assert root_data["parent_id"] == str(caller.span_id)
    session = root_data["session_id"]
    for operation in ("createRealtimeResponse", "createRealtimeUserSpeech", "createRealtimeAgentSpeech"):
        child = phases[operation]
        data = _get_llmobs_data_metastruct(child)
        assert child.parent_id == root.span_id
        assert child.trace_id == root.trace_id
        assert data["parent_id"] == str(root.span_id)
        assert data["trace_id"] == root_data["trace_id"]
        assert data["session_id"] == session
    llm = _get_llmobs_data_metastruct(phases["createRealtimeResponse"])
    assert llm["meta"]["span"]["kind"] == "llm"
    assert llm["meta"]["input"]["messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(raw[137 * 48 :])}
    ]
    assert llm["meta"]["output"]["messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(100))}
    ]
    assert root.start_ns == phases["createRealtimeUserSpeech"].start_ns


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.snapshot(ignores=["meta.llmobs_parent_id", "meta.llmobs_trace_id", "meta_struct"])
def test_realtime_first_late_interruption_preserves_recording_and_phase(openai, openai_llmobs, test_spans, monkeypatch):
    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct

    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    messages = _server_messages()
    # Use the ordinary session/input lifecycle, with audio generation ahead of playback.
    messages.insert(
        -1,
        json.dumps(
            {
                "type": "response.output_audio.delta",
                "event_id": "audio",
                "response_id": "resp_1",
                "item_id": "audio_first",
                "output_index": 0,
                "content_index": 0,
                "delta": _b64(_agent_pcm(19650)),
            }
        ),
    )
    socket = _FakeWebSocket(messages)
    conn = RealtimeConnection(socket)
    _realtime._attach_session(SimpleNamespace(_dd_client=openai.OpenAI(), _dd_model="gpt-realtime"), conn)
    conn.input_audio_buffer.append(audio=_b64(_agent_pcm(100)))
    for message in messages:
        clock.advance_ms(1)
        if json.loads(message)["type"] == "response.done":
            clock.advance_ms(3500)
        conn.recv()
    state = conn._dd_realtime_state
    held = state._playing[0]
    audio_start = held.audio.start_ns
    generation_end = held.response_done_ns
    clock.advance_ms(4200)
    conn.send(
        {"type": "conversation.item.truncate", "item_id": "audio_first", "content_index": 0, "audio_end_ms": 7700}
    )
    conn.parse_event(
        json.dumps(
            {
                "type": "conversation.item.truncated",
                "event_id": "ack",
                "item_id": "audio_first",
                "content_index": 0,
                "audio_end_ms": 7700,
            }
        )
    )
    conn.close()
    spans = _by_operation([s for trace in test_spans.pop_traces() for s in trace])
    root, llm, agent = (
        spans[name] for name in ("createRealtimeTurn", "createRealtimeResponse", "createRealtimeAgentSpeech")
    )
    assert len(spans) == 4
    root_data = _get_llmobs_data_metastruct(root)
    llm_data = _get_llmobs_data_metastruct(llm)
    assert llm_data["meta"]["output"]["messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(7700))}
    ]
    for child in (llm, agent, spans["createRealtimeUserSpeech"]):
        data = _get_llmobs_data_metastruct(child)
        assert child.parent_id == root.span_id
        assert data["parent_id"] == str(root.span_id)
        assert data["trace_id"] == root_data["trace_id"]
        assert data["session_id"] == root_data["session_id"]
    assert agent.start_ns == audio_start
    _assert_ns(agent.duration_ns, 7700 * 1_000_000)
    _assert_ns(llm.start_ns + llm.duration_ns, generation_end)
    _assert_ns(root.start_ns + root.duration_ns, agent.start_ns + agent.duration_ns)


class _FakeConnectionClosedOK(Exception):
    """Name contains 'ConnectionClosed' so the close-detection wrapper matches it."""


class _ClosingFakeWebSocket(_FakeWebSocket):
    """Like _FakeWebSocket, but recv raises a connection-closed error once messages run out."""

    def recv(self, decode=False):
        if not self._messages:
            raise _FakeConnectionClosedOK()
        return super().recv(decode=decode)


def _awaiting_turn_messages():
    # transcription enabled + a committed audio turn whose transcript never arrives -> the turn is
    # parked in _awaiting and must be finalized when the connection closes.
    return [
        json.dumps(
            {
                "type": "session.created",
                "event_id": "e0",
                "session": {
                    "type": "realtime",
                    "model": "gpt-realtime",
                    "audio": {"input": {"format": {"type": "audio/pcm"}, "transcription": {"model": "whisper-1"}}},
                },
            }
        ),
        json.dumps({"type": "input_audio_buffer.committed", "event_id": "e1", "item_id": "item_1"}),
        json.dumps({"type": "response.created", "event_id": "e2", "response": {"id": "resp_1"}}),
        json.dumps({"type": "response.done", "event_id": "e3", "response": {"id": "resp_1", "status": "completed"}}),
    ]


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_recv_close_finalizes_without_explicit_close(openai, openai_llmobs, test_spans):
    """If the connection closes mid-iteration (no with/close()), the awaiting span is still finalized."""
    msgs = _awaiting_turn_messages()
    conn = RealtimeConnection(_ClosingFakeWebSocket(msgs))
    client = openai.OpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)

    # Drive events then let recv raise on close — never call conn.close().
    with pytest.raises(_FakeConnectionClosedOK):
        while True:
            conn.recv()

    spans = [s for trace in test_spans.pop_traces() for s in trace]
    # Nothing was spoken on either side (input committed with no appended audio, no output audio), so
    # the turn is just the root and the llm span - no phase windows to bracket.
    assert sorted(s.resource for s in spans) == ["createRealtimeResponse", "createRealtimeTurn"]


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_dropped_connection_finalizes_held_turn(openai, openai_llmobs, test_spans):
    """A turn held for playback is still submitted when the caller drops the connection.

    `with` blocks and a socket that closes are already covered (the SDK's `__exit__` closes, and
    `recv` raises), so this is the un-managed case: without the connection's finalizer nothing
    would ever flush the hold and the whole turn would be lost.
    """
    conn = RealtimeConnection(_FakeWebSocket([]))
    client = openai.OpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)
    state = conn._dd_realtime_state
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="r1")))
    state.on_server_event(
        _ns(type="response.output_audio.delta", response_id="r1", item_id="audio_r1", delta=_b64(_agent_pcm(5000)))
    )
    state.on_server_event(_ns(type="response.output_audio_transcript.done", response_id="r1", transcript="hi"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="r1", status="completed")))
    assert len(state._playing) == 1, "held while the agent's 5s of audio plays out"
    assert not [s for trace in test_spans.pop_traces() for s in trace], "nothing submitted while held"

    # Drop the connection the way an un-managed caller would: no close(), no closed socket.
    del conn, state
    gc.collect()

    spans = [s for trace in test_spans.pop_traces() for s in trace]
    assert sorted(s.resource for s in spans) == [
        "createRealtimeAgentSpeech",
        "createRealtimeResponse",
        "createRealtimeTurn",
    ]


class _FakeAsyncWebSocket:
    """Minimal async websocket double."""

    def __init__(self, server_messages):
        self._messages = list(server_messages)
        self.sent = []

    async def recv(self, decode=False):
        msg = self._messages.pop(0)
        if isinstance(msg, BaseException):
            raise msg
        return msg.encode("utf-8") if isinstance(msg, str) else msg

    async def send(self, data):
        self.sent.append(data)

    async def close(self, code=1000, reason=""):
        self.closed = True


@pytest.mark.skipif(AsyncRealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.asyncio
async def test_realtime_async_integration_spans(openai, openai_llmobs, test_spans):
    """The async connection path (async send/recv/close) produces the same phase span tree."""
    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
    from tests.llmobs._utils import assert_llmobs_span_data

    msgs = _server_messages()
    conn = AsyncRealtimeConnection(_FakeAsyncWebSocket(msgs))
    client = openai.AsyncOpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)

    await conn.input_audio_buffer.append(audio=_b64(b"\x01\x02"))
    for _ in range(len(msgs)):
        await conn.recv()
    await conn.close()

    spans = _by_operation([s for trace in test_spans.pop_traces() for s in trace])
    assert sorted(spans) == ["createRealtimeResponse", "createRealtimeTurn", "createRealtimeUserSpeech"]
    data = _get_llmobs_data_metastruct(spans["createRealtimeResponse"])
    assert_llmobs_span_data(
        data,
        span_kind="llm",
        name="OpenAI.createRealtimeResponse",
        parent_id=str(spans["createRealtimeTurn"].span_id),
        model_name="gpt-realtime-2025",
        output_messages=[{"role": "assistant", "content": "It's noon."}],
        metrics={
            "input_tokens": 5000,
            "output_tokens": 1300,
            "total_tokens": 6300,
            "input_audio_tokens": 4800,
            "output_audio_tokens": 1200,
            "cache_read_input_tokens": 4000,
            "cache_audio_read_tokens": 3900,
            "input_text_tokens": 200,
            "input_image_tokens": 0,
            "output_text_tokens": 100,
            "cache_text_read_tokens": 100,
            "cache_image_read_tokens": 0,
        },
    )
    assert data.get("session_id")


def _turn_messages(response_id, item_id, out_audio_b64, out_transcript):
    """Server events for one full turn: committed input, transcription, response with output audio."""
    return [
        json.dumps({"type": "input_audio_buffer.committed", "event_id": "c" + response_id, "item_id": item_id}),
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "event_id": "t" + response_id,
                "item_id": item_id,
                "transcript": "hi " + response_id,
            }
        ),
        json.dumps({"type": "response.created", "event_id": "rc" + response_id, "response": {"id": response_id}}),
        json.dumps(
            {
                "type": "response.output_audio.delta",
                "event_id": "ad" + response_id,
                "response_id": response_id,
                "delta": out_audio_b64,
            }
        ),
        json.dumps(
            {
                "type": "response.output_audio_transcript.done",
                "event_id": "td" + response_id,
                "response_id": response_id,
                "transcript": out_transcript,
            }
        ),
        json.dumps(
            {
                "type": "response.done",
                "event_id": "rd" + response_id,
                "response": {"id": response_id, "status": "completed"},
            }
        ),
    ]


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_integration_multi_turn_with_output_audio(openai, openai_llmobs, test_spans):
    """Two turns over one connection produce two phase trees sharing a session_id, each with output
    audio, and each agent-speech window sized from that audio rather than from wall clock.
    """
    session = json.dumps(
        {
            "type": "session.created",
            "event_id": "e0",
            "session": {
                "type": "realtime",
                "model": "gpt-realtime",
                "audio": {
                    "input": {"format": {"type": "audio/pcm"}},
                    "output": {"format": {"type": "audio/pcm"}, "voice": "alloy"},
                },
            },
        }
    )
    messages = [session]
    messages += _turn_messages("r1", "item_1", _b64(b"\x01\x02"), "first answer")
    messages += _turn_messages("r2", "item_2", _b64(b"\x03\x04"), "second answer")

    conn = RealtimeConnection(_FakeWebSocket(messages))
    client = openai.OpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)
    for _ in range(len(messages)):
        conn.recv()
    conn.close()

    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct

    spans = [s for trace in test_spans.pop_traces() for s in trace]
    # Two turns, each a root + llm + agent-speech window (no client audio was appended, so neither
    # turn has a user-speech window).
    assert sorted(s.resource for s in spans) == [
        "createRealtimeAgentSpeech",
        "createRealtimeAgentSpeech",
        "createRealtimeResponse",
        "createRealtimeResponse",
        "createRealtimeTurn",
        "createRealtimeTurn",
    ]
    turns = sorted((s for s in spans if s.resource == "createRealtimeTurn"), key=lambda s: s.start_ns)
    llm_spans = sorted((s for s in spans if s.resource == "createRealtimeResponse"), key=lambda s: s.start_ns)
    agent_spans = sorted((s for s in spans if s.resource == "createRealtimeAgentSpeech"), key=lambda s: s.start_ns)
    span_data = [_get_llmobs_data_metastruct(s) for s in llm_spans]
    # Both turns grouped into one conversation.
    assert span_data[0]["session_id"] == span_data[1]["session_id"]
    # Each turn's output carries a playable WAV audio_part.
    for data, raw in zip(span_data, (b"\x01\x02", b"\x03\x04")):
        out = data["meta"]["output"]["messages"][0]
        assert out["audio_parts"] == [{"mime_type": "audio/wav", "content": _wav_b64(raw)}]
    for turn, llm, agent in zip(turns, llm_spans, agent_spans):
        assert _get_llmobs_data_metastruct(llm)["parent_id"] == str(turn.span_id)
        assert _get_llmobs_data_metastruct(agent)["parent_id"] == str(turn.span_id)
        # The window is the playback duration of the 2 bytes of PCM16 above (~42 us), not the wall
        # clock the events happened to take.
        assert 0 < agent.duration_ns < 1_000_000


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_integration_tool_call(openai, openai_llmobs, test_spans):
    """A function_call in response.done is captured as a tool_call on the turn span (real integration)."""
    messages = [
        json.dumps(
            {"type": "session.created", "event_id": "e0", "session": {"type": "realtime", "model": "gpt-realtime"}}
        ),
        json.dumps({"type": "response.created", "event_id": "rc", "response": {"id": "r1"}}),
        json.dumps(
            {
                "type": "response.done",
                "event_id": "rd",
                "response": {
                    "id": "r1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "name": "get_weather",
                            "call_id": "call_1",
                            "arguments": '{"city": "Paris"}',
                        }
                    ],
                },
            }
        ),
    ]
    conn = RealtimeConnection(_FakeWebSocket(messages))
    client = openai.OpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)
    for _ in range(len(messages)):
        conn.recv()
    conn.close()

    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct

    spans = _by_operation([s for trace in test_spans.pop_traces() for s in trace])
    # A tool-call-only response speaks nothing, so there is no agent-speech window.
    assert sorted(spans) == ["createRealtimeResponse", "createRealtimeTurn"]
    out = _get_llmobs_data_metastruct(spans["createRealtimeResponse"])["meta"]["output"]["messages"][0]
    assert out["tool_calls"] == [
        {"name": "get_weather", "arguments": {"city": "Paris"}, "tool_id": "call_1", "type": "function"}
    ]


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_patch_and_unpatch(openai):
    """patch() wraps the realtime connection methods; unpatch() restores them."""
    from ddtrace.contrib.internal.openai.patch import patch
    from ddtrace.contrib.internal.openai.patch import unpatch

    methods = ("parse_event", "send", "recv", "close")
    # The `openai` fixture already called patch().
    for m in methods:
        assert hasattr(getattr(RealtimeConnection, m), "__wrapped__"), "%s should be wrapped" % m
        assert hasattr(getattr(AsyncRealtimeConnection, m), "__wrapped__"), "async %s should be wrapped" % m

    unpatch()
    for m in methods:
        assert not hasattr(getattr(RealtimeConnection, m), "__wrapped__"), "%s should be unwrapped" % m
        assert not hasattr(getattr(AsyncRealtimeConnection, m), "__wrapped__"), "async %s should be unwrapped" % m

    patch()  # restore for the fixture's teardown
    assert hasattr(RealtimeConnection.parse_event, "__wrapped__")


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("outcome", ["recover", "abort", "exhaust", "callback_error", "close"])
@pytest.mark.asyncio
async def test_realtime_iterator_owns_reconnection_lifetime(openai, openai_llmobs, test_spans, asynchronous, outcome):
    pytest.importorskip("websockets")

    from websockets.exceptions import ConnectionClosedError
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct

    cls = AsyncRealtimeConnection if asynchronous else RealtimeConnection
    if "on_reconnecting" not in inspect.signature(cls).parameters:
        pytest.skip("SDK predates automatic Realtime reconnection")
    socket_cls = _FakeAsyncWebSocket if asynchronous else _FakeWebSocket
    terminal = ConnectionClosedOK(Close(1000, "done"), Close(1000, "done"), True)
    initial = [_server_messages()[0]] + _turn_messages("before", "u1", _b64(_agent_pcm(1000)), "before")
    first = socket_cls(initial + [ConnectionClosedError(None, None)])
    recovered = socket_cls(
        [_server_messages()[0]] + _turn_messages("after", "u2", _b64(_agent_pcm(1000)), "after") + [terminal]
    )
    pending_tasks = []
    seen_closed = []
    recovery_pcm = b"\x03\x04" * 240

    def make_ws(*args):
        if outcome == "exhaust":
            raise ConnectionRefusedError("offline retry failed")
        return recovered

    async def async_make_ws(*args):
        return make_ws(*args)

    def send_input():
        conn.send({"type": "input_audio_buffer.append", "audio": _b64(recovery_pcm)})
        conn.send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "queued input"}],
                },
            }
        )

    async def async_send_input():
        await conn.send({"type": "input_audio_buffer.append", "audio": _b64(recovery_pcm)})
        await conn.send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "queued input"}],
                },
            }
        )

    def on_reconnecting(event):
        seen_closed.append(state._closed)
        if outcome == "recover":
            if asynchronous:
                pending_tasks.append(asyncio.create_task(async_send_input()))
            else:
                send_input()
        elif outcome == "abort":
            return {"abort": True}
        elif outcome == "callback_error":
            raise RuntimeError("retry callback failed")
        elif outcome == "close":
            if asynchronous:
                pending_tasks.append(asyncio.create_task(conn.close()))
            else:
                conn.close()
        return None

    conn = cls(
        first,
        make_ws=async_make_ws if asynchronous else make_ws,
        on_reconnecting=on_reconnecting,
        initial_delay=0,
        max_delay=0,
        max_retries=1,
    )
    client = openai.AsyncOpenAI() if asynchronous else openai.OpenAI()
    _realtime._attach_session(SimpleNamespace(_dd_client=client, _dd_model="gpt-realtime"), conn)
    state = conn._dd_realtime_state

    async def collect():
        if asynchronous:
            return [event async for event in conn]
        return list(conn)

    try:
        if outcome == "recover":
            events = await collect()
            assert len(events) == len(initial) + 7
        else:
            with pytest.raises(ConnectionClosedError):
                await collect()
        if pending_tasks:
            await asyncio.gather(*pending_tasks)
        assert seen_closed == [False], "only the SDK iterator knows whether the disconnect is terminal"
        assert conn._dd_realtime_state is state
        assert state._closed
        spans = [span for trace in test_spans.pop_traces() for span in trace]
        llms = [s for s in spans if s.resource == "createRealtimeResponse"]
        assert len(llms) == (2 if outcome == "recover" else 1)
        data = [_get_llmobs_data_metastruct(s) for s in llms]
        assert len({d["session_id"] for d in data}) == 1
        if outcome == "recover":
            after = next(d for d in data if d["meta"]["output"]["messages"][0]["content"] == "after")
            assert after["meta"]["input"]["messages"][0]["audio_parts"] == [
                {"mime_type": "audio/wav", "content": _wav_b64(recovery_pcm)}
            ]
            assert len(recovered.sent) == 2
        state.on_server_event({"type": "response.created", "response": {"id": "late"}})
        assert not state._responses
    finally:
        if asynchronous:
            await conn.close()
        else:
            conn.close()
        if pending_tasks:
            await asyncio.gather(*pending_tasks)


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_abandoned_iterator_keeps_direct_receive_cleanup(openai, openai_llmobs, test_spans):
    pytest.importorskip("websockets")

    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    terminal = ConnectionClosedOK(Close(1000, "done"), Close(1000, "done"), True)
    message = json.dumps({"type": "response.created", "event_id": "r", "response": {"id": "r1"}})
    conn = RealtimeConnection(_FakeWebSocket([message, terminal]))
    _realtime._attach_session(SimpleNamespace(_dd_client=openai.OpenAI(), _dd_model="gpt-realtime"), conn)
    iterator = iter(conn)
    assert next(iterator).type == "response.created"
    iterator.close()
    assert not conn._dd_realtime_state._closed
    with pytest.raises(ConnectionClosedOK):
        conn.recv()
    assert conn._dd_realtime_state._closed
    conn.close()
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len([s for s in spans if s.resource == "createRealtimeResponse"]) == 1


@pytest.mark.skipif(AsyncRealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.asyncio
async def test_realtime_cancelled_iterator_keeps_observer_open(openai, openai_llmobs):
    pytest.importorskip("websockets")
    entered = asyncio.Event()

    class WaitingSocket(_FakeAsyncWebSocket):
        async def recv(self, decode=False):
            entered.set()
            await asyncio.Future()

    conn = AsyncRealtimeConnection(WaitingSocket([]))
    _realtime._attach_session(SimpleNamespace(_dd_client=openai.AsyncOpenAI(), _dd_model="gpt-realtime"), conn)
    iterator = conn.__aiter__()
    receiving = asyncio.create_task(iterator.__anext__())
    await asyncio.wait_for(entered.wait(), 2)
    receiving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiving
    assert not conn._dd_realtime_state._closed
    await conn.close()
    assert conn._dd_realtime_state._closed


@pytest.mark.skipif(AsyncRealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.asyncio
async def test_realtime_child_task_does_not_inherit_expired_iteration(openai, openai_llmobs, test_spans):
    pytest.importorskip("websockets")

    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    release = asyncio.Event()
    children = []

    async def receive_after_yield():
        await release.wait()
        with pytest.raises(ConnectionClosedOK):
            await conn.recv()

    class ChildSocket(_FakeAsyncWebSocket):
        async def recv(self, decode=False):
            if not children:
                children.append(asyncio.create_task(receive_after_yield()))
            return await super().recv(decode=decode)

    terminal = ConnectionClosedOK(Close(1000, "done"), Close(1000, "done"), True)
    message = json.dumps({"type": "response.created", "event_id": "r", "response": {"id": "r1"}})
    conn = AsyncRealtimeConnection(ChildSocket([message, terminal]))
    _realtime._attach_session(SimpleNamespace(_dd_client=openai.AsyncOpenAI(), _dd_model="gpt-realtime"), conn)
    iterator = conn.__aiter__()
    try:
        assert (await iterator.__anext__()).type == "response.created"
        release.set()
        await asyncio.wait_for(asyncio.gather(*children), 2)
        assert conn._dd_realtime_state._closed
        spans = [span for trace in test_spans.pop_traces() for span in trace]
        assert len([s for s in spans if s.resource == "createRealtimeResponse"]) == 1
    finally:
        release.set()
        await iterator.aclose()
        await conn.close()


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("error_close", [False, True])
@pytest.mark.asyncio
async def test_realtime_iterator_without_observer_preserves_sdk_behavior(openai, asynchronous, error_close):
    pytest.importorskip("websockets")
    from websockets.exceptions import ConnectionClosedError
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    terminal = (
        ConnectionClosedError(None, None)
        if error_close
        else ConnectionClosedOK(Close(1000, "done"), Close(1000, "done"), True)
    )
    message = json.dumps({"type": "response.created", "event_id": "r", "response": {"id": "r1"}})
    cls = AsyncRealtimeConnection if asynchronous else RealtimeConnection
    socket_cls = _FakeAsyncWebSocket if asynchronous else _FakeWebSocket
    conn = cls(socket_cls([message, terminal]))
    assert not hasattr(conn, "_dd_realtime_state")
    events = []

    async def collect():
        if asynchronous:
            async for event in conn:
                events.append(event)
        else:
            events.extend(conn)

    try:
        if error_close:
            with pytest.raises(ConnectionClosedError) as raised:
                await collect()
            assert raised.value is terminal
        else:
            await collect()
        assert [event.type for event in events] == ["response.created"]
        assert not hasattr(conn, "_dd_realtime_state")
    finally:
        if asynchronous:
            await conn.close()
        else:
            conn.close()


def test_realtime_transport_loss_resets_new_server_timeline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    mic = _Mic(state, clock)
    mic.stream(600)
    mic.speech_started()
    mic.stream(100)
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="old-input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="unfinished")))
    state.on_server_event(
        _ns(type="response.output_audio.delta", response_id="unfinished", delta=_b64(_agent_pcm(100)))
    )
    mic.stream(200)
    lost_ns = clock.now
    session_id = state._session_id

    state.on_transport_lost()
    assert len(integration.responses) == 1
    _assert_ns(integration.responses[0]["span"].finish_ns, lost_ns)
    old_root = next(w["span"] for w in integration.workflows if w["name"] == "realtime audio turn")
    _assert_ns(old_root.finish_ns, lost_ns)
    assert not state._responses and not state._awaiting and not state._playing
    assert not state._pending_input.audio.present
    assert state._input_buffer_ms == 0 and state._input_buffer_ms_at_ns is None
    assert not state._closed and state._session_id == session_id

    queued = _Mic(state, clock)
    queued.stream(200)  # queued in the SDK before the new server confirms its format
    assert state._pending_input_bytes == 200 * 48
    state.on_server_event(_session_created(transcription=False))
    queued.stream(100)
    queued.speech_started()
    assert state._input_buffer_ms == 300
    onset_ns = clock.now - _BLOCK_MS * 1_000_000
    queued.stream(100)
    spoken = queued.speech_blocks()
    _respond(state, queued, "recovered", agent_audio_ms=100)
    response = integration.responses[1]
    assert response["input_messages"][0]["audio_parts"] == [{"mime_type": "audio/wav", "content": _wav_b64(spoken)}]
    users = [w["span"] for w in integration.workflows if w["name"] == "user speech"]
    assert users[-1].start_ns == onset_ns
    assert "input_audio_alignment" not in response["metadata"]


def test_realtime_call_attachment_retains_session_across_transport_loss(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created())
    mic = _Mic(state, clock)
    mic.stream(500)
    state.on_server_event(_ns(type="response.created", response=_ns(id="ongoing")))
    mic.stream(100)
    pending = state._pending_input
    buffered_ms = state._input_buffer_ms
    state.on_transport_lost(session_persists=True)
    assert state._input_buffer_ms == buffered_ms
    assert state._pending_input is pending and pending.audio.present
    assert "ongoing" in state._responses
    assert not integration.responses and not state._closed
    state.finish_session()
    assert len(integration.responses) == 1


def test_realtime_transport_loss_cannot_publish_a_stale_turn(monkeypatch):
    integration, state = _new_state()
    entered, release, finished = original_Event(), original_Event(), original_Event()
    original = integration.trace

    def trace(operation_id, **kwargs):
        span = original(operation_id, **kwargs)
        if operation_id == "createRealtimeTurn":
            entered.set()
            assert release.wait(5)
        return span

    monkeypatch.setattr(integration, "trace", trace)

    def parse():
        try:
            state.on_server_event(_ns(type="response.created", response=_ns(id="old")))
        finally:
            finished.set()

    parsing = Thread(target=parse)
    parsing.start()
    try:
        assert entered.wait(5)
        state.on_transport_lost()
    finally:
        release.set()
        parsing.join(5)
    assert finished.is_set()
    assert not state._responses
    assert len(integration.responses) == 1


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize(
    "options,persistent",
    [
        ({"model": "gpt-realtime"}, False),
        ({"call_id": "continuing-call"}, True),
        ({"extra_query": {"call_id": "continuing-call"}}, True),
    ],
)
def test_realtime_connection_tracks_persistent_call_attachment(openai, openai_llmobs, options, persistent):
    client = openai.OpenAI()
    realtime = getattr(client, "realtime", None)
    if realtime is None or "call_id" not in inspect.signature(realtime.connect).parameters:
        pytest.skip("SDK predates call attachments")
    manager = realtime.connect(**options)
    conn = RealtimeConnection(_FakeWebSocket([]))
    _realtime._attach_session(manager, conn)
    assert conn._dd_realtime_persistent_session is persistent
    conn.close()


@pytest.mark.parametrize("expired", [False, True])
def test_realtime_transport_loss_during_export_keeps_recovery_input(monkeypatch, expired):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    mic = _Mic(state, clock)
    mic.stream(100)
    mic.speech_started()
    _respond(state, mic, "prior", agent_audio_ms=1000, playback_ms=0)
    if expired:
        clock.advance_ms(1100)
    entered, release, finished = original_Event(), original_Event(), original_Event()
    original = integration._llmobs_set_tags_from_realtime_response

    def tag(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    def parse():
        try:
            state.on_server_event(_ns(type="response.created", response=_ns(id="stale")))
        finally:
            finished.set()

    monkeypatch.setattr(integration, "_llmobs_set_tags_from_realtime_response", tag)
    parsing = Thread(target=parse)
    parsing.start()
    recovery_pcm = _agent_pcm(100)
    try:
        assert entered.wait(5)
        clock.advance_ms(50)
        lost_ns = clock.now
        state.on_transport_lost()
        state.on_server_event(_session_created(transcription=False))
        state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(recovery_pcm)})
        state.on_client_event(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "recovery"}]},
            }
        )
    finally:
        release.set()
        parsing.join(5)
    assert finished.is_set()
    assert not state._responses
    assert b"".join(base64.b64decode(chunk) for chunk in state._pending_input.audio.chunks) == recovery_pcm
    assert state._pending_input.text == "recovery"
    assert len(integration.responses) == 2
    _assert_ns(integration.responses[1]["span"].finish_ns, lost_ns)
    state.on_server_event(_ns(type="response.created", response=_ns(id="new")))
    state.finish_session()
    assert integration.responses[-1]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(recovery_pcm)}
    ]


def test_realtime_transport_loss_during_mic_export_drops_old_input(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    mic = _Mic(state, clock)
    mic.stream(100)
    mic.speech_started()
    _respond(state, mic, "prior", agent_audio_ms=1000, playback_ms=0)
    clock.advance_ms(1100)
    entered, release, finished = original_Event(), original_Event(), original_Event()
    original = integration._llmobs_set_tags_from_realtime_response

    def tag(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def send():
        try:
            state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(b"\x01\x00" * 240)})
        finally:
            finished.set()

    monkeypatch.setattr(integration, "_llmobs_set_tags_from_realtime_response", tag)
    sending = Thread(target=send)
    sending.start()
    recovery_pcm = b"\x03\x00" * 480
    try:
        assert entered.wait(5)
        state.on_transport_lost()
        state.on_server_event(_session_created(transcription=False))
        state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(recovery_pcm)})
    finally:
        release.set()
        sending.join(5)
    assert finished.is_set()
    assert b"".join(base64.b64decode(chunk) for chunk in state._pending_input.audio.chunks) == recovery_pcm
    assert state._input_buffer_ms == 20


@pytest.mark.parametrize("source", ["client", "server"])
@pytest.mark.parametrize("phase", ["generating", "playing"])
def test_realtime_response_keeps_generation_settings(monkeypatch, source, phase):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="old")))
    state.on_server_event(
        _ns(type="response.output_audio.delta", response_id="old", item_id="audio_old", delta=_b64(_agent_pcm(1000)))
    )
    if phase == "playing":
        state.on_server_event(_ns(type="response.done", response=_ns(id="old", status="completed")))
    clock.advance_ms(1100)
    event = {
        "type": "session.update" if source == "client" else "session.updated",
        "session": {"instructions": "instructions for the next generation"},
    }
    (state.on_client_event if source == "client" else state.on_server_event)(event)
    if phase == "generating":
        state.on_server_event(_ns(type="response.done", response=_ns(id="old", status="completed")))
    assert integration.responses[0]["metadata"]["instructions"] == "be brief"
    assert integration.responses[0]["metadata"]["voice"] == "alloy"
    state.on_server_event(_ns(type="response.created", response=_ns(id="new")))
    state.on_server_event(_ns(type="response.output_text.done", response_id="new", text="new"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="new", status="completed")))
    assert integration.responses[1]["metadata"]["instructions"] == "instructions for the next generation"


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("input_item", [False, True])
@pytest.mark.parametrize(
    "explicit,next_call,changed",
    [
        (False, "call-b", True),
        (False, "call-a", False),
        (True, "call-b", False),
    ],
)
@pytest.mark.asyncio
async def test_realtime_reconnect_uses_effective_call_identity(
    openai, openai_llmobs, test_spans, monkeypatch, asynchronous, input_item, explicit, next_call, changed
):
    pytest.importorskip("websockets")
    from websockets.exceptions import ConnectionClosedError
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    from ddtrace.llmobs._utils import _get_llmobs_data_metastruct

    cls = AsyncRealtimeConnection if asynchronous else RealtimeConnection
    if "on_reconnecting" not in inspect.signature(cls).parameters:
        pytest.skip("SDK predates reconnect callbacks")
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    socket_cls = _FakeAsyncWebSocket if asynchronous else _FakeWebSocket
    initial = [
        _server_messages()[0],
        json.dumps({"type": "input_audio_buffer.committed", "item_id": "old-input"}),
        json.dumps({"type": "response.created", "response": {"id": "old"}}),
        json.dumps(
            {
                "type": "response.output_audio.delta",
                "response_id": "old",
                "item_id": "old-audio",
                "delta": _b64(_agent_pcm(100)),
            }
        ),
        ConnectionClosedError(None, None),
    ]
    first = socket_cls(initial)
    terminal = ConnectionClosedOK(Close(1000, "done"), Close(1000, "done"), True)
    recovered_messages = [_server_messages()[0]]
    if not changed:
        recovered_messages.append(
            json.dumps({"type": "response.done", "response": {"id": "old", "status": "completed"}})
        )
    recovered_messages += [
        json.dumps({"type": "input_audio_buffer.committed", "item_id": "new-input"}),
        json.dumps({"type": "response.created", "response": {"id": "new"}}),
        json.dumps({"type": "response.output_text.done", "response_id": "new", "text": "new reply"}),
        json.dumps({"type": "response.done", "response": {"id": "new", "status": "completed"}}),
        terminal,
    ]
    recovered = socket_cls(recovered_messages)
    pending = []
    drops = []

    def send_text(text):
        conn.send(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
            }
        )

    async def send_async_text(text):
        await conn.send(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
            }
        )

    def audio_event(duration, transcript):
        audio = _b64(_agent_pcm(duration))
        if input_item:
            return {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_audio", "audio": audio, "transcript": transcript}],
                },
            }
        return {"type": "input_audio_buffer.append", "audio": audio}

    async def queue_new():
        await send_async_text("new pending")
        await conn.send(audio_event(20, "new spoken"))

    def reconnecting(event):
        drops.append(clock.now)
        if asynchronous:
            pending.append(asyncio.create_task(queue_new()))
        else:
            send_text("new pending")
            conn.send(audio_event(20, "new spoken"))
        return {"extra_query": {"call_id": next_call}}

    def make_ws(query, headers):
        clock.advance_ms(2000)
        return recovered

    async def async_make_ws(query, headers):
        if pending:
            await asyncio.gather(*pending)
        return make_ws(query, headers)

    conn = cls(
        first,
        extra_query={"call_id": "call-a"},
        make_ws=async_make_ws if asynchronous else make_ws,
        on_reconnecting=reconnecting,
        initial_delay=0,
        max_delay=0,
        max_retries=1,
    )
    original_factory, original_callback = conn._make_ws, conn._on_reconnecting
    owner = SimpleNamespace(
        _dd_client=openai.AsyncOpenAI() if asynchronous else openai.OpenAI(),
        _dd_model="gpt-realtime",
        _dd_realtime_call_id="call-a",
        _dd_realtime_explicit_call_id="call-a" if explicit else None,
    )
    _realtime._attach_session(owner, conn)
    old = None
    sessions = 0

    async def observed(event):
        nonlocal old, sessions
        clock.advance_ms(1)
        if event.type == "response.created" and event.response.id == "old":
            old = conn._dd_realtime_state._responses["old"]
            if asynchronous:
                await send_async_text("old pending")
                await conn.send(audio_event(10, "old spoken"))
            else:
                send_text("old pending")
                conn.send(audio_event(10, "old spoken"))
        if event.type == "response.created" and event.response.id == "new":
            turn = conn._dd_realtime_state._responses["new"]
            assert turn.input.text == ("new pending" if changed else "old pendingnew pending")
        if event.type == "session.created":
            sessions += 1
            if sessions == 2:
                assert old.finalized is changed
                if changed:
                    _assert_ns(old.span.start_ns + old.span.duration_ns, drops[0])

    try:
        if asynchronous:
            async for event in conn:
                await observed(event)
        else:
            for event in conn:
                await observed(event)
        if pending:
            await asyncio.gather(*pending)
        assert conn._make_ws is original_factory and conn._on_reconnecting is original_callback
        assert conn._dd_realtime_call_id == ("call-a" if explicit else next_call)
        spans = [s for trace in test_spans.pop_traces() for s in trace]
        data = [_get_llmobs_data_metastruct(s) for s in spans if s.resource == "createRealtimeResponse"]
        assert len(data) == 2
        new = next(d for d in data if d["meta"]["output"]["messages"][0]["content"] == "new reply")
        message = new["meta"]["input"]["messages"][0]
        expected = "new spoken" if changed else "old spokennew spoken"
        if not input_item:
            expected = "new pending" if changed else "old pendingnew pending"
        assert message["content"] == expected
        if changed:
            assert "audio_parts" not in message
            assert new["meta"]["metadata"]["input_audio_alignment"] == "unavailable"
        else:
            assert message["audio_parts"] == [
                {"mime_type": "audio/wav", "content": _wav_b64(_agent_pcm(10) + _agent_pcm(20))}
            ]
    finally:
        if asynchronous:
            await conn.close()
        else:
            conn.close()


@pytest.mark.parametrize("call", [False, True])
def test_realtime_model_recovery_checks_replacement_call_audio_alignment(monkeypatch, call):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost()
    audio = _agent_pcm(20)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_reconnect_target(session_persists=False, session_is_call=call)
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="recovered-input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="recovered")))
    state.on_server_event(_ns(type="response.output_text.done", response_id="recovered", text="reply"))
    state.on_server_event(_ns(type="response.done", response=_ns(id="recovered", status="completed")))
    response = integration.responses[0]
    if call:
        assert response["input_messages"] == [{"role": "user", "content": "[audio]"}]
        assert response["metadata"]["input_audio_alignment"] == "unavailable"
    else:
        assert response["input_messages"][0]["audio_parts"] == [{"mime_type": "audio/wav", "content": _wav_b64(audio)}]
        assert "input_audio_alignment" not in response["metadata"]


@pytest.mark.parametrize("clip_first", [False, True])
@pytest.mark.parametrize("onset_ms", [0, 5])
def test_realtime_review_vad_retains_standalone_audio(monkeypatch, clip_first, onset_ms):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    clip, mic = _agent_pcm(10), b"\x02\x00" * 240
    item = {
        "type": "conversation.item.create",
        "item": {"role": "user", "content": [{"type": "input_audio", "audio": _b64(clip)}]},
    }
    if clip_first:
        state.on_client_event(item)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(mic)})
    if not clip_first:
        state.on_client_event(item)
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=onset_ms))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    trimmed = mic[onset_ms * 48 :]
    expected = clip + trimmed if clip_first else trimmed + clip
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(expected)}
    ]


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
def test_realtime_review_vad_waits_for_accepted_microphone_append(openai, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    accepted, release, sent = original_Event(), original_Event(), original_Event()
    errors = []

    class Socket(_FakeWebSocket):
        def send(self, data):
            accepted.set()
            if not release.wait(5):
                raise RuntimeError("microphone gate timed out")

    conn = RealtimeConnection(Socket([]))
    conn._dd_realtime_state = state
    audio = _agent_pcm(20)

    def send():
        try:
            conn.send({"type": "input_audio_buffer.append", "audio": _b64(audio)})
        except BaseException as exc:
            errors.append(exc)
        finally:
            sent.set()

    sender = Thread(target=send)
    sender.start()
    try:
        assert accepted.wait(5)
        state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=5))
    finally:
        release.set()
        sender.join(5)
    assert sent.is_set() and not errors
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert "input_audio_alignment" not in integration.responses[0]["metadata"]
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(audio[5 * 48 :])}
    ]
    conn.close()


def test_realtime_review_replacement_session_drops_stale_settings(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="old")))
    clock.advance_ms(100)
    state.on_transport_lost()
    state.on_server_event(
        {"type": "session.created", "session": {"model": "replacement", "output_modalities": ["text"]}}
    )
    state.on_server_event(_ns(type="response.created", response=_ns(id="new")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="new", status="completed")))
    assert integration.responses[0]["metadata"]["voice"] == "alloy"
    assert integration.responses[1]["metadata"] == {"output_modalities": ["text"]}
    assert integration.responses[1]["model_name"] == "replacement"


def test_realtime_review_failed_call_recovery_ends_generation_at_disconnect(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="unfinished")))
    clock.advance_ms(3000)
    lost_ns = clock.now
    state.on_transport_lost(session_persists=True)
    clock.advance_ms(2000)
    state.finish_session()
    _assert_ns(integration.responses[0]["span"].finish_ns, lost_ns)


@pytest.mark.parametrize("old_pending", [False, True])
def test_realtime_review_call_to_model_retains_only_recovery_audio(monkeypatch, old_pending):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    if old_pending:
        state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(_agent_pcm(10))})
    state.on_transport_lost(session_persists=True)
    audio = b"\x02\x00" * 480
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_reconnect_target(session_persists=False, session_is_call=False)
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert "input_audio_alignment" not in integration.responses[0]["metadata"]
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(audio)}
    ]
    assert state._input_buffer_ms == 20


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_realtime_review_failed_flush_commits_only_sdk_accepted_target(openai, monkeypatch, asynchronous):
    pytest.importorskip("websockets")
    from websockets.exceptions import ConnectionClosedError

    cls = AsyncRealtimeConnection if asynchronous else RealtimeConnection
    if "on_reconnecting" not in inspect.signature(cls).parameters:
        pytest.skip("SDK predates reconnect callbacks")
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    _, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="response.created", response=_ns(id="old")))
    old = state._responses["old"]
    clock.advance_ms(100)
    lost_ns = clock.now
    state.on_transport_lost(session_persists=True)
    observed, opened = [], []

    class FailedSocket(_FakeWebSocket):
        def send(self, data):
            raise RuntimeError("queue flush failed")

    class FailedAsyncSocket(_FakeAsyncWebSocket):
        async def send(self, data):
            raise RuntimeError("queue flush failed")

    sockets = [
        (FailedAsyncSocket if asynchronous else FailedSocket)([]),
        (_FakeAsyncWebSocket if asynchronous else _FakeWebSocket)([]),
    ]

    def make_ws(query, headers):
        socket = sockets.pop(0)
        socket.request = _ns(path="/realtime?call_id=" + query["call_id"])
        opened.append((socket, query["call_id"]))
        return socket

    async def async_make_ws(query, headers):
        return make_ws(query, headers)

    def reconnecting(event):
        observed.append(old.finalized)
        conn._send_queue.enqueue(json.dumps({"type": "input_audio_buffer.append", "audio": _b64(_agent_pcm(10))}))
        return {"extra_query": {"call_id": "call-b" if len(observed) == 1 else "call-a"}}

    conn = cls(
        (_FakeAsyncWebSocket if asynchronous else _FakeWebSocket)([]),
        extra_query={"call_id": "call-a"},
        make_ws=async_make_ws if asynchronous else make_ws,
        on_reconnecting=reconnecting,
        initial_delay=0,
        max_delay=0,
        max_retries=2,
    )
    conn._dd_realtime_state = state
    conn._dd_realtime_call_id = "call-a"
    conn._dd_realtime_persistent_session = True
    try:
        result = (
            await conn._reconnect(ConnectionClosedError(None, None))
            if asynchronous
            else conn._reconnect(ConnectionClosedError(None, None))
        )
        assert result is True
        # Some SDKs retry flush failures; older ones accept the first socket anyway.
        assert observed and not any(observed)
        accepted = next(call_id for socket, call_id in opened if socket is conn._connection)
        assert conn._dd_realtime_call_id == accepted
        if accepted == "call-a":
            assert state._responses["old"] is old and not old.finalized
        else:
            assert old.finalized and "old" not in state._responses
            _assert_ns(old.span.finish_ns, lost_ns)
    finally:
        if asynchronous:
            await conn.close()
        else:
            conn.close()


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("source", ["default", "url", "default_and_query"])
@pytest.mark.asyncio
async def test_realtime_review_effective_handshake_call_identity(
    openai, openai_llmobs, monkeypatch, asynchronous, source
):
    pytest.importorskip("websockets")
    import websockets.asyncio.client
    from websockets.exceptions import ConnectionClosedError
    import websockets.sync.client

    cls = AsyncRealtimeConnection if asynchronous else RealtimeConnection
    if "on_reconnecting" not in inspect.signature(cls).parameters:
        pytest.skip("SDK predates reconnect callbacks")
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    sockets = []

    def connect(url, **kwargs):
        socket = (_FakeAsyncWebSocket if asynchronous else _FakeWebSocket)([])
        socket.request = _ns(path=str(url))
        socket.call_id = parse_qs(urlsplit(str(url)).query).get("call_id", [None])[0]
        sockets.append(socket)
        return socket

    async def async_connect(url, **kwargs):
        return connect(url, **kwargs)

    class AsyncConnect:
        # SDKs lazily subclass this transport; a function fake breaks those imports.
        def __init__(self, url, **kwargs):
            self.url, self.kwargs = url, kwargs

        def __await__(self):
            return async_connect(self.url, **self.kwargs).__await__()

    monkeypatch.setattr(websockets.sync.client, "connect", connect)
    monkeypatch.setattr(websockets.asyncio.client, "connect", AsyncConnect)
    try:
        from openai.lib import _websocket
    except ImportError:
        pass  # Older SDKs import websockets directly.
    else:
        monkeypatch.setattr(_websocket, "_connect_sync", connect, raising=False)
        monkeypatch.setattr(_websocket, "_WebSocketConnect", AsyncConnect, raising=False)
    options = (
        {"websocket_base_url": "wss://example.test/v1?call_id=call-a"}
        if source == "url"
        else {"default_query": {"call_id": "call-a"}}
    )
    client = (openai.AsyncOpenAI if asynchronous else openai.OpenAI)(**options)
    manager = client.realtime.connect(
        model="gpt-realtime",
        extra_query={"call_id": "call-a"} if source == "default_and_query" else {},
        on_reconnecting=lambda event: {"extra_query": {}},
        initial_delay=0,
        max_delay=0,
    )
    conn = await manager.__aenter__() if asynchronous else manager.__enter__()
    try:
        state = conn._dd_realtime_state
        state.on_server_event(_session_created(transcription=False))
        state.on_server_event(_ns(type="response.created", response=_ns(id="old")))
        old = state._responses["old"]
        # Defaults and base-URL merging differ across SDKs; the wire request is authoritative.
        initial_call = sockets[0].call_id
        assert conn._dd_realtime_persistent_session is bool(initial_call)
        scope = _realtime._Iteration(conn)
        token = _realtime._iteration.set(scope)
        try:
            _realtime._receive_failed(conn)
        finally:
            scope.connection = None
            _realtime._iteration.reset(token)
        assert old.finalized is (initial_call is None)
        result = (
            await conn._reconnect(ConnectionClosedError(None, None))
            if asynchronous
            else conn._reconnect(ConnectionClosedError(None, None))
        )
        assert result is True
        accepted = sockets[-1].call_id
        assert conn._dd_realtime_call_id == accepted
        if initial_call is not None and initial_call == accepted:
            assert state._responses["old"] is old and not old.finalized
        else:
            assert old.finalized and "old" not in state._responses
    finally:
        if asynchronous:
            await manager.__aexit__(None, None, None)
        else:
            manager.__exit__(None, None, None)


@pytest.mark.skipif(RealtimeConnection is None, reason="openai realtime API not available")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure", ["handshake", "flush", "swallowed_flush", "unobservable"])
@pytest.mark.asyncio
async def test_realtime_review_call_to_model_preserves_known_queue_delivery(openai, monkeypatch, asynchronous, failure):
    pytest.importorskip("websockets")
    from websockets.exceptions import ConnectionClosedError

    cls = AsyncRealtimeConnection if asynchronous else RealtimeConnection
    if "on_reconnecting" not in inspect.signature(cls).parameters:
        pytest.skip("SDK predates reconnect callbacks")
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost(session_persists=True)
    payloads = [_agent_pcm(20), b"\x02\x00" * 240]
    tasks, attempts = [], []

    class FailedSocket(_FakeWebSocket):
        def send(self, data):
            raise RuntimeError("queue flush failed")

    class FailedAsyncSocket(_FakeAsyncWebSocket):
        async def send(self, data):
            raise RuntimeError("queue flush failed")

    class ReadOnlySocket(_FakeWebSocket):
        def __setattr__(self, name, value):
            if name == "send":
                raise AttributeError("send is read-only")
            super().__setattr__(name, value)

    class ReadOnlyAsyncSocket(_FakeAsyncWebSocket):
        def __setattr__(self, name, value):
            if name == "send":
                raise AttributeError("send is read-only")
            super().__setattr__(name, value)

    async def queue(audio):
        await conn.send({"type": "input_audio_buffer.append", "audio": _b64(audio)})

    def reconnecting(event):
        attempts.append(event.attempt)
        audio = payloads[len(attempts) - 1]
        if asynchronous:
            tasks.append(asyncio.create_task(queue(audio)))
        else:
            conn.send({"type": "input_audio_buffer.append", "audio": _b64(audio)})
        return {"extra_query": {"model": "gpt-realtime"}}

    def make_ws(query, headers):
        if failure == "unobservable":
            return (ReadOnlyAsyncSocket if asynchronous else ReadOnlySocket)([])
        if len(attempts) == 1:
            if failure == "handshake":
                raise RuntimeError("handshake failed")
            return (FailedAsyncSocket if asynchronous else FailedSocket)([])
        return (_FakeAsyncWebSocket if asynchronous else _FakeWebSocket)([])

    async def async_make_ws(query, headers):
        await asyncio.gather(*tasks)
        return make_ws(query, headers)

    conn = cls(
        (_FakeAsyncWebSocket if asynchronous else _FakeWebSocket)([]),
        extra_query={"call_id": "call-a"},
        make_ws=async_make_ws if asynchronous else make_ws,
        on_reconnecting=reconnecting,
        initial_delay=0,
        max_delay=0,
        max_retries=2,
    )
    conn._dd_realtime_state = state
    conn._dd_realtime_call_id = "call-a"
    conn._dd_realtime_persistent_session = True
    if failure == "swallowed_flush":
        # SDK 3.26.1 logs a flush error but still returns success from _reconnect.
        original_flush = conn._flush_send_queue

        def swallow(*args, **kwargs):
            try:
                return original_flush(*args, **kwargs)
            except Exception:
                return None

        async def async_swallow(*args, **kwargs):
            try:
                return await original_flush(*args, **kwargs)
            except Exception:
                return None

        conn._flush_send_queue = async_swallow if asynchronous else swallow
    had_flush_override = "_flush_send_queue" in vars(conn)
    saved_flush = conn._flush_send_queue
    try:
        result = (
            await conn._reconnect(ConnectionClosedError(None, None))
            if asynchronous
            else conn._reconnect(ConnectionClosedError(None, None))
        )
        assert result is True
        if failure == "handshake":
            assert attempts == [1, 2]
        elif failure in ("swallowed_flush", "unobservable"):
            assert attempts == [1]
        else:
            assert attempts in ([1], [1, 2])
        assert ("_flush_send_queue" in vars(conn)) is had_flush_override
        if had_flush_override:
            assert conn._flush_send_queue is saved_flush
        assert "send" not in vars(conn._connection)
        state.on_server_event(_session_created(transcription=False))
        state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
        state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
        state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
        response = integration.responses[0]
        if failure == "handshake":
            assert "input_audio_alignment" not in response["metadata"]
            assert response["input_messages"][0]["audio_parts"] == [
                {"mime_type": "audio/wav", "content": _wav_b64(b"".join(payloads))}
            ]
        else:
            assert response["input_messages"] == [{"role": "user", "content": "[audio]"}]
            assert response["metadata"]["input_audio_alignment"] == "unavailable"
    finally:
        if asynchronous:
            await conn.close()
        else:
            conn.close()


@pytest.mark.parametrize("recovery", ["close", "call", "model", "two_model"])
def test_realtime_review_close_during_generation_creation_keeps_endpoint(monkeypatch, recovery):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    trace = integration.trace
    endpoint = []

    def close_during_trace(operation_id, **kwargs):
        span = trace(operation_id, **kwargs)
        if operation_id == "createRealtimeResponse":
            clock.advance_ms(1000)
            endpoint.append(clock.now)
            if recovery != "close":
                state.on_transport_lost(session_persists=recovery == "call")
                clock.advance_ms(1000)
                if recovery == "two_model":
                    state.on_transport_lost()
                clock.advance_ms(1000)
            state.finish_session()
        return span

    monkeypatch.setattr(integration, "trace", close_during_trace)
    state.on_server_event(_ns(type="response.created", response=_ns(id="late")))
    assert len(integration.responses) == 1
    _assert_ns(integration.responses[0]["span"].finish_ns, endpoint[0])


@pytest.mark.parametrize("clear_source", ["client", "server"])
@pytest.mark.parametrize("append_after_recovery", [False, True])
def test_realtime_recovery_clear_retains_session_clock(monkeypatch, clear_source, append_after_recovery):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost(session_persists=True)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(_agent_pcm(100))})
    if clear_source == "client":
        state.on_client_event({"type": "input_audio_buffer.clear"})
    else:
        state.on_server_event(_ns(type="input_audio_buffer.cleared"))
    audio = b"\x03\x00" * 480
    if not append_after_recovery:
        state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_reconnect_target(session_persists=False, session_is_call=False)
    state.on_server_event(_session_created(transcription=False))
    if append_after_recovery:
        state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=100))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert state._input_buffer_ms == 120
    assert "input_audio_alignment" not in integration.responses[0]["metadata"]
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(audio)}
    ]


def test_realtime_text_only_flush_failure_does_not_poison_fresh_audio(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost()
    state.on_reconnect_attempt(audio_delivery_uncertain=True)
    state.on_reconnect_target(session_persists=False, session_is_call=False)
    state.on_server_event(_session_created(transcription=False))
    audio = _agent_pcm(20)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=0))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert "input_audio_alignment" not in integration.responses[0]["metadata"]
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(audio)}
    ]


@pytest.mark.parametrize("mime,variant", [("audio/pcmu", "ulaw"), ("audio/pcma", "alaw")])
def test_realtime_recovery_freezes_confirmed_input_codec(monkeypatch, mime, variant):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost(session_persists=True)
    audio = bytes(range(160))
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_reconnect_target(session_persists=False, session_is_call=False)
    state.on_server_event(_session_created(input_mime=mime, transcription=False))
    state.on_server_event({"type": "session.updated", "session": {"input_audio_format": "pcm16"}})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(g711_to_pcm16(audio, variant), sample_rate=8000)}
    ]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.asyncio
async def test_recovery_observation_restores_slotted_send(asynchronous, hybrid):
    sent = []

    def send(data):
        sent.append(data)
        return "sent " + data

    async def async_send(data):
        return send(data)

    class SlottedSocket:
        __slots__ = ("send",)

    class HybridSocket(SlottedSocket):
        __slots__ = ("__dict__",)

    socket = (HybridSocket if hybrid else SlottedSocket)()
    socket.send = async_send if asynchronous else send
    original = socket.send
    conn = _ns(_connection=socket)
    with _realtime._observe_recovery_send(conn, asynchronous=asynchronous) as observed:
        assert observed
        result = await socket.send("queued") if asynchronous else socket.send("queued")
        assert result == "sent queued"
    assert socket.send is original
    result = await socket.send("application") if asynchronous else socket.send("application")
    assert result == "sent application" and sent == ["queued", "application"]


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("when", ["during", "after"])
@pytest.mark.parametrize("failure", ["error", "cancel"])
@pytest.mark.asyncio
async def test_recovery_observation_ignores_application_sends(inherited, when, failure):
    flush_started, release_flush, app_started, release_app = (asyncio.Event() for _ in range(4))
    notices, spawned = [], []

    class Socket:
        async def send(self, data):
            if data == "queued":
                if inherited:
                    spawned.append(asyncio.create_task(self.send("application")))
                flush_started.set()
                await release_flush.wait()
            else:
                app_started.set()
                await release_app.wait()
                raise RuntimeError("application send failed")

    socket = Socket()
    state = _ns(
        on_transport_lost=lambda **kwargs: notices.append(("lost", kwargs)),
        on_reconnect_attempt=lambda **kwargs: notices.append(("attempt", kwargs)),
    )
    conn = _ns(_connection=socket, _dd_realtime_state=state, _dd_realtime_call_id="call-a")

    async def flush():
        with _realtime._observe_recovery_send(conn, asynchronous=True):
            await socket.send("queued")

    flushing = asyncio.create_task(flush())
    application = None
    try:
        await asyncio.wait_for(flush_started.wait(), 2)
        application = spawned[0] if inherited else asyncio.create_task(socket.send("application"))
        await asyncio.wait_for(app_started.wait(), 2)
        if when == "after":
            release_flush.set()
            await asyncio.wait_for(flushing, 2)
        if failure == "cancel":
            application.cancel()
            expected = asyncio.CancelledError
        else:
            release_app.set()
            expected = RuntimeError
        with pytest.raises(expected):
            await application
        release_flush.set()
        await asyncio.wait_for(flushing, 2)
        assert not notices
    finally:
        release_flush.set()
        release_app.set()
        await asyncio.gather(flushing, *([application] if application is not None else spawned), return_exceptions=True)


@pytest.mark.parametrize("shape", ["flat", "nested"])
@pytest.mark.parametrize("mime,variant", [("audio/pcmu", "ulaw"), ("audio/pcma", "alaw")])
@pytest.mark.parametrize("standalone", [False, True])
def test_recovery_queued_audio_uses_selected_codec(monkeypatch, shape, mime, variant, standalone):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost(session_persists=True)
    config = (
        {"input_audio_format": "g711_" + variant}
        if shape == "flat"
        else {"audio": {"input": {"format": {"type": mime}}}}
    )
    state.on_client_event({"type": "session.update", "session": config})
    audio = bytes(range(200)) * 4  # 100ms of G.711
    if standalone:
        state.on_client_event(
            {
                "type": "conversation.item.create",
                "item": {"role": "user", "content": [{"type": "input_audio", "audio": _b64(audio)}]},
            }
        )
    else:
        state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_reconnect_target(session_persists=False, session_is_call=False)
    state.on_server_event(_session_created(transcription=False))  # Default PCM precedes queued update ack.
    state.on_server_event({"type": "session.updated", "session": config})
    if not standalone:
        state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=0))
        state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert state._input_buffer_ms == (0 if standalone else 100)
    assert integration.responses[0]["metadata"]["input_audio_format"] == mime
    assert integration.responses[0]["input_messages"][0]["audio_parts"] == [
        {"mime_type": "audio/wav", "content": _wav_b64(g711_to_pcm16(audio, variant), sample_rate=8000)}
    ]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_recovery_restores_slotted_flush_handler(asynchronous):
    class Connection:
        __slots__ = ("_flush_send_queue", "__dict__")

    conn = Connection()
    sent = []
    conn._connection = _ns(send=lambda data: sent.append(data))
    if asynchronous:

        async def send(data):
            sent.append(data)

        conn._connection.send = send

    def flush():
        conn._connection.send("queued")

    async def async_flush():
        await conn._connection.send("queued")

    def reconnect():
        conn._flush_send_queue()
        return True

    async def async_reconnect():
        await conn._flush_send_queue()
        return True

    conn._flush_send_queue = async_flush if asynchronous else flush
    original = conn._flush_send_queue

    def callback(event):
        return None

    conn._on_reconnecting = callback
    conn._dd_realtime_state = object()
    conn._extra_query = {"call_id": "call-a"}
    result = (
        await _realtime.patched_async_reconnect(async_reconnect, conn, (), {})
        if asynchronous
        else _realtime.patched_reconnect(reconnect, conn, (), {})
    )
    assert result is True and sent == ["queued"]
    assert conn._flush_send_queue is original and conn._on_reconnecting is callback


def test_recovery_observation_ignores_inherited_thread_context():
    notices, errors = [], []
    done = original_Event()

    def send(data):
        if data == "application":
            raise RuntimeError("application send failed")

    conn = _ns(
        _connection=_ns(send=send),
        _dd_realtime_call_id="call-a",
        _dd_realtime_state=_ns(on_transport_lost=lambda **kwargs: notices.append(kwargs)),
    )
    with _realtime._observe_recovery_send(conn):
        context = copy_context()

        def application():
            try:
                context.run(conn._connection.send, "application")
            except RuntimeError as exc:
                errors.append(str(exc))
            finally:
                done.set()

        worker = Thread(target=application)
        worker.start()
        try:
            assert done.wait(2)
        finally:
            worker.join(2)
    assert errors == ["application send failed"] and not notices


def test_recovery_mixed_queue_codecs_omit_ambiguous_recording(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost(session_persists=True)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(_agent_pcm(20))})
    state.on_client_event({"type": "session.update", "session": {"input_audio_format": "g711_ulaw"}})
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(bytes(range(160)))})
    state.on_reconnect_target(session_persists=False, session_is_call=False)
    state.on_server_event(_session_created(transcription=False))
    state.on_server_event(_ns(type="input_audio_buffer.speech_started", audio_start_ms=0))
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert integration.responses[0]["metadata"]["input_audio_alignment"] == "unavailable"
    assert "audio_parts" not in integration.responses[0]["input_messages"][0]


@pytest.mark.parametrize("cause", ["failed_delivery", "mixed_format"])
def test_recovery_same_call_keeps_cleared_audio_uncertainty(monkeypatch, cause):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    state.on_server_event(_session_created(transcription=False))
    state.on_transport_lost(session_persists=True)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(_agent_pcm(20))})
    if cause == "failed_delivery":
        state.on_reconnect_attempt(audio_delivery_uncertain=True)
    else:
        state.on_client_event({"type": "session.update", "session": {"input_audio_format": "g711_ulaw"}})
    state.on_client_event({"type": "input_audio_buffer.clear"})
    state.on_reconnect_target(session_persists=True, session_is_call=True)
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(_agent_pcm(20))})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    assert integration.responses[0]["metadata"]["input_audio_alignment"] == "unavailable"
    assert "audio_parts" not in integration.responses[0]["input_messages"][0]


@pytest.mark.parametrize("codec", ["pcm16", "g711_ulaw", "g711_alaw"])
@pytest.mark.parametrize("same_call", [False, True])
def test_recovery_noop_codec_update_preserves_same_call_recording(monkeypatch, codec, same_call):
    clock = _Clock()
    monkeypatch.setattr(openai_realtime.time, "time_ns", clock)
    integration, state = _new_state()
    config = {"input_audio_format": codec}
    state.on_server_event({"type": "session.created", "session": config})
    state.on_transport_lost(session_persists=True)
    audio = _agent_pcm(20) if codec == "pcm16" else bytes(range(160))
    state.on_client_event({"type": "input_audio_buffer.append", "audio": _b64(audio)})
    state.on_client_event({"type": "session.update", "session": config})
    state.on_reconnect_target(session_persists=same_call, session_is_call=same_call)
    if not same_call:
        state.on_server_event(_session_created(transcription=False))
        state.on_server_event({"type": "session.updated", "session": config})
    state.on_server_event(_ns(type="input_audio_buffer.committed", item_id="input"))
    state.on_server_event(_ns(type="response.created", response=_ns(id="reply")))
    state.on_server_event(_ns(type="response.done", response=_ns(id="reply", status="completed")))
    response = integration.responses[0]
    if same_call:
        assert "input_audio_alignment" not in response["metadata"]
        pcm = audio if codec == "pcm16" else g711_to_pcm16(audio, codec.removeprefix("g711_"))
        assert response["input_messages"][0]["audio_parts"] == [
            {"mime_type": "audio/wav", "content": _wav_b64(pcm, sample_rate=24000 if codec == "pcm16" else 8000)}
        ]
        assert state._input_buffer_ms == 20
    else:
        assert response["metadata"]["input_audio_alignment"] == "unavailable"
        assert "audio_parts" not in response["input_messages"][0]
