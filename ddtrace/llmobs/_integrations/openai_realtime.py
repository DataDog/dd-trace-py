"""Instrumentation for the OpenAI Realtime API (bidirectional WebSocket event stream).

The Realtime API is not request/response, so it can't reuse the streaming path. Instead we wrap
the connection's send/parse_event/close methods (all typed sub-resource sends funnel through
RealtimeConnection.send, and recv/iteration/recv_bytes() all funnel through parse_event) and feed
each observed event into a _RealtimeState machine.

Each conversation turn becomes its own trace rooted at a workflow "realtime audio turn" span, with child spans that
separate the phases by owner: a "user speech" workflow span (the human speaking window), an llm span
for the model's work (generation - started at the end of user speech and finished at response.done,
carrying the user/assistant transcripts, audio, and token usage), an "agent speech" workflow span
(the human hearing window). Any tool calls the model makes are captured on the llm span. Splitting
the phases keeps span duration meaningful: the llm span measures model latency, not the time the
human spent talking, and time-to-first-agent-audio falls out of the span boundaries. The user-speech
window is anchored on the VAD speech-onset event rather than on the first audio the client appended,
since a server-VAD client streams the microphone continuously and the buffer is therefore open from
the moment the previous turn was committed; the pre-speech lead-in is trimmed off the captured audio
to match (see `_on_speech_started`). Every span is annotated with a per-connection session_id so
the UI groups all of a connection's turns into one conversation; there is no parent "session" span
across turns, which keeps each trace one turn small (no accumulation toward the per-event size
budget) and renders cleanly. (If the caller wraps the connection in their own LLMObs context, the
turn roots naturally nest under it.)

Barge-in cuts the agent off mid-sentence, and over a WebSocket the client owns playback, so audio we
already received may never be heard. When the client reports how far it got
(conversation.item.truncate), the agent segment and its speech window are capped at that prefix.
Every finished audio turn stays amendable through estimated playback, including the first response.
The agent-speech phase starts at first audio receipt, not at a measured speaker onset. Client
buffering and device latency can place actual playback later; that variable offset remains unknown.

The llm span still ends at response.done, when generation completes. Submission can wait for
playback or asynchronous input transcription; a new response and connection cleanup flush any
remaining hold. Stored transcripts remain the provider's generated text, since no word-level
playback boundaries are available.

Realtime audio is raw PCM16 (24kHz mono) by default, which the UI can't render directly, so we wrap
it in a WAV container (lossless, just a header) and emit a playable audio/wav audio_part alongside
the transcript. G.711 telephony audio (audio/pcmu, audio/pcma - used for phone-call integrations)
is decoded to PCM16 and likewise WAV-wrapped. Audio over the per-span-event size budget is dropped
(transcript kept); any other unsupported format falls back to an [audio] marker.

Known limitations (deferred by design):
- Out-of-band responses created with an inline response.create.response.input are not paired with
  that explicit input; their input message reflects the pending conversation turn instead.
- A single pending-input turn is tracked, so multiple committed items or overlapping/parallel
  responses may be collapsed or paired by arrival order. The Realtime API serializes turns in
  normal use.
"""

import base64
import time
from types import SimpleNamespace
from typing import Any
from typing import Optional

from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import uuid4
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.internal.utils.formats import safe_load_json
from ddtrace.llmobs._constants import AUDIO_FALLBACK_MARKER
from ddtrace.llmobs._constants import CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._integrations.audio_utils import G711_SAMPLE_RATE
from ddtrace.llmobs._integrations.audio_utils import LLMOBS_AUDIO_INLINE_MAX_BYTES
from ddtrace.llmobs._integrations.audio_utils import concat_base64_audio
from ddtrace.llmobs._integrations.audio_utils import format_audio_part_with_guard
from ddtrace.llmobs._integrations.audio_utils import g711_to_pcm16
from ddtrace.llmobs._integrations.audio_utils import g711_variant
from ddtrace.llmobs._integrations.audio_utils import is_pcm16_audio_mime
from ddtrace.llmobs._integrations.audio_utils import pcm16_to_wav
from ddtrace.llmobs._integrations.audio_utils import realtime_audio_format_to_mime
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import ToolCall
from ddtrace.llmobs.types import ToolResult


log = get_logger(__name__)


def _event_type(event: Any) -> str:
    return str(_get_attr(event, "type", "") or "")


def _normalize_response_event_type(event_type: str) -> str:
    """Collapse SDK naming drift so `response.output_audio.*`/`response.output_text.*` match
    their older `response.audio.*`/`response.text.*` equivalents.
    """
    return (
        event_type.replace(".output_audio_transcript", ".audio_transcript")
        .replace(".output_audio", ".audio")
        .replace(".output_text", ".text")
    )


# Cap how much audio we buffer per side of a turn. Beyond this the size guard would drop it anyway
# (it exceeds the per-span-event budget once encoded), so we stop storing to avoid holding megabytes
# of audio in memory only to discard it at finalize.
_AUDIO_ACCUM_MAX_BYTES = LLMOBS_AUDIO_INLINE_MAX_BYTES


class _AudioAccumulator:
    """Collects base64 audio chunks with a running decoded-byte cap.

    `present` records that audio was seen at all (so a turn can still surface an `[audio]` marker
    even when the bytes were dropped), and `oversize` marks that the cap was hit.
    """

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.present: bool = False
        self.oversize: bool = False
        self._bytes: int = 0
        # Decoded byte length of each buffered chunk, parallel to `chunks`, so a leading run of
        # them can be identified by byte offset and trimmed (see `trim_leading`).
        self._chunk_bytes: list[int] = []
        # Wall-clock (unix ns) when the first chunk of this segment was observed. Anchors the segment
        # on the shared session timeline for full-conversation playback. Set even when bytes are later
        # dropped (oversize), since `present` still surfaces a marker.
        self.start_ns: Optional[int] = None
        # Total decoded bytes seen for this segment, never capped, used only to derive playback
        # duration (the speaking window) even when the byte cap dropped the buffered chunks.
        self.total_decoded_bytes: int = 0
        # The audio format in effect when this segment's first chunk arrived. Snapshotted per segment
        # because the session's format is mutable - `session.update` can change it mid-connection -
        # while a turn is finalized later (held for a transcript or for playback). Reading the
        # session's current format at that point would time and WAV-wrap this segment's bytes at
        # another format's rate: PCM16 read as G.711 overstates the window six-fold.
        self.mime: str = ""
        self.rate: int = 0

    def append(self, b64: str, mime: str = "", rate: int = 0) -> None:
        if not b64:
            return
        if self.start_ns is None:
            self.start_ns = time.time_ns()
            self.mime = mime
            self.rate = rate
        self.present = True
        decoded = _decoded_b64_len(b64)
        self.total_decoded_bytes += decoded
        if self.oversize:
            return
        self._bytes += decoded
        if self._bytes > _AUDIO_ACCUM_MAX_BYTES:
            self.oversize = True
            self.chunks = []  # free what we had; the guard would drop the whole thing anyway
            self._chunk_bytes = []
            return
        self.chunks.append(b64)
        self._chunk_bytes.append(decoded)

    def trim_leading(self, decoded_bytes: int) -> None:
        """Drop exactly decoded_bytes from the front; callers align the offset to samples."""
        if decoded_bytes <= 0:
            return
        if decoded_bytes >= self.total_decoded_bytes:
            # Everything seen so far precedes the onset, so the segment starts empty: reset outright,
            # byte cap included. Otherwise a long silent lead-in (the buffer stays open across the
            # whole previous agent response) could spend the cap before the speech even starts and
            # leave the turn with nothing but an `[audio]` marker.
            self.clear()
            return
        dropped = 0
        count = 0
        for size in self._chunk_bytes:
            if dropped + size > decoded_bytes:
                break
            dropped += size
            count += 1
        if count:
            del self.chunks[:count]
            del self._chunk_bytes[:count]
        remainder = decoded_bytes - dropped
        if remainder and self.chunks:
            raw = base64.b64decode(self.chunks[0])[remainder:]
            self.chunks[0] = base64.b64encode(raw).decode("ascii")
            self._chunk_bytes[0] = len(raw)
        # Re-derive the cap from what actually survived, which also reopens a segment the lead-in had
        # closed. On a continuously-streaming client the lead-in is what spends the cap (the buffer
        # stays open across the whole previous agent response), and `append` drops `_chunk_bytes`
        # when it trips - so the loop above finds nothing to subtract and, without this, the cap the
        # trimmed-away audio filled would go on rejecting the user's actual speech for the rest of the
        # turn. That is the outcome trimming exists to prevent, not to cause.
        self._bytes = sum(self._chunk_bytes)
        self.oversize = self._bytes > _AUDIO_ACCUM_MAX_BYTES
        # `total_decoded_bytes` measures the playback window rather than what we kept, so it sheds
        # the whole lead-in (not just the whole chunks), including when the byte cap already dropped
        # the chunks themselves.
        self.total_decoded_bytes = max(0, self.total_decoded_bytes - decoded_bytes)

    def cap_to(self, decoded_bytes: int) -> None:
        """Shrink this segment to its first `decoded_bytes`, dropping whole trailing chunks.

        The mirror of `trim_leading`, for audio that was delivered but never heard: when the
        listener cuts the agent off, everything past that point is generated-but-unplayed. Absolute
        and shrink-only, so a truncation and its server acknowledgement apply once between them.
        """
        if decoded_bytes >= self.total_decoded_bytes:
            return
        if decoded_bytes <= 0:
            # Nothing was heard at all; the segment is empty rather than zero-length-but-present.
            self.clear()
            return
        kept = 0
        chunks: list[str] = []
        sizes: list[int] = []
        for chunk, size in zip(self.chunks, self._chunk_bytes):
            if kept + size <= decoded_bytes:
                chunks.append(chunk)
                sizes.append(size)
                kept += size
                continue
            # The cut lands inside this chunk. Unlike `trim_leading` - where whole-chunk granularity
            # only costs a little extra lead-in - stopping short here would drop heard audio, and a
            # response delivered as one big delta would lose all of it, so split the chunk exactly.
            partial, partial_size = _slice_b64(chunk, decoded_bytes - kept)
            if partial_size:
                chunks.append(partial)
                sizes.append(partial_size)
                kept += partial_size
            break
        self.chunks = chunks
        self._chunk_bytes = sizes
        self._bytes = kept
        self.total_decoded_bytes = decoded_bytes

    def clear(self) -> None:
        self.chunks = []
        self._chunk_bytes = []
        self.present = False
        self.oversize = False
        self._bytes = 0
        self.start_ns = None
        self.total_decoded_bytes = 0
        self.mime = ""
        self.rate = 0


class _InputAudioAccumulator(_AudioAccumulator):
    """Keep standalone item clips outside the microphone's VAD buffer timeline."""

    def __init__(self) -> None:
        super().__init__()
        self.microphone_bytes = 0
        # Allocate source flags only when a standalone clip shares this input turn.
        self._microphone_chunks: Optional[list[bool]] = None

    def append(self, b64: str, mime: str = "", rate: int = 0, *, microphone: bool = True) -> None:
        if not b64:
            return
        previous_bytes = self.total_decoded_bytes
        previous_chunks = len(self.chunks)
        super().append(b64, mime, rate)
        if microphone:
            self.microphone_bytes += self.total_decoded_bytes - previous_bytes
        elif self._microphone_chunks is None:
            self._microphone_chunks = [True] * previous_chunks
        if self._microphone_chunks is not None:
            if self.oversize:
                self._microphone_chunks = []
            else:
                self._microphone_chunks.append(microphone)

    def trim_leading(self, decoded_bytes: int) -> None:
        trim = min(max(0, decoded_bytes), self.microphone_bytes)
        if self._microphone_chunks is None:
            previous = self.microphone_bytes
            super().trim_leading(trim)
            self.microphone_bytes = previous - trim
            return
        remaining = trim
        chunks: list[str] = []
        sizes: list[int] = []
        sources: list[bool] = []
        for chunk, size, microphone in zip(self.chunks, self._chunk_bytes, self._microphone_chunks):
            if microphone and remaining:
                if remaining >= size:
                    remaining -= size
                    continue
                raw = base64.b64decode(chunk)[remaining:]
                chunk, size = base64.b64encode(raw).decode("ascii"), len(raw)
                remaining = 0
            chunks.append(chunk)
            sizes.append(size)
            sources.append(microphone)
        self.chunks, self._chunk_bytes, self._microphone_chunks = chunks, sizes, sources
        self._bytes = sum(sizes)
        self.oversize = self._bytes > _AUDIO_ACCUM_MAX_BYTES
        self.total_decoded_bytes -= trim
        self.microphone_bytes -= trim

    def clear(self) -> None:
        super().clear()
        self.microphone_bytes = 0
        self._microphone_chunks = None


class _InputTurn:
    """Accumulated user input (audio + transcript/text) for a single turn."""

    def __init__(self) -> None:
        self.audio = _InputAudioAccumulator()
        self.text: str = ""
        self.transcript: str = ""
        self.item_id: Optional[str] = None
        # Wall-clock (unix ns) when the user actually started speaking, from the VAD speech-onset
        # event. This is the start of the user-speech window; the first buffered chunk is not, since
        # a server-VAD client streams the microphone continuously (see `_on_speech_started`).
        self.speech_start_ns: Optional[int] = None
        # Wall-clock (unix ns) when the user's input audio was committed (~ end of user speech). Used
        # to measure response latency from real speech-end rather than the padded buffer end.
        self.speech_end_ns: Optional[int] = None
        # Offset (ms) on the session's input-audio-buffer timeline of the first chunk buffered for
        # this turn, so a VAD offset can be converted into a byte offset into `audio`.
        self.audio_base_ms: Optional[float] = None
        self.audio_alignment_unavailable = False
        self.audio_onset: Optional[tuple[float, int]] = None
        # Tool results the app fed back (function_call_output) before the next response.
        self.tool_results: list[ToolResult] = []

    def discard_audio(self) -> None:
        """The input audio buffer was cleared: drop the buffered audio and the speech onset derived
        from it so neither can be attributed to the next response. The committed speech end is left
        alone - a client that clears the buffer after committing has still ended that speech.
        """
        self.audio.clear()
        self.speech_start_ns = None
        self.audio_base_ms = None
        self.audio_alignment_unavailable = False
        self.audio_onset = None


class _ReconnectOrigin:
    def __init__(self, lost_ns: int, pending: _InputTurn) -> None:
        self.lost_ns = lost_ns
        self.pending = pending
        self.text_chars = len(pending.text)
        self.transcript_chars = len(pending.transcript)
        self.tool_results = len(pending.tool_results)
        self.audio = _InputAudioAccumulator()
        self.audio_at_ns: Optional[int] = None
        self.microphone_bytes = 0
        self.audio_delivery_uncertain = False
        self.input_format: Optional[tuple[str, int]] = None
        self.audio_format_mixed = False
        # A replacement has an unknown codec before its first explicit queued selection;
        # the original call can still use the format already confirmed before disconnect.
        self.same_call_audio_format_mixed = False


class _TransportEpoch:
    def __init__(self) -> None:
        self.end_ns: Optional[int] = None


class _ResponseTurn:
    """Accumulated assistant output for a single `response.*` lifecycle."""

    def __init__(self, input_turn: _InputTurn) -> None:
        self.input = input_turn
        self.audio = _AudioAccumulator()
        self.transcript: str = ""
        self.text: str = ""
        self.usage: Any = None
        self.model: Optional[str] = None
        self.session_metadata: Optional[dict[str, Any]] = None
        self.status: Optional[str] = None
        # `root_span` is the turn's workflow root (parents the user-speech, llm, and agent-speech
        # spans); `span` is the llm (generation) span, kept as the tool-span parent.
        self.root_span: Any = None
        self.span: Any = None
        # Wall-clock (unix ns) when response.done arrived; the llm span ends here (generation
        # complete), not when the agent finishes speaking.
        self.response_done_ns: Optional[int] = None
        # Byte offset into `audio` at which each output item's audio begins, so a truncation (which
        # is reported per item) maps onto this turn's segment.
        self.audio_item_starts: dict[str, int] = {}
        # Wall-clock (unix ns) the agent's audio would finish playing; set while the turn is held open
        # waiting for playback to end (see `_park_for_playback`).
        self.playback_end_ns: Optional[int] = None
        self.output_truncated = False
        self.finalized = False
        # Function/MCP calls the model made this turn (+ inline MCP results).
        self.tool_calls: list[ToolCall] = []
        self.tool_results: list[ToolResult] = []


class _RealtimeState:
    """Drives per-turn LLMObs spans (grouped by session_id) off the realtime event stream."""

    def __init__(self, integration: Any, client: Any = None, model: Optional[str] = None) -> None:
        self._integration = integration
        self._client = client
        self._model = model
        # Per-connection id used to group every turn span into one conversation in the UI.
        self._session_id = uuid4().replace("-", "")
        self._session_config: dict[str, Any] = {}
        self._input_audio_mime: str = ""
        self._output_audio_mime: str = ""
        # Realtime PCM is 24kHz mono by spec; overridden from the format object when present.
        self._input_audio_rate: int = 24000
        self._recovery_input_format: Optional[tuple[str, int]] = None
        self._output_audio_rate: int = 24000
        # Whether the session enabled input-audio transcription. We only defer a turn's span to wait
        # for a transcript when it's actually configured — otherwise no transcript is ever coming.
        self._input_transcription_enabled: bool = False
        # Offset (ms) of the end of all input audio appended to the buffer this session, and the wall
        # clock (unix ns) when we reached it. Together they place the VAD events' buffer offsets on
        # the wall clock (see `_buffer_offset_to_wall_ns`). `_input_buffer_ms_at_ns` is None until
        # the first append we could rate, and that is what marks the projection unavailable.
        self._input_buffer_ms: float = 0.0
        self._input_buffer_ms_at_ns: Optional[int] = None
        # Decoded input bytes seen before the session's audio format was known, held until a rate
        # arrives to convert them (see `_advance_input_buffer_clock`).
        self._pending_input_bytes: int = 0
        self._pending_input_bytes_at_ns: Optional[int] = None
        # Microphone sends and server parsing share bookkeeping. Claim or detach work under
        # this lock, then release it before tracing or export callbacks.
        self._state_lock = forksafe.RLock()
        self._pending_input = _InputTurn()
        self._responses: dict[str, Any] = {}
        self._input_transcripts: dict[str, str] = {}
        # call_id -> function name, so a later function_call_output can be labeled with its tool name.
        self._tool_call_names: dict[str, str] = {}
        # Turns whose response is done but whose input transcription hasn't arrived yet.
        self._awaiting: list[Any] = []
        # Finished turns remain amendable until estimated playback ends, including the first
        # response. The next response or connection cleanup flushes any remaining hold.
        self._playing: list[Any] = []
        self._closed = False
        self._transport = _TransportEpoch()
        self._reconnect_origin: Optional[_ReconnectOrigin] = None

    def _reset_transport_locked(self, lost_ns: int) -> list[Any]:
        """Detach a replaced session while holding the state lock; callers finalize outside it."""
        self._transport.end_ns = lost_ns
        self._transport = _TransportEpoch()
        ready = self._open_turns()
        for turn in ready:
            # Freeze a format confirmed after the segment began before resetting the transport.
            for segment, mime, rate in (
                (turn.input.audio, self._input_audio_mime, self._input_audio_rate),
                (turn.audio, self._output_audio_mime, self._output_audio_rate),
            ):
                segment.mime, segment.rate = _segment_format(segment, mime, rate)
            if turn.response_done_ns is None:
                turn.response_done_ns = lost_ns
            if not turn.input.transcript and turn.input.item_id is not None:
                turn.input.transcript = self._input_transcripts.get(turn.input.item_id, "")
        self._responses.clear()
        self._awaiting = []
        self._playing = []
        self._input_transcripts.clear()
        self._tool_call_names.clear()
        self._pending_input = _InputTurn()
        self._input_buffer_ms = 0.0
        self._input_buffer_ms_at_ns = None
        self._pending_input_bytes = 0
        self._pending_input_bytes_at_ns = None
        # Recovery can queue microphone bytes before the new session confirms its format.
        self._input_audio_mime = self._output_audio_mime = ""
        self._input_audio_rate = self._output_audio_rate = 24000
        self._input_transcription_enabled = False
        self._recovery_input_format = None
        self._session_config.clear()
        self._model = None
        self._reconnect_origin = None
        return ready

    def on_transport_lost(self, *, session_persists: bool = False) -> None:
        """Record the disconnect before recovery callbacks can queue new input."""
        with self._state_lock:
            if self._closed:
                return
            lost_ns = time.time_ns()
            if session_persists:
                if self._reconnect_origin is None:
                    self._reconnect_origin = _ReconnectOrigin(lost_ns, self._pending_input)
                return
            ready = self._reset_transport_locked(lost_ns)
        for turn in ready:
            self._finalize_turn(turn, force=True)

    def on_reconnect_attempt(self, *, audio_delivery_uncertain: bool = False) -> None:
        """Keep failed queue flushes distinct from failures before a socket opened."""
        if not audio_delivery_uncertain:
            return
        with self._state_lock:
            if self._reconnect_origin is not None:
                origin = self._reconnect_origin
                if origin.audio.present or origin.microphone_bytes:
                    origin.audio_delivery_uncertain = True
            elif self._pending_input.audio.present or self._input_buffer_ms or self._pending_input_bytes:
                self._pending_input.audio_alignment_unavailable = True

    def on_reconnect_target(self, *, session_persists: bool, session_is_call: bool) -> None:
        """Resolve the actual target after the SDK applies reconnect overrides."""
        with self._state_lock:
            if self._closed:
                return
            origin = self._reconnect_origin
            if origin is None:
                if session_is_call and not session_persists and self._pending_input.audio.present:
                    self._pending_input.audio_alignment_unavailable = True
                return
            self._reconnect_origin = None
            if session_persists:
                if (origin.audio_delivery_uncertain or origin.same_call_audio_format_mixed) and (
                    origin.audio.present or origin.microphone_bytes
                ):
                    self._pending_input.audio_alignment_unavailable = True
                return
            queued = self._pending_input
            same_input = queued is origin.pending
            text = queued.text[origin.text_chars :] if same_input else queued.text
            transcript = queued.transcript[origin.transcript_chars :] if same_input else queued.transcript
            results = queued.tool_results[origin.tool_results :] if same_input else queued.tool_results
            audio = origin.audio
            ready = self._reset_transport_locked(origin.lost_ns)
            if origin.input_format is not None:
                self._input_audio_mime, self._input_audio_rate = origin.input_format
                self._recovery_input_format = origin.input_format
                self._session_config["input_audio_format"] = self._input_audio_mime
            self._pending_input.text = text
            self._pending_input.transcript = transcript
            self._pending_input.tool_results = list(results)
            if not session_is_call and not origin.audio_delivery_uncertain and not origin.audio_format_mixed:
                # Cleared appends still advance the replacement session's VAD clock.
                self._pending_input.audio = audio
                self._pending_input_bytes = origin.microphone_bytes
                self._pending_input_bytes_at_ns = origin.audio_at_ns
            else:
                if origin.microphone_bytes:
                    self._pending_input.audio_alignment_unavailable = True
                if audio.present:
                    # Attached calls and failed queue flushes have no reliable media origin.
                    self._pending_input.audio.present = True
                    self._pending_input.audio.start_ns = audio.start_ns
                    self._pending_input.audio_alignment_unavailable = True
        for turn in ready:
            self._finalize_turn(turn, force=True)

    # -- event entry points -------------------------------------------------

    def on_client_event(self, event: Any) -> None:
        try:
            with self._state_lock:
                if self._closed:
                    return
            event_type = _event_type(event)
            if event_type == "conversation.item.truncate":
                # Client -> server: "the listener only got this far into that item."
                self._on_truncate(_get_attr(event, "item_id", None), _get_attr(event, "audio_end_ms", None))
            elif event_type == "session.update":
                self._update_session_config(_get_attr(event, "session", None), client=True)
            elif event_type == "input_audio_buffer.append":
                audio = _get_attr(event, "audio", None)
                if audio:
                    self._append_input_audio(audio)
            elif event_type == "input_audio_buffer.clear":
                # Discarded input audio must not be attributed to the next response.
                with self._state_lock:
                    self._pending_input.discard_audio()
                    if self._reconnect_origin is not None:
                        self._reconnect_origin.audio.clear()
            elif event_type == "conversation.item.create":
                self._absorb_input_item(_get_attr(event, "item", None))
            self._flush_playing()
        except Exception:
            log.debug("error handling realtime client event", exc_info=True)

    def on_server_event(self, event: Any) -> None:
        try:
            with self._state_lock:
                if self._closed:
                    return
            event_type = _event_type(event)
            if event_type in ("session.created", "session.updated"):
                self._update_session_config(_get_attr(event, "session", None), initial=event_type == "session.created")
                return
            if event_type == "conversation.item.truncated":
                # The server's acknowledgement of a client truncation; `cap_to` is absolute, so
                # handling both it and the client event applies the cap once.
                self._on_truncate(_get_attr(event, "item_id", None), _get_attr(event, "audio_end_ms", None))
                return
            if event_type == "input_audio_buffer.speech_started":
                self._on_speech_started(_get_attr(event, "audio_start_ms", None))
                return
            if event_type == "input_audio_buffer.speech_stopped":
                # The commit that follows is the authoritative end of user speech (and overwrites
                # this); recording it here only covers a session that never commits, so the window
                # still gets an end.
                with self._state_lock:
                    if self._pending_input.speech_end_ns is None:
                        self._pending_input.speech_end_ns = time.time_ns()
                return
            if event_type == "input_audio_buffer.committed":
                with self._state_lock:
                    self._pending_input.item_id = _get_attr(event, "item_id", None)
                    self._pending_input.speech_end_ns = time.time_ns()
                return
            if event_type == "input_audio_buffer.cleared":
                with self._state_lock:
                    self._pending_input.discard_audio()
                    if self._reconnect_origin is not None:
                        self._reconnect_origin.audio.clear()
                return
            if event_type == "conversation.item.input_audio_transcription.completed":
                item_id = _get_attr(event, "item_id", None)
                transcript = str(_get_attr(event, "transcript", "") or "")
                with self._state_lock:
                    if item_id is not None:
                        self._input_transcripts[item_id] = transcript
                    if self._pending_input.item_id == item_id and not self._pending_input.transcript:
                        self._pending_input.transcript = transcript
                    ready = [t for t in self._awaiting if t.input.item_id == item_id and not t.finalized]
                    for turn in ready:
                        turn.input.transcript = turn.input.transcript or transcript
                for turn in ready:
                    self._finalize_turn(turn)
                return
            if event_type == "conversation.item.input_audio_transcription.failed":
                # Transcription won't arrive for this item; finalize any turn waiting on it so its
                # span doesn't hang (would otherwise wait until the next turn or close).
                item_id = _get_attr(event, "item_id", None)
                with self._state_lock:
                    ready = [t for t in self._awaiting if t.input.item_id == item_id and not t.finalized]
                for turn in ready:
                    self._finalize_turn(turn)
                return
            if event_type == "response.created":
                response = _get_attr(event, "response", None)
                self._start_response(_get_attr(response, "id", None) or _get_attr(event, "response_id", None))
                return
            if event_type == "response.done":
                response = _get_attr(event, "response", None)
                self._finish_response(
                    _get_attr(response, "id", None) or _get_attr(event, "response_id", None), response
                )
                return
            self._handle_response_delta(event, event_type)
        except Exception:
            log.debug("error handling realtime server event", exc_info=True)
        finally:
            try:
                self._flush_playing()
            except Exception:
                log.debug("error flushing realtime playback", exc_info=True)

    def _handle_response_delta(self, event: Any, event_type: str) -> None:
        with self._state_lock:
            normalized = _normalize_response_event_type(event_type)
            turn = self._responses.get(_get_attr(event, "response_id", None))
            if turn is None or turn.finalized or self._closed:
                return
            if normalized == "response.audio.delta":
                if turn.output_truncated:
                    return
                delta = _get_attr(event, "delta", None)
                if delta:
                    item_id = _get_attr(event, "item_id", None)
                    if item_id is not None:
                        # Remember where this item's audio starts in the turn's segment, before appending.
                        turn.audio_item_starts.setdefault(str(item_id), turn.audio.total_decoded_bytes)
                    turn.audio.append(delta, self._output_audio_mime, self._output_audio_rate)
            elif normalized == "response.audio_transcript.delta":
                turn.transcript += str(_get_attr(event, "delta", "") or "")
            elif normalized == "response.audio_transcript.done":
                turn.transcript = str(_get_attr(event, "transcript", turn.transcript) or "")
            elif normalized == "response.text.delta":
                turn.text += str(_get_attr(event, "delta", "") or "")
            elif normalized == "response.text.done":
                turn.text = str(_get_attr(event, "text", turn.text) or "")

    # -- input audio + speech window ----------------------------------------

    def _append_input_audio(self, b64: str) -> None:
        """Buffer a client audio append for the pending turn and advance the input-buffer clock."""
        with self._state_lock:
            pending = self._pending_input
            # Fold in anything buffered before the format was known first, so the base offset captured
            # below sits on the same timeline the VAD offsets are later projected against.
            self._advance_input_buffer_clock(0)
            if not pending.audio.microphone_bytes and self._input_buffer_ms_at_ns is not None:
                # First chunk of this turn and the clock is live: remember where it sits on the session's
                # input-buffer timeline, so a VAD offset can be turned into a byte offset into what we
                # buffer here. Left at None while the clock is dead, since a base of 0 would read as
                # "this turn starts at the session origin" and over-trim the front of the segment.
                pending.audio_base_ms = self._input_buffer_ms
            pending.audio.append(b64, self._input_audio_mime, self._input_audio_rate)
            self._advance_input_buffer_clock(_decoded_b64_len(b64))
            if self._reconnect_origin is not None:
                queued_mime, queued_rate = self._reconnect_origin.input_format or ("", 0)
                self._reconnect_origin.audio.append(b64, queued_mime, queued_rate)
                self._reconnect_origin.microphone_bytes += _decoded_b64_len(b64)
                self._reconnect_origin.audio_at_ns = time.time_ns()
            self._align_pending_input()

    def _advance_input_buffer_clock(self, decoded_bytes: int) -> None:
        """Track how far into the session's input audio the buffer now extends, and when we got there.

        Audio we cannot yet rate is held as a raw byte count and converted the moment a rate is known,
        rather than written off. The session's format arrives on session.created/updated, which is
        observed only when the app parses it - a client streaming from its own thread routinely beats
        it - and losing the origin to that race disabled the projection, and with it the lead-in
        trimming, for the whole session. A format we can never rate (an unknown codec) still leaves
        the projection unavailable: the backlog simply never converts and `_input_buffer_ms_at_ns`
        stays None, which is what marks the clock dead.
        """
        if decoded_bytes:
            self._pending_input_bytes_at_ns = time.time_ns()
        self._pending_input_bytes += decoded_bytes
        bytes_per_second = _bytes_per_second(self._input_audio_mime, self._input_audio_rate)
        if not bytes_per_second:
            return
        if self._pending_input_bytes:
            self._input_buffer_ms += self._pending_input_bytes / bytes_per_second * 1000
            self._pending_input_bytes = 0
            self._input_buffer_ms_at_ns = self._pending_input_bytes_at_ns
        pending = self._pending_input
        if pending.audio.start_ns is not None:
            # Freeze the first confirmed codec even when the buffer origin is already known.
            mime, rate = _segment_format(pending.audio, self._input_audio_mime, self._input_audio_rate)
            if _bytes_per_second(mime, rate) == bytes_per_second:
                if pending.audio_base_ms is None and self._input_buffer_ms_at_ns is not None:
                    pending.audio_base_ms = (
                        self._input_buffer_ms - pending.audio.microphone_bytes / bytes_per_second * 1000
                    )
                if not pending.audio.mime:
                    pending.audio.mime, pending.audio.rate = mime, rate

    def _on_speech_started(self, audio_start_ms: Any) -> None:
        """Anchor the pending turn's user-speech window on the VAD speech onset.

        A server-VAD client streams the microphone continuously, so the first buffer append of a turn
        lands the instant the *previous* turn was committed: it marks when we started listening, not
        when the human started speaking. Left at that, every user-speech window swallows the whole
        preceding agent response and consecutive turns overlap on the session timeline.
        `input_audio_buffer.speech_started` is the real onset, and the audio it points at
        (`audio_start_ms`, which already includes the session's `prefix_padding_ms`) is the audio
        worth keeping, so the buffered lead-in is trimmed off the front to keep the captured audio and
        the reported window in step.

        Only the first onset of a turn counts: a turn that VAD splits into several speech runs before
        a single commit is still one committed item, which began at the first run.
        """
        with self._state_lock:
            pending = self._pending_input
            if pending.speech_start_ns is not None:
                return
            self._advance_input_buffer_clock(0)
            offset_ms = _as_float(audio_start_ms)
            if offset_ms is not None and not 0 <= offset_ms < float("inf"):
                offset_ms = None
            observed_ns = time.time_ns()
            pending.speech_start_ns = self._buffer_offset_to_wall_ns(offset_ms, observed_ns)
            if offset_ms is None:
                pending.audio_alignment_unavailable = True
            else:
                pending.audio_onset = (offset_ms, observed_ns)
                self._align_pending_input()

    def _align_pending_input(self, *, final: bool = False) -> None:
        """Retry a VAD onset while accepted microphone samples or their format are in flight."""
        pending = self._pending_input
        if pending.audio_onset is None:
            return
        offset_ms, observed_ns = pending.audio_onset
        trim_bytes = self._pre_onset_bytes(offset_ms)
        if trim_bytes is None:
            if final:
                pending.audio_alignment_unavailable = True
            return
        pending.audio_onset = None
        onset_ns = self._buffer_offset_to_wall_ns(offset_ms, observed_ns)
        pending.speech_start_ns = onset_ns
        had_audio = pending.audio.start_ns is not None
        if pending.audio.oversize and trim_bytes < pending.audio.total_decoded_bytes:
            pending.audio_alignment_unavailable = True
        pending.audio.trim_leading(trim_bytes)
        if had_audio:
            pending.audio.start_ns = onset_ns

    def _pre_onset_bytes(self, audio_start_ms: Any) -> Optional[int]:
        """Decoded byte count of the audio buffered for this turn ahead of the speech onset."""
        base_ms = self._pending_input.audio_base_ms
        onset_ms = _as_float(audio_start_ms)
        mime, rate = _segment_format(self._pending_input.audio, self._input_audio_mime, self._input_audio_rate)
        bytes_per_second = _bytes_per_second(mime, rate)
        if base_ms is None or onset_ms is None or not bytes_per_second:
            return None
        if onset_ms > self._input_buffer_ms + 1e-6:
            return None
        frame_bytes = 2 if is_pcm16_audio_mime(mime) else 1
        # Round to the nearest complete sample; float conversion must not split PCM16 samples.
        samples = round(max(0, onset_ms - base_ms) * bytes_per_second / (1000 * frame_bytes))
        return samples * frame_bytes

    def _buffer_offset_to_wall_ns(self, offset_ms: Any, observed_ns: int) -> int:
        """Project an input-buffer offset (the VAD events' `audio_start_ms`/`audio_end_ms`,
        measured from the start of all audio written to the buffer this session) onto the wall clock.

        This assumes the client appends audio roughly in real time - true for a live
        microphone, which is the only case where a wall-clock speech window means anything. Knowing
        how much audio we had appended at a known instant, the offset is that instant minus the audio
        still ahead of it. The result is clamped to a window we can defend (no earlier than this
        turn's first buffered chunk, no later than when we observed the event) so a bursty or
        pre-recorded sender degrades to a sane bound instead of a wild timestamp, and falls back to
        the observation time when the projection is unavailable.
        """
        offset_ms = _as_float(offset_ms)
        if offset_ms is None or self._input_buffer_ms_at_ns is None:
            return observed_ns
        projected = self._input_buffer_ms_at_ns - int((self._input_buffer_ms - offset_ms) * 1_000_000)
        earliest = self._pending_input.audio.start_ns
        if earliest is not None:
            projected = max(projected, earliest)
        return min(projected, observed_ns)

    # -- barge-in (agent playback cut short) --------------------------------

    def _open_turns(self) -> list[Any]:
        """Every turn we could still amend: in flight, awaiting a transcript, or awaiting playback."""
        with self._state_lock:
            return list(self._responses.values()) + self._awaiting + self._playing

    def _on_truncate(self, item_id: Any, audio_end_ms: Any) -> None:
        """Cap stored output and its speech window at the reported played prefix."""
        item = str(item_id) if item_id is not None else None
        end_ms = _as_float(audio_end_ms)
        if item is None or end_ms is None or not 0 <= end_ms < float("inf"):
            return
        ready = None
        with self._state_lock:
            for turn in self._open_turns():
                item_start = turn.audio_item_starts.get(item)
                if item_start is None or turn.finalized:
                    continue
                mime, rate = _segment_format(turn.audio, self._output_audio_mime, self._output_audio_rate)
                bytes_per_second = _bytes_per_second(mime, rate)
                if not bytes_per_second:
                    return
                cap = item_start + int(end_ms / 1000 * bytes_per_second)
                if cap > turn.audio.total_decoded_bytes:
                    return
                frame_bytes = 2 if is_pcm16_audio_mime(mime) else 1
                turn.audio.cap_to(cap - cap % frame_bytes)
                # Queued deltas can arrive after cancellation; the client no longer plays them.
                turn.output_truncated = True
                if turn in self._playing:
                    self._playing.remove(turn)
                    ready = turn
                break
        if ready is not None:
            self._finalize_turn(ready, force=True)

    def _park_for_playback(self, turn: _ResponseTurn) -> bool:
        """Retain every audio response through its estimated playback window.

        Generation can finish long before the listener interrupts. No earlier truncation or
        fixed short deadline can establish that the first or a long response was heard in full.
        Audio remains subject to its byte cap; a new response and connection cleanup also flush
        the hold. Idle connections finish it on their next observation or close.
        """
        with self._state_lock:
            if turn.finalized or turn.output_truncated or turn.audio.start_ns is None:
                return False
            if turn in self._playing:
                return True
            playback_ns = _segment_duration_ns(
                turn.audio.total_decoded_bytes,
                *_segment_format(turn.audio, self._output_audio_mime, self._output_audio_rate),
            )
            if playback_ns is None:
                return False
            end_ns = turn.audio.start_ns + playback_ns
            if end_ns <= time.time_ns():
                return False
            turn.playback_end_ns = end_ns
            self._playing.append(turn)
            return True

    def _flush_playing(self, force: bool = False) -> None:
        """Detach completed playback holds atomically and finalize outside the state lock."""
        with self._state_lock:
            if self._closed and not force:
                return
            now = time.time_ns()
            ready = [t for t in self._playing if force or t.playback_end_ns is None or t.playback_end_ns <= now]
            self._playing = [t for t in self._playing if t not in ready]
        for turn in ready:
            self._finalize_turn(turn, force=True)

    # -- span lifecycle -----------------------------------------------------

    def _start_response(self, response_id: Optional[str]) -> None:
        if response_id is None:
            return
        # A new turn starting means a prior turn's input transcription is almost certainly not coming
        # anymore, and that any held playback is over (or was cut off without a truncation reaching
        # us), so flush both rather than let a span hang.
        with self._state_lock:
            self._advance_input_buffer_clock(0)
            self._align_pending_input(final=True)
            input_turn = self._pending_input
            self._pending_input = _InputTurn()
            transport = self._transport
            response_start_ns = time.time_ns()
            session_metadata = dict(self._session_config)
            model = self._model
            ready = list(self._awaiting) + list(self._playing)
        for previous in ready:
            self._finalize_turn(previous, force=True)
        turn = _ResponseTurn(input_turn)
        turn.model = model
        turn.session_metadata = session_metadata
        # Turn root (workflow): the whole perceived turn and the root of this turn's trace, grouped by
        # session_id (or nested under the caller's own LLMObs context if there is one). Back-dated to
        # when the user started speaking (or spoke-end) when known.
        try:
            turn.root_span = self._integration.trace(
                "createRealtimeTurn",
                submit_to_llmobs=True,
                instance=SimpleNamespace(_client=self._client),
                activate=False,
            )
            turn_start = (
                turn.input.speech_start_ns or turn.input.audio.start_ns or turn.input.speech_end_ns or response_start_ns
            )
            turn.root_span.start_ns = int(turn_start)
        except Exception:
            log.debug("error starting realtime turn span", exc_info=True)
            turn.root_span = None
        # LLM span (generation): child of the turn root, back-dated to the end of user speech (buffer
        # commit) so its duration is model work rather than the human's speaking time. Kept as
        # `turn.span` so any child spans nest under it.
        try:
            turn.span = self._integration.trace(
                "createRealtimeResponse",
                submit_to_llmobs=True,
                instance=SimpleNamespace(_client=self._client),
                activate=False,
                parent_context=turn.root_span,
            )
            llm_start = turn.input.speech_end_ns or turn.input.audio.start_ns or response_start_ns
            turn.span.start_ns = int(llm_start)
        except Exception:
            log.debug("error starting realtime response span", exc_info=True)
        with self._state_lock:
            superseded = transport is not self._transport
            closed = self._closed or superseded
            if not closed:
                self._responses[response_id] = turn
            elif closed:
                turn.response_done_ns = transport.end_ns
        if closed:
            self._finalize_turn(turn, force=True)

    def _finish_response(self, response_id: Optional[str], response: Any) -> None:
        if response_id is None:
            return
        with self._state_lock:
            turn = self._responses.get(response_id)
            if turn is None or turn.finalized or self._closed:
                return
            turn.response_done_ns = time.time_ns()
            turn.usage = _get_attr(response, "usage", None)
            turn.model = _get_attr(response, "model", None) or turn.model or self._model
            turn.status = _get_attr(response, "status", None)
            turn.tool_calls, turn.tool_results = _extract_response_tools(response)
            # Remember names for function results the application returns in a later input.
            for tool_call in turn.tool_calls:
                call_id = tool_call.get("tool_id")
                if call_id and tool_call.get("type") == "function":
                    self._tool_call_names[call_id] = tool_call.get("name", "")
            if not turn.input.transcript and turn.input.item_id is not None:
                turn.input.transcript = self._input_transcripts.get(turn.input.item_id, "")
            if not turn.input.transcript and turn.input.item_id is not None and self._input_transcription_enabled:
                self._awaiting.append(turn)
                self._responses.pop(response_id, None)
                return
        # Keep the turn discoverable until finalization either parks or claims it. A client
        # truncation can arrive while generation completion is being processed.
        try:
            self._finalize_turn(turn)
        finally:
            with self._state_lock:
                if self._responses.get(response_id) is turn:
                    self._responses.pop(response_id, None)

    def _flush_awaiting(self) -> None:
        with self._state_lock:
            ready = list(self._awaiting)
        for turn in ready:
            self._finalize_turn(turn, force=True)

    def finish_session(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            end_ns = self._reconnect_origin.lost_ns if self._reconnect_origin is not None else time.time_ns()
            # Span-creation callbacks may still be returning on another thread.
            if self._transport.end_ns is None:
                self._transport.end_ns = end_ns
            pending = list(self._responses.values())
            for turn in pending:
                if turn.response_done_ns is None:
                    turn.response_done_ns = end_ns
        self._flush_awaiting()
        self._flush_playing(force=True)
        for turn in pending:
            if not turn.input.transcript and turn.input.item_id is not None:
                turn.input.transcript = self._input_transcripts.get(turn.input.item_id, "")
            self._finalize_turn(turn, force=True)
        with self._state_lock:
            self._responses.clear()
            self._input_transcripts.clear()
            self._tool_call_names.clear()
            self._reconnect_origin = None

    # -- tagging helpers ----------------------------------------------------

    def _finalize_turn(self, turn: _ResponseTurn, force: bool = False) -> None:
        with self._state_lock:
            if turn.finalized or (turn.span is None and turn.root_span is None):
                return
            if not force and self._park_for_playback(turn):
                if turn in self._awaiting:
                    self._awaiting.remove(turn)
                return
            turn.finalized = True
            if turn in self._awaiting:
                self._awaiting.remove(turn)
            if turn in self._playing:
                self._playing.remove(turn)
            if turn.input.item_id is not None:
                self._input_transcripts.pop(turn.input.item_id, None)
        if turn.status == "failed":
            # Flag the whole turn, not just the generation: the root is the trace root, so leaving it
            # clean surfaces a successful turn containing a failed llm span, and error filters and
            # error-rate metrics that key on the root miss the failure entirely. Outside the tagging
            # guards below so neither one can skip it.
            for span in (turn.span, turn.root_span):
                if span is not None:
                    span.error = 1
        try:
            self._tag_response(turn)
        except Exception:
            log.debug("error tagging realtime response span", exc_info=True)
        # Root and phase spans are additive; a failure tagging them must never drop the llm span, so
        # they get their own guard rather than sharing the llm span's.
        try:
            self._tag_turn_root(turn)
            self._emit_phase_spans(turn)
        except Exception:
            log.debug("error tagging realtime turn/phase spans", exc_info=True)
        finally:
            # LLM span ends when generation completes (response.done); the turn root ends at the
            # latest child end (agent playback end when the turn produced output audio).
            if turn.span is not None:
                self._finish_span_at(turn.span, turn.response_done_ns)
            if turn.root_span is not None:
                self._finish_span_at(turn.root_span, self._turn_end_ns(turn))

    def _tag_turn_root(self, turn: _ResponseTurn) -> None:
        """Tag the turn's workflow root (no parent; it is the root of this turn's trace). Carries the
        turn's user/assistant transcripts as its input/output for a readable waterfall row.

        The name carries the `audio turn` marker (provider-agnostic: `realtime audio turn` here,
        `<provider> audio turn` for future integrations) so the web-ui player and the backend TTFA
        metric can gate on "is this a voice turn?" by name. This is a FE/BE consumer contract - keep
        it in lockstep with them.
        """
        if turn.root_span is None:
            return
        self._integration._llmobs_set_tags_from_realtime_workflow(
            turn.root_span,
            name="realtime audio turn",
            session_id=self._session_id,
            input_value=turn.input.transcript or turn.input.text or None,
            output_value=turn.transcript or turn.text or None,
        )

    def _emit_phase_spans(self, turn: _ResponseTurn) -> None:
        """Emit the user-speech and agent-speech workflow spans that bracket the llm span.

        These are timing regions (the human speaking window and the human hearing window) nested under
        the turn root; the audio bytes themselves ride on the llm span. Each is emitted only when that
        side produced audio (or, for the user, VAD reported speech), so a text-only turn skips
        user-speech and a tool-only turn skips agent-speech.
        """
        root = turn.root_span
        if root is None:
            return
        # VAD speech onset when we have it; the first buffered chunk only approximates the onset for a
        # client that appends audio solely while the user talks (client-side turn detection).
        in_start = turn.input.speech_start_ns or turn.input.audio.start_ns
        if in_start is not None:
            in_end = turn.input.speech_end_ns
            if in_end is None:
                dur = _segment_duration_ns(
                    turn.input.audio.total_decoded_bytes,
                    *_segment_format(turn.input.audio, self._input_audio_mime, self._input_audio_rate),
                )
                in_end = in_start + dur if dur else None
            self._emit_workflow_span(
                "createRealtimeUserSpeech",
                "user speech",
                root,
                in_start,
                in_end,
                output_value=turn.input.transcript or turn.input.text or None,
            )
        out_start = turn.audio.start_ns
        if out_start is not None:
            dur = _segment_duration_ns(
                turn.audio.total_decoded_bytes,
                *_segment_format(turn.audio, self._output_audio_mime, self._output_audio_rate),
            )
            out_end = out_start + dur if dur else turn.response_done_ns
            self._emit_workflow_span(
                "createRealtimeAgentSpeech",
                "agent speech",
                root,
                out_start,
                out_end,
                output_value=turn.transcript or turn.text or None,
            )

    def _emit_workflow_span(
        self,
        operation: str,
        name: str,
        parent_span: Any,
        start_ns: Optional[int],
        end_ns: Optional[int],
        output_value: Any = None,
    ) -> None:
        try:
            span = self._integration.trace(
                operation,
                submit_to_llmobs=True,
                instance=SimpleNamespace(_client=self._client),
                activate=False,
                parent_context=parent_span,
            )
            if start_ns is not None:
                span.start_ns = int(start_ns)
        except Exception:
            log.debug("error starting realtime %s span", name, exc_info=True)
            return
        try:
            self._integration._llmobs_set_tags_from_realtime_workflow(
                span,
                name=name,
                session_id=self._session_id,
                parent_span=parent_span,
                output_value=output_value,
            )
        except Exception:
            log.debug("error tagging realtime %s span", name, exc_info=True)
        finally:
            self._finish_span_at(span, end_ns)

    def _finish_span_at(self, span: Any, end_ns: Optional[int]) -> None:
        """Finish `span` at an absolute unix-ns time when it is a valid end (after the span's start),
        else finish at now. Never lets a bad timestamp raise out of finalize.
        """
        try:
            start_ns = getattr(span, "start_ns", None)
            if end_ns is not None and start_ns is not None and end_ns > start_ns:
                span.finish(finish_time=end_ns / 1e9)
            else:
                span.finish()
        except Exception:
            log.debug("error finishing realtime span", exc_info=True)
            try:
                span.finish()
            except Exception:  # nosec B110 - already logged above; a span we cannot finish is dropped
                pass

    def _turn_end_ns(self, turn: _ResponseTurn) -> Optional[int]:
        """Latest child end for the turn root: agent playback end when there was output audio, else
        response.done, else the user speech end.
        """
        candidates: list[int] = []
        if turn.response_done_ns is not None:
            candidates.append(turn.response_done_ns)
        if turn.audio.start_ns is not None:
            dur = _segment_duration_ns(
                turn.audio.total_decoded_bytes,
                *_segment_format(turn.audio, self._output_audio_mime, self._output_audio_rate),
            )
            if dur:
                candidates.append(turn.audio.start_ns + dur)
        if turn.input.speech_end_ns is not None:
            candidates.append(turn.input.speech_end_ns)
        return max(candidates) if candidates else None

    def _tag_response(self, turn: _ResponseTurn) -> None:
        if turn.span is None:
            return
        input_audio: _AudioAccumulator = turn.input.audio
        metadata = self._session_metadata(turn)
        if turn.input.audio_alignment_unavailable:
            input_audio = _AudioAccumulator()
            input_audio.present = turn.input.audio.present
            metadata["input_audio_alignment"] = "unavailable"
        input_message = self._build_message(
            "user",
            turn.input.transcript or turn.input.text,
            input_audio,
            *_segment_format(turn.input.audio, self._input_audio_mime, self._input_audio_rate),
        )
        # Attach tool results the app fed back (function_call_output) to the input message.
        if turn.input.tool_results:
            if input_message is None:
                input_message = Message(role="user", content="")
            input_message["tool_results"] = turn.input.tool_results

        output_message = self._build_message(
            "assistant",
            turn.transcript or turn.text,
            turn.audio,
            *_segment_format(turn.audio, self._output_audio_mime, self._output_audio_rate),
        )
        # Attach the model's tool calls (and inline MCP results) to the output message. A turn can be
        # tool-call-only with no audio/text, so create the message if _build_message returned None.
        if turn.tool_calls or turn.tool_results:
            if output_message is None:
                output_message = Message(role="assistant", content="")
            if turn.tool_calls:
                output_message["tool_calls"] = turn.tool_calls
            if turn.tool_results:
                output_message["tool_results"] = turn.tool_results

        self._integration._llmobs_set_tags_from_realtime_response(
            turn.span,
            turn.model,
            [input_message] if input_message else [],
            [output_message] if output_message else [],
            metadata=metadata,
            metrics=_usage_metrics(turn.usage),
            session_id=self._session_id,
            parent_span=turn.root_span,
        )

    def _build_message(
        self, role: str, content: str, audio: _AudioAccumulator, mime_type: str, sample_rate: int
    ) -> Optional[Message]:
        audio_part = None
        if audio.chunks:
            audio_bytes = concat_base64_audio(audio.chunks)
            g711 = g711_variant(mime_type)
            if is_pcm16_audio_mime(mime_type):
                # Raw PCM16 isn't renderable on its own; wrap it in a WAV container (lossless) so it
                # plays in the UI. Realtime PCM is 24kHz mono.
                audio_part = format_audio_part_with_guard(pcm16_to_wav(audio_bytes, sample_rate), "audio/wav")
            elif g711 is not None:
                # G.711 telephony audio (phone-call integrations): decode to PCM16, then WAV-wrap at
                # the fixed 8kHz G.711 rate so it's playable.
                pcm = g711_to_pcm16(audio_bytes, g711)
                audio_part = format_audio_part_with_guard(pcm16_to_wav(pcm, G711_SAMPLE_RATE), "audio/wav")
            else:
                audio_part = format_audio_part_with_guard(audio_bytes, mime_type)
        if not content and not audio_part and audio.present:
            # Audio was captured but couldn't be turned into a playable part (unsupported format, or
            # over the size budget / accumulation cap) and there's no transcript; surface a marker so
            # the turn isn't silently empty.
            content = AUDIO_FALLBACK_MARKER
        if not content and not audio_part:
            return None
        message = Message(role=role, content=content or "")
        if audio_part:
            message["audio_parts"] = [audio_part]
        return message

    def _session_metadata(self, turn: Optional[_ResponseTurn] = None) -> dict[str, Any]:
        with self._state_lock:
            if turn is not None and turn.session_metadata is not None:
                return dict(turn.session_metadata)
            return dict(self._session_config)

    # -- config extraction --------------------------------------------------

    def _update_session_config(self, session: Any, *, client: bool = False, initial: bool = False) -> None:
        with self._state_lock:
            if session is None:
                return
            self._advance_input_buffer_clock(0)
            model = _get_attr(session, "model", None)
            if isinstance(model, str) and model:
                self._model = model
            instructions = _get_attr(session, "instructions", None)
            if instructions is not None:
                self._session_config["instructions"] = str(instructions)
            modalities = _get_attr(session, "output_modalities", None) or _get_attr(session, "modalities", None)
            if modalities:
                self._session_config["output_modalities"] = list(modalities)

            input_format = output_format = voice = None
            audio = _get_attr(session, "audio", None)
            if audio is not None:
                audio_input = _get_attr(audio, "input", None)
                audio_output = _get_attr(audio, "output", None)
                input_format = _get_attr(audio_input, "format", None)
                output_format = _get_attr(audio_output, "format", None)
                voice = _get_attr(audio_output, "voice", None)
                if _get_attr(audio_input, "transcription", None) is not None:
                    self._input_transcription_enabled = True
            # Legacy flat fields (older SDKs).
            if _get_attr(session, "input_audio_transcription", None) is not None:
                self._input_transcription_enabled = True
            input_format = input_format if input_format is not None else _get_attr(session, "input_audio_format", None)
            output_format = (
                output_format if output_format is not None else _get_attr(session, "output_audio_format", None)
            )
            voice = voice if voice is not None else _get_attr(session, "voice", None)

            if initial and self._recovery_input_format is not None:
                # The initial default precedes an already-delivered queued update and its audio.
                input_format = None
            if input_format is not None:
                previous_input_format = (self._input_audio_mime, self._input_audio_rate)
                self._input_audio_mime = realtime_audio_format_to_mime(input_format)
                self._session_config["input_audio_format"] = self._input_audio_mime
                input_rate = _get_attr(input_format, "rate", None)
                if input_rate:
                    self._input_audio_rate = int(input_rate)
                selected = (self._input_audio_mime, self._input_audio_rate)
                if client:
                    origin = self._reconnect_origin
                    if origin is not None:
                        if origin.audio.present or origin.microphone_bytes:
                            if origin.input_format != selected:
                                origin.audio_format_mixed = True
                            if previous_input_format != selected:
                                origin.same_call_audio_format_mixed = True
                        origin.input_format = selected
                    if self._recovery_input_format is not None:
                        self._recovery_input_format = selected
                else:
                    self._recovery_input_format = None
            if output_format is not None:
                self._output_audio_mime = realtime_audio_format_to_mime(output_format)
                self._session_config["output_audio_format"] = self._output_audio_mime
                output_rate = _get_attr(output_format, "rate", None)
                if output_rate:
                    self._output_audio_rate = int(output_rate)
            if voice is not None:
                self._session_config["voice"] = str(voice)
            self._advance_input_buffer_clock(0)

    def _absorb_input_item(self, item: Any) -> None:
        with self._state_lock:
            if item is None:
                return
            # A tool result the app feeds back becomes a tool_result on the next turn's input.
            if _get_attr(item, "type", None) == "function_call_output":
                output = _get_attr(item, "output", None)
                call_id = str(_get_attr(item, "call_id", "") or "")
                result = ToolResult(
                    tool_id=call_id,
                    result=str(output) if output is not None else "",
                    type="function_call_output",
                )
                # Label the result with the function name carried by the originating call.
                name = self._tool_call_names.pop(call_id, None)
                if name:
                    result["name"] = name
                self._pending_input.tool_results.append(result)
                return
            # Only user items contribute to the input turn; skip assistant/system items.
            role = _get_attr(item, "role", None)
            if role is not None and role != "user":
                return
            content = _get_attr(item, "content", None) or []
            for part in content:
                part_type = _get_attr(part, "type", "")
                if part_type in ("input_text", "text"):
                    self._pending_input.text += str(_get_attr(part, "text", "") or "")
                elif part_type in ("input_audio", "audio"):
                    audio = _get_attr(part, "audio", None)
                    if audio:
                        if self._reconnect_origin is not None:
                            queued_mime, queued_rate = self._reconnect_origin.input_format or ("", 0)
                            self._reconnect_origin.audio.append(audio, queued_mime, queued_rate, microphone=False)
                        self._pending_input.audio.append(
                            audio, self._input_audio_mime, self._input_audio_rate, microphone=False
                        )
                    transcript = _get_attr(part, "transcript", None)
                    if transcript:
                        self._pending_input.transcript += str(transcript)


def _extract_response_tools(response: Any) -> tuple[list[ToolCall], list[ToolResult]]:
    """Pull function_call / mcp_call tool usage from a response.done's output items.

    Function calls become ToolCalls (the app returns their result later via function_call_output,
    captured on the next turn's input). MCP calls run server-side, so their result is inline on the
    item and is captured as a ToolResult alongside the call.
    """
    tool_calls: list[ToolCall] = []
    tool_results: list[ToolResult] = []
    for item in _get_attr(response, "output", None) or []:
        item_type = _get_attr(item, "type", "")
        if item_type == "function_call":
            tool_calls.append(
                ToolCall(
                    name=str(_get_attr(item, "name", "") or ""),
                    arguments=safe_load_json(str(_get_attr(item, "arguments", "") or "")),
                    tool_id=str(_get_attr(item, "call_id", "") or _get_attr(item, "id", "") or ""),
                    type="function",
                )
            )
        elif item_type == "mcp_call":
            call_id = str(_get_attr(item, "id", "") or "")
            name = str(_get_attr(item, "name", "") or "")
            tool_calls.append(
                ToolCall(
                    name=name,
                    arguments=safe_load_json(str(_get_attr(item, "arguments", "") or "")),
                    tool_id=call_id,
                    type="mcp_call",
                )
            )
            output = _get_attr(item, "output", None)
            error = _get_attr(item, "error", None)
            if output is not None or error is not None:
                tool_results.append(
                    ToolResult(
                        name=name,
                        result=str(output if output is not None else error),
                        tool_id=call_id,
                        type="mcp_tool_result",
                    )
                )
    return tool_calls, tool_results


def _usage_metrics(usage: Any) -> Optional[dict[str, Any]]:
    if not usage:
        return None
    metrics: dict[str, Any] = {}
    input_tokens = _get_attr(usage, "input_tokens", None)
    output_tokens = _get_attr(usage, "output_tokens", None)
    total_tokens = _get_attr(usage, "total_tokens", None)
    input_tokens = input_tokens if _valid_token_count(input_tokens) else None
    output_tokens = output_tokens if _valid_token_count(output_tokens) else None
    total_tokens = total_tokens if _valid_token_count(total_tokens) else None
    if input_tokens is not None:
        metrics[INPUT_TOKENS_METRIC_KEY] = input_tokens
    if output_tokens is not None:
        metrics[OUTPUT_TOKENS_METRIC_KEY] = output_tokens
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens  # mirror the chat/responses fallback
    if _valid_token_count(total_tokens):
        metrics[TOTAL_TOKENS_METRIC_KEY] = total_tokens

    # Modality and cached counts are subsets of the totals, not additional tokens.
    # Preserve missing fields: an unknown cached-audio split is not zero audio.
    input_details = _get_attr(usage, "input_token_details", None)
    output_details = _get_attr(usage, "output_token_details", None)
    cached_details = _get_attr(input_details, "cached_tokens_details", None)
    for key, value in (
        (CACHE_READ_INPUT_TOKENS_METRIC_KEY, _get_attr(input_details, "cached_tokens", None)),
        ("input_audio_tokens", _get_attr(input_details, "audio_tokens", None)),
        ("input_text_tokens", _get_attr(input_details, "text_tokens", None)),
        ("input_image_tokens", _get_attr(input_details, "image_tokens", None)),
        ("output_audio_tokens", _get_attr(output_details, "audio_tokens", None)),
        ("output_text_tokens", _get_attr(output_details, "text_tokens", None)),
        ("cache_audio_read_tokens", _get_attr(cached_details, "audio_tokens", None)),
        ("cache_text_read_tokens", _get_attr(cached_details, "text_tokens", None)),
        ("cache_image_read_tokens", _get_attr(cached_details, "image_tokens", None)),
    ):
        if _valid_token_count(value):
            metrics[key] = value
    return metrics or None


def _decoded_b64_len(b64: str) -> int:
    """Decoded byte count of a base64 string, without decoding it.

    Three quarters of the encoded length, less one byte per trailing "=". The padding has to come off:
    these counts now drive the speech windows, the per-item offsets and the barge-in cut point, and
    PCM16 chunks are even-length so most of them encode with padding - counted as data it would drift
    the timeline and land the cut on an odd byte, splitting a sample.
    """
    length = len(b64)
    if not length:
        return 0
    padding = 2 if b64.endswith("==") else 1 if b64.endswith("=") else 0
    return (length * 3) // 4 - padding


def _slice_b64(b64: str, decoded_bytes: int) -> tuple[str, int]:
    """Re-encode the first `decoded_bytes` of a base64 chunk, with the size actually taken.

    Base64 can only be sliced directly on 3-byte boundaries, so cutting at an arbitrary offset means
    decoding and re-encoding. Only runs when a truncation lands inside a chunk.
    """
    try:
        raw = base64.b64decode(b64)[:decoded_bytes]
    except (ValueError, TypeError):
        return "", 0
    return base64.b64encode(raw).decode("utf-8"), len(raw)


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _segment_format(audio: _AudioAccumulator, mime: str, rate: int) -> tuple[str, int]:
    """The audio format to interpret `audio` with: the one recorded when its first chunk arrived,
    falling back to the session's current format.

    The fallback covers a segment that never recorded one - it holds no audio, or the session had not
    announced a format yet - and is not the mutable-format case: a segment that did record a format
    keeps it, so a later `session.update` cannot retime bytes that arrived under the old one.
    """
    return audio.mime or mime, audio.rate or rate


def _bytes_per_second(mime: str, sample_rate: int) -> Optional[int]:
    """Byte rate of a raw audio format: PCM16 is 2 bytes per sample at the session's rate, G.711 is
    1 byte per sample at the fixed 8 kHz rate. Any other or unknown format returns None (we do not
    guess a rate, so durations and offsets derived from it are simply unavailable).
    """
    if is_pcm16_audio_mime(mime) and sample_rate > 0:
        return sample_rate * 2
    if g711_variant(mime) is not None:
        return G711_SAMPLE_RATE
    return None


def _segment_duration_ns(decoded_bytes: int, mime: str, sample_rate: int) -> Optional[int]:
    """Approximate playback duration (in ns) of an audio segment from its decoded byte count. Used to
    size the user-speech and agent-speech workflow spans and the turn root's end.
    """
    if not decoded_bytes or decoded_bytes <= 0:
        return None
    bytes_per_second = _bytes_per_second(mime, sample_rate)
    if not bytes_per_second:
        return None
    return decoded_bytes * 1_000_000_000 // bytes_per_second


def _valid_token_count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= (1 << 53) - 1


def _encoded_realtime_audio_size(decoded_bytes: int, mime: str) -> Optional[int]:
    """Bound the eventual inline WAV, including its header and base64 encoding."""
    if is_pcm16_audio_mime(mime):
        pcm_bytes = decoded_bytes
    elif g711_variant(mime) is not None:
        pcm_bytes = decoded_bytes * 2
    else:
        return None
    return 4 * ((pcm_bytes + 44 + 2) // 3)
