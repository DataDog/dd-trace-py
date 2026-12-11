"""Contract fixtures for the explicit Live segmentation prototype."""

import base64
import io
import json
import math
from pathlib import Path
import struct
import wave

import pytest

from ddtrace.llmobs._integrations.openai_live import BYTES_PER_MS
from ddtrace.llmobs._integrations.openai_live import RATE
from ddtrace.llmobs._integrations.openai_live import LiveSegmenter


def audio(duration=100, sample=1000):
    return base64.b64encode(struct.pack("<h", sample) * (RATE * duration // 1000)).decode()


def test_live_fixture_matches_realtime_shape():
    fixture = json.loads((Path(__file__).parent / "live_fixtures/overlap.json").read_text())
    state = LiveSegmenter()
    turns = []
    for event in fixture["events"]:
        if "audio" in event:
            pcm = b"".join(
                struct.pack("<h", int(4000 * math.sin(2 * math.pi * event["hz"] * i / RATE)))
                for i in range(RATE * event["duration_ms"] // 1000)
            )
            state.audio(event["audio"], base64.b64encode(pcm).decode(), event["start_ms"])
        elif "transcript" in event:
            state.transcript(event["transcript"], event["text"], event["start_ms"], event["end_ms"])
        else:
            turns.extend(state.advance(event["advance_ms"]))
    assert len(turns) == 2
    assert turns[0].text["user"] == ["Hi there."]
    for turn, expected in zip(turns, fixture["expected"]):
        trace = turn.fixture("session-test", 1_000_000_000)
        spans = {span["name"]: span for span in trace["spans"]}
        assert set(spans) == {"gpt live audio turn", "OpenAI.createLiveResponse", "user speech", "agent speech"}
        root = spans["gpt live audio turn"]
        assert root["parent_id"] is None
        assert root["start_ms"] == expected["start_ms"]
        assert root["end_ms"] == expected["end_ms"]
        for span in trace["spans"][1:]:
            assert span["parent_id"] == root["id"]
            assert span["session_id"] == "session-test"
            assert span["duration"] > 0
        llm = spans["OpenAI.createLiveResponse"]
        for role, key, marker in (
            ("user", "input_messages", "user speech"),
            ("assistant", "output_messages", "agent speech"),
        ):
            message = llm[key][0]
            assert message["role"] == role
            part = message["audio_parts"][0]
            assert part["mime_type"] == "audio/wav"
            with wave.open(io.BytesIO(base64.b64decode(part["content"]))) as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
                assert wav.getnframes() == (expected[role][1] - expected[role][0]) * 24
            assert [spans[marker]["start_ms"], spans[marker]["end_ms"]] == expected[role]


def test_live_silence_does_not_extend_user_marker_or_clip():
    state = LiveSegmenter()
    state.audio("user", audio(), 100)
    state.audio("user", audio(500, 0), 200)
    turn = state.advance(4000)[0]
    assert turn.end_ms == 200
    trace = turn.fixture("s", 0)
    phase = next(span for span in trace["spans"] if span["name"] == "user speech")
    assert (phase["start_ms"], phase["end_ms"]) == (100, 200)


def test_live_timestamp_gaps_are_retained_in_wav():
    state = LiveSegmenter()
    state.audio("assistant", audio(), 100)
    state.audio("assistant", audio(), 400)
    turn = state.advance(4000)[0]
    raw = turn.audio["assistant"].data
    assert raw[100 * BYTES_PER_MS : 300 * BYTES_PER_MS] == bytes(200 * BYTES_PER_MS)
    assert len(raw) == 400 * BYTES_PER_MS


def test_live_budget_omits_audio_without_losing_markers():
    state = LiveSegmenter(audio_limit=100)
    state.audio("user", audio(), 100)
    state.audio("assistant", audio(), 300)
    trace = state.advance(4000)[0].fixture("s", 0)
    assert len(trace["spans"]) == 4
    llm = trace["spans"][1]
    assert llm["input_messages"][0]["content"] == "[audio]"
    assert llm["output_messages"][0]["content"] == "[audio]"


def test_live_no_transcript_timeout_or_backend_completion_closes_speech():
    state = LiveSegmenter()
    state.audio("assistant", audio(), 0)
    assert state.advance(1000) == []
    state.audio("assistant", audio(), 1000)
    assert state.advance(2000) == []
    assert state.current is not None
    assert state.advance(4400)[0].end_ms == 1100


def test_live_close_is_partial_and_idempotent():
    state = LiveSegmenter()
    state.audio("assistant", audio(), 0)
    turns = state.advance(50, close=True)
    assert turns[0].partial
    assert turns[0].close_reason == "session_close"
    assert state.advance(1000, close=True) == []
    state.audio("user", audio(), 100)
    assert state.current is None


def test_live_duration_limit_and_late_transcripts_are_bounded():
    state = LiveSegmenter(max_turn_ms=500, quiet_ms=5000)
    state.audio("user", audio(), 0)
    state.advance(600)
    assert state.pending[0].partial
    assert state.pending[0].close_reason == "duration_limit"
    state.advance(8000)
    state.transcript("user", "late", 0, 100)
    assert state.late_transcripts == 1
    assert state.pending == []


@pytest.mark.parametrize("encoded", ["bad!", audio(100) + "A", "AA==", "A" * 64004])
def test_live_invalid_audio_does_not_create_turn(encoded):
    state = LiveSegmenter()
    with pytest.raises(ValueError):
        state.audio("user", encoded, 0)
    assert state.current is None


def test_live_silent_session_has_no_fabricated_turns():
    state = LiveSegmenter()
    state.audio("user", audio(500, 0), 0)
    assert state.advance(10000, close=True) == []


def test_live_continuous_silent_output_does_not_hold_turn_open():
    state = LiveSegmenter()
    state.audio("assistant", audio(), 100)
    for start in range(200, 3200, 100):
        state.audio("assistant", audio(100, 0), start)
    turn = state.advance(4000)[0]
    trace = turn.fixture("s", 0)
    phase = next(span for span in trace["spans"] if span["name"] == "agent speech")
    assert (phase["start_ms"], phase["end_ms"]) == (100, 200)
    assert len(turn.audio["assistant"].data) == 100 * BYTES_PER_MS


def test_live_transcript_can_arrive_before_audio():
    state = LiveSegmenter()
    state.transcript("assistant", "Hello", 100, 200)
    state.audio("assistant", audio(), 100)
    assert state.advance(4000)[0].text["assistant"] == ["Hello"]


def test_live_complete_non_overlapping_turn_opts_out_of_ttfa_without_losing_audio():
    state = LiveSegmenter()
    state.audio("user", audio(), 0)
    state.audio("assistant", audio(), 300)
    turn = state.advance(4000)[0]
    assert not turn.partial
    assert turn.continuation_of is None
    trace = turn.fixture("s", 0)
    assert trace["metadata"]["ttfa_eligible"] is False
    spans = {span["name"]: span for span in trace["spans"]}
    assert spans["user speech"]["end_ms"] < spans["agent speech"]["start_ms"]
    llm = spans["OpenAI.createLiveResponse"]
    assert llm["input_messages"][0]["audio_parts"]
    assert llm["output_messages"][0]["audio_parts"]


def wav_bytes(message):
    with wave.open(io.BytesIO(base64.b64decode(message["audio_parts"][0]["content"]))) as wav:
        return wav.readframes(wav.getnframes())


def test_live_long_answer_preserves_earlier_user_speech_and_text():
    """Match the missing clip: 6.3 s of input followed by a long answer in a 20 s window."""
    state = LiveSegmenter()
    speech, silence, answer = audio(), audio(sample=0), audio(sample=2000)
    turns = []
    for start in range(0, 20100, 100):
        state.audio("user", speech if start < 6300 else silence, start)
        if start == 6200:
            state.transcript("user", "Tell me about that dog breed.", 0, 6300)
        if start >= 7400:
            state.audio("assistant", answer, start)
        turns.extend(state.advance(start))
    turns.extend(state.advance(24000, close=True))
    assert len(turns) == 1
    turn = turns[0]
    assert turn.close_reason == "duration_limit"
    assert len(turn.audio["user"].quiet) <= 200 * BYTES_PER_MS
    assert sum(len(part.data) for part in turn.audio.values()) <= state.audio_limit
    trace = turn.fixture("regression-session", 0)
    llm = trace["spans"][1]
    assert llm["input_messages"][0]["content"] == "Tell me about that dog breed."
    assert wav_bytes(llm["input_messages"][0]) == base64.b64decode(speech) * 63
    assert wav_bytes(llm["output_messages"][0]) == base64.b64decode(answer) * 127
    for marker, message in (("user speech", llm["input_messages"][0]), ("agent speech", llm["output_messages"][0])):
        phase = next(span for span in trace["spans"] if span["name"] == marker)
        assert len(wav_bytes(message)) == (phase["end_ms"] - phase["start_ms"]) * BYTES_PER_MS
    assert "audio_omitted_reasons" not in trace["metadata"]
    assert trace["metadata"]["ttfa_eligible"] is False


def test_live_short_quiet_gap_retains_exact_low_energy_samples():
    state = LiveSegmenter(quiet_ms=5000)
    frames = [audio(sample=1000), audio(sample=100), audio(sample=200), audio(sample=1500)]
    for index, frame in enumerate(frames):
        state.audio("user", frame, index * 100)
    turn = state.advance(10000)[0]
    message = turn.fixture("s", 0)["spans"][1]["input_messages"][0]
    assert wav_bytes(message) == b"".join(base64.b64decode(frame) for frame in frames)
    assert turn.audio["user"].inserted_silence_ms == 0


def test_live_long_quiet_gap_is_bounded_and_preserves_timeline():
    state = LiveSegmenter(quiet_ms=5000)
    state.audio("user", audio(), 0)
    for start in range(100, 3100, 100):
        state.audio("user", audio(sample=50), start)
        assert len(state.current.audio["user"].data) == 100 * BYTES_PER_MS
        assert len(state.current.audio["user"].quiet) <= 200 * BYTES_PER_MS
    state.audio("user", audio(sample=2000), 3100)
    turn = state.advance(11000)[0]
    trace = turn.fixture("s", 0)
    raw = wav_bytes(trace["spans"][1]["input_messages"][0])
    assert len(raw) == 3200 * BYTES_PER_MS
    assert raw[100 * BYTES_PER_MS : 2900 * BYTES_PER_MS] == bytes(2800 * BYTES_PER_MS)
    assert raw[2900 * BYTES_PER_MS : 3100 * BYTES_PER_MS] == base64.b64decode(audio(sample=50)) * 2
    assert trace["metadata"]["inserted_silence_ms"] == {"user": 2800}


def test_live_size_splits_preserve_every_sample_once_and_keep_event_budget():
    state = LiveSegmenter(audio_limit=48000, quiet_ms=1000, grace_ms=300)
    expected = {"user": bytearray(), "assistant": bytearray()}
    turns = []
    for start in range(0, 30000, 100):
        for role in ("user", "assistant"):
            frame = audio(sample=(1000 if role == "user" else 2000) + start // 100)
            expected[role].extend(base64.b64decode(frame))
            state.audio(role, frame, start)
        turns.extend(state.advance(start))
    turns.extend(state.advance(40000, close=True))
    assert len(turns) > 1
    actual = {"user": bytearray(), "assistant": bytearray()}
    last_end = {"user": 0, "assistant": 0}
    for turn in turns:
        assert sum(len(part.data) for part in turn.audio.values()) <= state.audio_limit
        trace = turn.fixture("long-session", 0)
        assert len(json.dumps(trace).encode()) < 5_000_000
        for role, key, marker in (
            ("user", "input_messages", "user speech"),
            ("assistant", "output_messages", "agent speech"),
        ):
            messages = trace["spans"][1][key]
            if not messages:
                continue
            raw = wav_bytes(messages[0])
            phase = next(span for span in trace["spans"] if span["name"] == marker)
            assert phase["start_ms"] == last_end[role]
            assert len(raw) == (phase["end_ms"] - phase["start_ms"]) * BYTES_PER_MS
            last_end[role] = phase["end_ms"]
            actual[role].extend(raw)
        assert "audio_omitted_reasons" not in trace["metadata"]
    assert actual == expected
    assert all(turn.close_reason == "audio_size_limit" for turn in turns[:-1])
    assert all(turn.continuation_of is not None for turn in turns[1:])
    assert last_end == {"user": 30000, "assistant": 30000}


def test_live_unattachable_audio_has_explicit_omission_reason():
    state = LiveSegmenter(audio_limit=100)
    state.audio("user", audio(), 0)
    trace = state.advance(4000)[0].fixture("s", 0)
    assert trace["metadata"]["audio_omitted_reasons"] == {"user": "retention_budget_exceeded"}


def test_live_inline_budget_omission_keeps_text_and_speech_marker():
    state = LiveSegmenter()
    state.audio("user", audio(), 0)
    state.transcript("user", "Keep this transcript", 0, 100)
    trace = state.advance(4000)[0].fixture("s", 0, budget=100)
    assert trace["spans"][1]["input_messages"][0] == {"role": "user", "content": "Keep this transcript"}
    assert trace["metadata"]["audio_omitted_reasons"] == {"user": "event_budget_exceeded"}
    assert any(span["name"] == "user speech" for span in trace["spans"])


def test_live_duration_continuations_preserve_samples_and_transcript_once():
    state = LiveSegmenter()
    turns = []
    expected = bytearray()
    for start in range(0, 45000, 100):
        frame = audio(sample=1000 + start // 100)
        expected.extend(base64.b64decode(frame))
        state.audio("assistant", frame, start)
        if start == 21000:
            # This fragment straddles a forced boundary while the first window is
            # still retained. Keep it on one owner; audio itself has exact cuts.
            state.transcript("assistant", "A continuous answer", 19500, 20500)
        turns.extend(state.advance(start))
    turns.extend(state.advance(50000, close=True))
    assert len(turns) == 3
    assert [turn.continuation_of for turn in turns] == [None, 1, 2]
    actual = bytearray()
    previous_end = 0
    texts = []
    for turn in turns:
        trace = turn.fixture("same-session", 0)
        message = trace["spans"][1]["output_messages"][0]
        phase = next(span for span in trace["spans"] if span["name"] == "agent speech")
        assert phase["start_ms"] == previous_end
        previous_end = phase["end_ms"]
        raw = wav_bytes(message)
        assert len(raw) == (phase["end_ms"] - phase["start_ms"]) * BYTES_PER_MS
        actual.extend(raw)
        texts.append(message["content"])
        assert trace["metadata"]["ttfa_eligible"] is False
        assert len(json.dumps(trace).encode()) < 5_000_000
    assert previous_end == 45000
    assert actual == expected
    assert "".join(texts) == "A continuous answer"


def test_live_early_caption_follows_its_audio_into_size_continuation():
    state = LiveSegmenter()
    frame = audio()
    for start in range(0, 15500, 100):
        state.audio("user", frame, start)
        state.audio("assistant", frame, start)
    state.audio("user", frame, 15500)
    state.audio("user", frame, 15600)
    state.transcript("assistant", "Next frame", 15500, 15600)
    state.audio("assistant", frame, 15500)

    first, second = state.advance(16000, close=True)
    assert first.text["assistant"] == []
    assert second.text["assistant"] == ["Next frame"]
    assert second.audio["assistant"].speech_start_ms == 15500
    assert second.continuation_of == first.index


def test_live_text_without_its_audio_falls_back_at_emission_in_order():
    state = LiveSegmenter()
    state.audio("user", audio(1000), 0)
    state.transcript("assistant", "Early ", 0, 100)
    state.audio("assistant", audio(), 900)
    state.transcript("assistant", "later", 900, 1000)
    # The early caption is older than the grace period, but its fallback window
    # is still retained and must keep the caption until emission.
    assert state.advance(3400) == []

    turn = state.advance(4200)[0]
    assert turn.text["assistant"] == ["Early ", "later"]
    assert state.late_transcripts == 0


def test_live_caption_with_audio_can_be_assigned_when_pending_queue_is_full():
    state = LiveSegmenter()
    state.audio("user", audio(), 0)
    for _ in range(129):
        state.transcript("assistant", "a", 0, 100)
    state.transcript("user", "Known owner", 0, 100)

    turn = state.advance(4000)[0]
    assert turn.text["user"] == ["Known owner"]
    assert turn.text["assistant"] == ["a"] * 128
    assert state.late_transcripts == 1


def test_live_size_continuation_text_uses_its_roles_audio():
    state = LiveSegmenter()
    for start in range(0, 15500, 100):
        state.audio("user", audio(), start)
        state.audio("assistant", audio(), start)
    state.audio("assistant", audio(), 15500)
    state.audio("assistant", audio(), 15600)
    state.audio("user", audio(), 15500)
    state.transcript("user", "New question", 15500, 15600)

    first, second = state.advance(20000, close=True)
    assert first.audio["user"].speech_end_ms == 15500
    assert first.text["user"] == []
    assert second.audio["user"].speech_start_ms == 15500
    assert second.text["user"] == ["New question"]
    assert wav_bytes(second.fixture("s", 0)["spans"][1]["input_messages"][0]) == base64.b64decode(audio())


def test_live_retained_role_text_survives_another_roles_emitted_watermark():
    state = LiveSegmenter()
    for start in range(0, 22000, 100):
        state.audio("assistant", audio(), start)
    assert state.advance(20000) == []
    for start in range(20000, 25400, 100):
        state.audio("user", audio(), start)
    state.transcript("user", "Early", 20000, 21500)
    first = state.advance(25200)
    assert len(first) == 1
    assert first[0].end_ms == 22000
    assert first[0].text["user"] == []

    state.transcript("user", " fragment", 21000, 21500)
    state.transcript("assistant", "Expired old answer", 21000, 21500)
    second = state.advance(26000, close=True)
    assert len(second) == 1
    assert second[0].text["user"] == ["Early", " fragment"]
    assert second[0].text["assistant"] == []
    assert state.late_transcripts == 1


def test_live_straddling_transcript_prefers_largest_role_overlap_then_latest_turn():
    state = LiveSegmenter(max_turn_ms=100)
    state.audio("user", audio(), 0)
    assert state.advance(100) == []
    state.audio("user", audio(), 100)
    state.transcript("user", "Boundary", 50, 150)
    first, second = state.advance(300, close=True)
    assert first.text["user"] == []
    assert second.text["user"] == ["Boundary"]


@pytest.mark.parametrize("advance_during_pause", [False, True])
@pytest.mark.parametrize("resumed_ms,continuation", [(1699, 1), (1700, None), (10000, None)])
def test_live_duration_continuation_expires_with_audio_inactivity(advance_during_pause, resumed_ms, continuation):
    state = LiveSegmenter(max_turn_ms=500)
    state.audio("assistant", audio(500), 0)
    assert state.advance(500) == []
    if advance_during_pause:
        for position in range(500, resumed_ms, 100):
            state.audio("user", audio(100, 0), position)
            state.advance(position)
    state.audio("user", audio(), resumed_ms)
    assert state.current is not None
    assert state.current.continuation_of == continuation
    assert state.current.start_ms == resumed_ms
