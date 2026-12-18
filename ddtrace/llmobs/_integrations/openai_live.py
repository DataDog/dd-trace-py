"""Bounded GPT-Live audio windows and the primary SDK transport observer.

Turns are observation windows closed by joint audio inactivity, not provider turns.
Callers supply PCM16 mono audio positions on one session timeline and advance the
watermark even while no events arrive. Delivery gaps in transcripts never close speech.
"""

import base64
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
import json
import math
from os import getpid
import struct
import time
from types import SimpleNamespace
from typing import Any
from typing import Optional

from ddtrace.internal.forksafe import RLock
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import uuid4
from ddtrace.internal.native._native import Context
from ddtrace.llmobs._constants import LLMOBS_TRACE_ID_HEX_CTX_KEY
from ddtrace.llmobs._constants import PROPAGATED_LLMOBS_TRACE_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_ML_APP_KEY
from ddtrace.llmobs._context import _DD_LLMOBS_CONTEXTVAR
from ddtrace.llmobs._integration_api import get_llmobs_service
from ddtrace.llmobs._integrations.audio_utils import LLMOBS_AUDIO_INLINE_MAX_BYTES
from ddtrace.llmobs._integrations.audio_utils import format_audio_part_with_guard
from ddtrace.llmobs._integrations.audio_utils import g711_to_pcm16
from ddtrace.llmobs._integrations.audio_utils import g711_variant
from ddtrace.llmobs._integrations.audio_utils import pcm16_to_wav
from ddtrace.llmobs._integrations.openai_live_delegation import Delegation
from ddtrace.llmobs._integrations.openai_live_delegation import DelegationTracker
from ddtrace.llmobs._integrations.openai_live_delegation import tool_result_id
from ddtrace.llmobs._routing import _ROUTING_CONTEXTVAR
from ddtrace.llmobs._routing import RoutingContextType
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _normalize_wire_trace_id_to_hex
from ddtrace.llmobs._utils import get_llmobs_trace_id
from ddtrace.llmobs.types import _SpanLink


RATE = 24000
BYTES_PER_MS = RATE * 2 // 1000
log = get_logger(__name__)


@dataclass
class LiveAudio:
    sample_rate: int = RATE
    start_ms: Optional[int] = None
    end_ms: int = 0
    speech_start_ms: Optional[int] = None
    speech_end_ms: int = 0
    data: bytearray = field(default_factory=bytearray)
    omitted: bool = False
    quiet: bytearray = field(default_factory=bytearray)
    quiet_end_ms: int = 0
    inserted_silence_ms: int = 0

    @property
    def bytes_per_ms(self) -> int:
        return self.sample_rate * 2 // 1000

    def required_bytes(self, pcm: bytes, start_ms: int, active: bool) -> int:
        if not active or self.omitted:
            return 0
        skip = max(0, self.end_ms - start_ms) * self.bytes_per_ms if self.start_ms is not None else 0
        if skip >= len(pcm):
            return 0
        gap = max(0, start_ms - self.end_ms) * self.bytes_per_ms if self.start_ms is not None else 0
        return gap + len(pcm) - skip

    def append(self, pcm: bytes, start_ms: int, active: bool, limit: int) -> None:
        end_ms = start_ms + len(pcm) // self.bytes_per_ms
        if not active:
            if self.start_ms is None or end_ms <= self.end_ms or end_ms <= self.quiet_end_ms:
                return
            # Keep a small quiet tail for a resumed utterance. Long trailing microphone
            # silence must not spend the clip budget and erase speech already captured.
            cap = min(200 * self.bytes_per_ms, limit // self.bytes_per_ms * self.bytes_per_ms)
            gap = max(0, start_ms - max(self.end_ms, self.quiet_end_ms)) * self.bytes_per_ms
            if gap >= cap:
                self.quiet.clear()
            else:
                self.quiet.extend(bytes(gap))
            if cap:
                self.quiet.extend(pcm[-cap:])
                del self.quiet[:-cap]
            else:
                self.quiet.clear()
            self.quiet_end_ms = end_ms
            return
        if self.start_ms is None:
            self.start_ms = start_ms
        if start_ms < self.end_ms:
            pcm = pcm[(self.end_ms - start_ms) * self.bytes_per_ms :]
            start_ms = self.end_ms
        if not pcm:
            return
        gap = max(0, start_ms - self.end_ms) if self.data else 0
        if not self.omitted:
            if len(self.data) + gap * self.bytes_per_ms + len(pcm) > limit:
                self.data.clear()
                self.omitted = True
            else:
                padding = bytearray(gap * self.bytes_per_ms)
                quiet_start = self.quiet_end_ms - len(self.quiet) // self.bytes_per_ms
                copy_start = max(self.end_ms, quiet_start)
                copy_end = min(start_ms, self.quiet_end_ms)
                copied_ms = max(0, copy_end - copy_start)
                if copied_ms:
                    offset = (copy_start - self.end_ms) * self.bytes_per_ms
                    quiet_offset = (copy_start - quiet_start) * self.bytes_per_ms
                    padding[offset : offset + copied_ms * self.bytes_per_ms] = self.quiet[
                        quiet_offset : quiet_offset + copied_ms * self.bytes_per_ms
                    ]
                self.inserted_silence_ms += gap - copied_ms
                self.data.extend(padding)
                self.data.extend(pcm)
        self.quiet.clear()
        self.end_ms = max(self.end_ms, end_ms)
        if active:
            if self.speech_start_ms is None:
                self.speech_start_ms = start_ms
            self.speech_end_ms = max(self.speech_end_ms, end_ms)


@dataclass
class LiveTurn:
    index: int
    start_ms: int
    end_ms: int
    audio: dict[str, LiveAudio] = field(default_factory=lambda: {"user": LiveAudio(), "assistant": LiveAudio()})
    _captions: dict[str, dict[int, str]] = field(default_factory=lambda: {"user": {}, "assistant": {}})
    partial: bool = False
    close_reason: str = "joint_audio_inactivity"
    continuation_of: Optional[int] = None
    sample_rate: int = RATE

    def __post_init__(self) -> None:
        for audio in self.audio.values():
            audio.sample_rate = self.sample_rate

    @property
    def text(self) -> dict[str, list[str]]:
        # A caption assigned at emission can precede captions with known owners.
        return {role: [captions[index] for index in sorted(captions)] for role, captions in self._captions.items()}

    def add_caption(self, role: str, index: int, text: str) -> None:
        captions = self._captions[role]
        if sum(map(len, captions.values())) + len(text) <= 32000:
            captions[index] = text

    def fixture(self, session_id: str, epoch_ns: int, budget: int = LLMOBS_AUDIO_INLINE_MAX_BYTES) -> dict[str, Any]:
        """Build inspectable trace data using Realtime's names, siblings, and audio messages."""
        metadata = {
            "segmentation": "joint_audio_inactivity_v1",
            "timing_basis": "application_audio_timeline",
            "generation_timing": "unavailable",
            "playback_basis": "projected_playback",
            "partial": self.partial,
            "close_reason": self.close_reason,
            # Live provides estimated audio windows, not authoritative speech-end
            # and first-playback boundaries. Keep playback markers but opt out of TTFA.
            "ttfa_eligible": False,
        }
        if self.continuation_of is not None:
            metadata["continuation_of_turn"] = self.continuation_of
        omitted: dict[str, str] = {}
        inserted_silence: dict[str, int] = {}
        messages: dict[str, list[dict[str, Any]]] = {}
        phases: list[dict[str, Any]] = []
        # Reserve room for text, metadata and the enclosing event before attaching audio.
        texts = {role: "".join(parts) for role, parts in self.text.items()}
        budget = max(0, budget - sum(len(text.encode()) * 6 for text in texts.values()) - 16384)
        for role in ("user", "assistant"):
            audio = self.audio[role]
            text = texts[role]
            message: dict[str, Any] = {"role": role, "content": text}
            if audio.start_ms is not None:
                # Continuous Live streams can contain silence in either direction.
                end = audio.speech_end_ms
                begin = audio.speech_start_ms
                if begin is not None and end > begin:
                    raw = bytes(
                        audio.data[
                            (begin - audio.start_ms) * audio.bytes_per_ms : (end - audio.start_ms) * audio.bytes_per_ms
                        ]
                    )
                    part = (
                        None
                        if audio.omitted
                        else format_audio_part_with_guard(
                            pcm16_to_wav(raw, audio.sample_rate), "audio/wav", max_bytes=budget
                        )
                    )
                    if part is not None:
                        message["audio_parts"] = [part]
                        budget -= len(part["content"])
                    else:
                        omitted[role] = "retention_budget_exceeded" if audio.omitted else "event_budget_exceeded"
                        if not text:
                            message["content"] = "[audio]"
                    if audio.inserted_silence_ms:
                        inserted_silence[role] = audio.inserted_silence_ms
                    phases.append(
                        {
                            "name": "user speech" if role == "user" else "agent speech",
                            "kind": "workflow",
                            "start_ms": begin,
                            "end_ms": end,
                        }
                    )
            messages[role] = [message] if text or audio.speech_start_ms is not None else []
        if omitted:
            metadata["audio_omitted_reasons"] = omitted
        if inserted_silence:
            metadata["inserted_silence_ms"] = inserted_silence
        root_id = f"turn-{self.index}"
        spans: list[dict[str, Any]] = [
            {
                "id": root_id,
                "parent_id": None,
                "name": "gpt live audio turn",
                "kind": "workflow",
                "start_ms": self.start_ms,
                "end_ms": self.end_ms,
                "input_value": texts["user"],
                "output_value": texts["assistant"],
            }
        ]
        spans.append(
            {
                "id": f"{root_id}-llm",
                "parent_id": root_id,
                "name": "OpenAI.createLiveResponse",
                "kind": "llm",
                "start_ms": self.start_ms,
                "end_ms": self.end_ms,
                "input_messages": messages["user"],
                "output_messages": messages["assistant"],
                "metadata": metadata,
            }
        )
        for index, phase in enumerate(phases):
            spans.append({**phase, "id": f"{root_id}-speech-{index}", "parent_id": root_id})
        for span in spans:
            span["session_id"] = session_id
            span["start_ns"] = epoch_ns + span["start_ms"] * 1_000_000
            span["duration"] = (span["end_ms"] - span["start_ms"]) * 1_000_000
        return {"session_id": session_id, "turn_index": self.index, "metadata": metadata, "spans": spans}


class LiveSegmenter:
    """Bounded primary-connection prototype with an explicit, tunable observation policy.

    This is not a voice activity detector. An RMS threshold supplies an initial audio
    activity estimate for manual evaluation; noisy rooms can keep a window open.
    Transports own ordering/deduplication and supply timestamps, not packet counters.
    """

    def __init__(
        self,
        quiet_ms: int = 1200,
        grace_ms: int = 2000,
        max_turn_ms: int = 20000,
        rms_threshold: int = 350,
        audio_limit: int = 1500000,
        sample_rate: int = RATE,
    ) -> None:
        if quiet_ms <= 0 or grace_ms < 0 or max_turn_ms <= 0 or audio_limit < 0 or rms_threshold < 0:
            raise ValueError("Invalid segmentation limits")
        self.quiet_ms = quiet_ms
        self.grace_ms = grace_ms
        self.max_turn_ms = max_turn_ms
        self.rms_threshold = rms_threshold
        self.audio_limit = audio_limit
        if sample_rate not in (8000, 16000, 24000):
            raise ValueError("Unsupported Live audio sample rate")
        self.sample_rate = sample_rate
        self.bytes_per_ms = sample_rate * 2 // 1000
        self.current: Optional[LiveTurn] = None
        self.pending: list[LiveTurn] = []
        self.next_index = 1
        self.closed = False
        self.late_transcripts = 0
        self._unassigned: list[tuple[str, str, int, int, int]] = []
        self._next_caption_index = 0
        self._emitted_end_ms = -1
        self._continuation_of: Optional[int] = None
        self._continuation_end_ms = 0

    def audio(self, role: str, encoded: str, start_ms: int) -> None:
        if self.closed:
            return
        if role not in ("user", "assistant") or start_ms < 0:
            raise ValueError("Invalid audio position or role")
        # Bound decoding as well as retained bytes. Each call is at most one second.
        if len(encoded) > 64000:
            raise ValueError("Audio frames must be at most one second")
        pcm = base64.b64decode(encoded, validate=True)
        if not pcm or len(pcm) % self.bytes_per_ms:
            raise ValueError("Audio frames must contain whole milliseconds of mono PCM16")
        samples = struct.unpack("<%dh" % (len(pcm) // 2), pcm)
        active = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) >= self.rms_threshold
        self._expire_continuation(start_ms)
        if self.current is not None and start_ms >= self.current.end_ms + self.quiet_ms:
            self.pending.append(self.current)
            self.current = None
            self._continuation_of = None
        if self.current is None and not active:
            return
        if self.current is None:
            self.current = LiveTurn(self.next_index, start_ms, start_ms, sample_rate=self.sample_rate)
            self.current.continuation_of = self._continuation_of
            self._continuation_of = None
            self.next_index += 1
        turn = self.current
        retained = sum(len(audio.data) for audio in turn.audio.values())
        required = turn.audio[role].required_bytes(pcm, start_ms, active)
        if retained and retained + required > self.audio_limit:
            # Storage boundaries may bisect a spoken response. Preserve the complete
            # preceding clip and place this frame in a separately anchored continuation.
            turn.partial = True
            turn.close_reason = "audio_size_limit"
            self.pending.append(turn)
            self.current = LiveTurn(
                self.next_index, start_ms, start_ms, continuation_of=turn.index, sample_rate=self.sample_rate
            )
            self.next_index += 1
            turn = self.current
        if active:
            turn.start_ms = min(turn.start_ms, start_ms)
        remaining = max(0, self.audio_limit - sum(len(audio.data) for audio in turn.audio.values()))
        audio = turn.audio[role]
        audio.append(pcm, start_ms, active, len(audio.data) + remaining)
        if active:
            turn.end_ms = max(turn.end_ms, start_ms + len(pcm) // self.bytes_per_ms)
        self._assign_text()

    def transcript(self, role: str, text: str, start_ms: int, end_ms: int) -> None:
        if self.closed or not text or role not in ("user", "assistant") or end_ms < start_ms:
            return
        candidates = self.pending + ([self.current] if self.current else [])
        # Newer audio for one speaker can fall behind the emitted watermark for
        # the other. A retained same-role owner takes precedence over that watermark.
        owner = self._text_owner(candidates, role, start_ms, end_ms)
        if owner is not None:
            owner.add_caption(role, self._next_caption_index, text)
        else:
            if end_ms <= self._emitted_end_ms or len(self._unassigned) >= 128:
                self.late_transcripts += 1
                return
            if sum(len(part[1]) for part in self._unassigned) + len(text) > 32000:
                self.late_transcripts += 1
                return
            self._unassigned.append((role, text, start_ms, end_ms, self._next_caption_index))
        self._next_caption_index += 1

    @staticmethod
    def _text_owner(candidates: list[LiveTurn], role: Optional[str], start_ms: int, end_ms: int) -> Optional[LiveTurn]:
        owner = None
        score: Optional[tuple[int, int, int]] = None
        for turn in candidates:
            begin: Optional[int]
            if role is None:
                begin, end = turn.start_ms, turn.end_ms
            else:
                audio = turn.audio[role]
                begin, end = audio.speech_start_ms, audio.speech_end_ms
            if begin is None or start_ms >= end or end_ms <= begin:
                continue
            overlap = min(end_ms, end) - max(start_ms, begin)
            candidate_score = (overlap, turn.start_ms, turn.index)
            if score is None or candidate_score > score:
                owner, score = turn, candidate_score
        return owner

    def _assign_text(self) -> None:
        if not self._unassigned:
            return
        candidates = self.pending + ([self.current] if self.current else [])
        remaining = []
        for caption in self._unassigned:
            role, text, start_ms, end_ms, index = caption
            turn = self._text_owner(candidates, role, start_ms, end_ms)
            if turn is None:
                remaining.append(caption)
            else:
                turn.add_caption(role, index, text)
        self._unassigned = remaining

    def _settle_unassigned_text(self, ready: list[LiveTurn], now_ms: int, close: bool) -> None:
        if not self._unassigned:
            return
        candidates = self.pending + ([self.current] if self.current else [])
        ready_indexes = {turn.index for turn in ready}
        remaining = []
        for caption in self._unassigned:
            role, text, start_ms, end_ms, index = caption
            expired = now_ms >= end_ms + self.quiet_ms + self.grace_ms
            if not ready and not expired and not close:
                remaining.append(caption)
                continue
            fallback = self._text_owner(candidates, None, start_ms, end_ms)
            # The other speaker's audio may anchor text at emission, after its own
            # audio has had a chance to claim it in a continuation.
            if fallback is not None and fallback.index in ready_indexes:
                fallback.add_caption(role, index, text)
            elif not close and (fallback is not None or not expired):
                remaining.append(caption)
            else:
                self.late_transcripts += 1
        self._unassigned = remaining

    def _expire_continuation(self, position_ms: int) -> None:
        if self._continuation_of is not None and position_ms >= self._continuation_end_ms + self.quiet_ms:
            self._continuation_of = None

    def advance(self, now_ms: int, close: bool = False) -> list[LiveTurn]:
        if self.closed:
            return []
        self._expire_continuation(now_ms)
        if self.current is not None:
            turn = self.current
            quiet = now_ms >= turn.end_ms + self.quiet_ms
            maximum = now_ms >= turn.start_ms + self.max_turn_ms
            if close or quiet or maximum:
                turn.partial = close or maximum
                turn.close_reason = (
                    "session_close" if close else "duration_limit" if maximum else "joint_audio_inactivity"
                )
                self.pending.append(turn)
                self.current = None
                self._continuation_of = turn.index if maximum and not quiet and not close else None
                self._continuation_end_ms = turn.end_ms
        ready = [turn for turn in self.pending if close or now_ms >= turn.end_ms + self.quiet_ms + self.grace_ms]
        # Backpressure is bounded independently of silence and transcript arrival.
        if len(self.pending) > 8:
            ready = self.pending[:-8] + [turn for turn in ready if turn not in self.pending[:-8]]
        self._settle_unassigned_text(ready, now_ms, close)
        self.pending = [turn for turn in self.pending if turn not in ready]
        if ready:
            self._emitted_end_ms = max(self._emitted_end_ms, max(turn.end_ms for turn in ready))
        self.closed = close
        return ready


def _copy_context(context: Optional[Context]) -> Optional[Context]:
    if context is None:
        return None
    # The native copy protocol preserves propagation state. Isolate containers
    # without running copy hooks on application objects held in their values.
    snapshot_context = Context()
    snapshot_context.__setstate__(Context.__getstate__(context))
    snapshot_context._meta = dict(context._meta)
    snapshot_context._metrics = dict(context._metrics)
    snapshot_context._baggage = dict(context._baggage)
    snapshot_context._span_links = list(context._span_links)
    return snapshot_context


@dataclass
class LiveCaptureContext:
    parent: Optional[Context]
    apm_parent: Optional[Context]
    routing: Optional[RoutingContextType]
    parent_link: Optional[_SpanLink] = None
    ml_app: Optional[str] = None
    lock: Any = field(default_factory=RLock)
    pid: int = field(default_factory=getpid)
    generation: int = 0
    delegations: Optional[DelegationTracker] = None


class OpenAILiveObserver:
    """Own one primary socket's capture; never retains or consumes its SDK connection.

    Input positions use successful-send sample counts. Output positions project a
    playback queue from receipt and decoded duration. Neither clock is a playback
    acknowledgement, so every phase explicitly opts out of TTFA.
    """

    def __init__(
        self, integration: Any, client: Any = None, capture_context: Optional[LiveCaptureContext] = None
    ) -> None:
        self._integration = integration
        self._client = client
        service = getattr(get_llmobs_service(), "_instance", None)
        self._tracer = getattr(service, "tracer", None)
        if capture_context is None:
            parent_context = service._current_trace_context() if service is not None else None
            context = self._tracer.current_trace_context() if self._tracer is not None else None
            parent_link: Optional[_SpanLink] = None
            ml_app = None
            if parent_context is not None:
                trace_id = parent_context._meta.get(LLMOBS_TRACE_ID_HEX_CTX_KEY) or _normalize_wire_trace_id_to_hex(
                    parent_context._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY)
                )
                if trace_id and parent_context.span_id:
                    parent_link = _SpanLink(
                        trace_id=trace_id,
                        span_id=str(parent_context.span_id),
                        attributes={"from": "output", "to": "input"},
                    )
                ml_app = parent_context._meta.get(PROPAGATED_ML_APP_KEY)
            capture_context = LiveCaptureContext(
                _copy_context(parent_context),
                _copy_context(context),
                deepcopy(get_routing_context()),
                parent_link,
                ml_app,
            )
        if getpid() != capture_context.pid:
            # A child process needs its own tracker and lock.
            capture_context = LiveCaptureContext(
                capture_context.parent,
                capture_context.apm_parent,
                capture_context.routing,
                capture_context.parent_link,
                capture_context.ml_app,
            )
        self.capture_context = capture_context
        self._lock = capture_context.lock
        with self._lock:
            capture_context.generation += 1
            self._generation = capture_context.generation
        self._backend_model = ""
        self._unconfirmed_results: dict[str, float] = {}
        self._llmobs_service = service
        self._parent = _copy_context(capture_context.parent)
        self._apm_parent = _copy_context(capture_context.apm_parent)
        self._routing = deepcopy(capture_context.routing)
        self._pid = getpid()
        self._state = LiveSegmenter()
        self._epoch_ns = time.time_ns()
        self._started_mono = time.monotonic()
        self._session_id = str(uuid4())
        self._model = "unknown_model"
        self._mime = "audio/pcm"
        self._rate = RATE
        self._audio_supported = True
        self._next_ms: dict[str, Optional[int]] = {"user": None, "assistant": None}
        self._remainder = {"user": b"", "assistant": b""}
        self._padded_bytes = {"user": 0, "assistant": 0}
        self._closed = False
        self._confirmed = False
        self._close_reason: Optional[str] = None
        self._capture_gaps = 0
        self._error_code: Optional[str] = None
        self._usage_seconds: Optional[float] = None

    def on_client_event(self, event: Any) -> None:
        self._observe(event, True)

    def on_server_event(self, event: Any) -> None:
        self._observe(event, False)

    def finish_session(self) -> None:
        self._observe({"type": "_dd.transport_closed"}, False)

    def _configure_backend(self, session: dict[str, Any]) -> None:
        delegation = session.get("delegation")
        if isinstance(delegation, dict):
            responses = delegation.get("responses")
            if isinstance(responses, dict):
                backend_model = responses.get("model")
                if isinstance(backend_model, str) and len(backend_model) <= 256:
                    self._backend_model = backend_model

    def _configure(self, session: dict[str, Any]) -> None:
        self._configure_backend(session)
        model = session.get("model")
        if isinstance(model, str):
            self._model = model
        audio = session.get("audio") or {}
        fmt = audio.get("format") or {}
        mime = fmt.get("type", self._mime)
        rate = fmt.get("rate", 8000 if mime in ("audio/pcmu", "audio/pcma") else self._rate)
        supported = (mime == "audio/pcm" and rate in (16000, 24000)) or (
            mime in ("audio/pcmu", "audio/pcma") and rate == 8000
        )
        if not supported:
            self._audio_supported = False
            raise ValueError("Unsupported Live audio format")
        if (mime, rate) != (self._mime, self._rate):
            # Audio format is immutable after startup. Never reinterpret earlier samples.
            if any(offset is not None for offset in self._next_ms.values()):
                self._audio_supported = False
                raise ValueError("Live audio format changed after audio was observed")
            self._mime, self._rate = mime, rate
            self._state = LiveSegmenter(sample_rate=rate)
        self._audio_supported = True

    def _audio(self, role: str, encoded: str, now_ms: int) -> None:
        if not self._audio_supported:
            return
        pcm = base64.b64decode(encoded, validate=True)
        variant = g711_variant(self._mime)
        if variant is not None:
            pcm = g711_to_pcm16(pcm, variant)
        width = self._state.bytes_per_ms
        offset = self._next_ms[role]
        if offset is None:
            offset = max(0, now_ms - len(pcm) // width) if role == "user" else now_ms
        elif role == "user":
            position = max(0, now_ms - len(pcm) // width)
            # Preserve sub-200 ms jitter and queued sends. Larger gaps are treated as pauses;
            # send timing cannot distinguish microphone silence from a stalled upload.
            if position - offset >= min(200, self._state.quiet_ms // 2):
                offset = position
        else:
            # Fractional samples do not change the receive-based playback clock.
            offset = max(offset, now_ms)
        pcm = self._remainder[role] + pcm
        complete = len(pcm) // width * width
        for index in range(0, complete, 100 * width):
            frame = pcm[index : min(index + 100 * width, complete)]
            self._state.audio(role, base64.b64encode(frame).decode(), offset)
            offset += len(frame) // width
        self._next_ms[role] = offset
        self._remainder[role] = pcm[complete:]

    def _flush_remainders(self) -> None:
        width = self._state.bytes_per_ms
        for role, remainder in self._remainder.items():
            if remainder:
                padding = width - len(remainder)
                self._padded_bytes[role] += padding
                frame = remainder + bytes(padding)
                self._state.audio(role, base64.b64encode(frame).decode(), self._next_ms[role] or 0)
                self._remainder[role] = b""

    def _observe(self, raw: Any, outgoing: bool) -> None:
        # Finalizers also run in forked children, which must not flush parent-owned capture.
        if getpid() != self._pid:
            return
        ready: list[tuple[LiveTurn, dict[str, Any]]] = []
        backend_ready: list[tuple[DelegationTracker, Delegation]] = []
        with self._lock:
            if getpid() != self._pid or self._closed:
                return
            now_ms = max(0, int((time.monotonic() - self._started_mono) * 1000))
            try:
                if isinstance(raw, (str, bytes)):
                    if len(raw) > 6 * 1024 * 1024:
                        raise ValueError("Live observation frame exceeds capture budget")
                    event = json.loads(raw)
                else:
                    event = raw
                if not isinstance(event, dict):
                    return
                kind = event.get("type")
                if outgoing and kind == "session.start":
                    self._configure(event.get("session") or {})
                elif not outgoing and kind == "session.started":
                    session = event.get("session") or {}
                    self._configure(session)
                    self._session_id = str(session.get("id") or self._session_id)
                    self._confirmed = True
                    if all(offset is None for offset in self._next_ms.values()):
                        self._epoch_ns = time.time_ns()
                        self._started_mono = time.monotonic()
                        now_ms = 0
                elif not outgoing and kind == "session.updated":
                    self._configure_backend(event.get("session") or {})
                elif outgoing and kind == "session.input_audio.append":
                    self._audio("user", event.get("audio", ""), now_ms)
                elif not outgoing and kind == "session.output_audio.delta":
                    self._audio("assistant", event.get("delta", ""), now_ms)
                elif not outgoing and kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
                    role = "user" if kind == "session.input_transcript.delta" else "assistant"
                    start, end = event.get("start_ms"), event.get("end_ms")
                    if isinstance(start, int) and isinstance(end, int):
                        self._state.transcript(role, str(event.get("delta", "")), start, end)
                elif not outgoing and kind in ("session.usage.updated", "session.closed"):
                    usage = (event.get("usage") or {}).get("seconds")
                    if (
                        isinstance(usage, (int, float))
                        and not isinstance(usage, bool)
                        and math.isfinite(usage)
                        and usage >= 0
                    ):
                        self._usage_seconds = float(usage)
                elif not outgoing and kind == "error":
                    self._error_code = str((event.get("error") or {}).get("code", "unknown"))[:200]
                terminal = kind in ("session.closed", "_dd.transport_closed") and not outgoing
                # Only the current socket owns the tracker. A retired socket may close after reconnect.
                if self._generation == self.capture_context.generation and (
                    terminal
                    or kind
                    in (
                        "session.started",
                        "session.delegation.created",
                        "response.event",
                        "response.item.create",
                        "error",
                    )
                ):
                    try:
                        if self._delegation_enabled():
                            self._observe_delegation(event, kind, outgoing, now_ms, terminal, backend_ready)
                        elif self.capture_context.delegations is not None:
                            self.capture_context.delegations.finish(interrupted=True)
                    except Exception:
                        log.debug("Error observing OpenAI Live delegation", exc_info=True)
                if terminal:
                    self._close_reason = str(event.get("reason") or "transport_closed")[:200]
                    self._flush_remainders()
                    self._closed = True
                turns = self._state.advance(now_ms, close=terminal)
                for turn in turns:
                    metadata: dict[str, Any] = {
                        "session_id": self._session_id,
                        "model": self._model,
                        "epoch_ns": self._epoch_ns,
                        "session_start_confirmed": self._confirmed,
                        "capture_gaps_cumulative": self._capture_gaps,
                        "audio_sample_rate_hz": self._rate,
                        "audio_format_supported": self._audio_supported,
                        "timing_basis": "estimated_sdk_transport",
                    }
                    if self._close_reason is not None:
                        metadata["session_close_reason"] = self._close_reason
                    if self._error_code is not None:
                        metadata["last_session_error_code"] = self._error_code
                    if self._usage_seconds is not None:
                        metadata["voice_usage_seconds_cumulative"] = self._usage_seconds
                    if any(self._padded_bytes.values()):
                        metadata["audio_padding_bytes"] = dict(self._padded_bytes)
                    ready.append((turn, metadata))
            except Exception:
                self._capture_gaps += 1
                log.debug("Error capturing Live event", exc_info=True)
        # Span processors and user callbacks run outside the session lock.
        # Emit the final voice window first so delegations can link to it.
        for turn, metadata in ready:
            try:
                self._emit(turn, metadata)
            except Exception:
                log.debug("Error emitting Live audio turn", exc_info=True)

        for tracker, record in backend_ready:
            try:
                with self._lock:
                    link = tracker.handoff_link(record)
                self._emit_delegation(tracker.session_id, record, link)
            except Exception:
                log.debug("Error emitting OpenAI Live delegation", exc_info=True)

    def _delegation_enabled(self) -> bool:
        return (
            self._llmobs_service is not None
            and bool(getattr(self._integration, "llmobs_enabled", False))
            and getattr(get_llmobs_service(), "_instance", None) is self._llmobs_service
        )

    def _observe_delegation(
        self,
        event: dict[str, Any],
        kind: Any,
        outgoing: bool,
        now_ms: int,
        terminal: bool,
        ready: list[tuple[DelegationTracker, Delegation]],
    ) -> None:
        tracker = self.capture_context.delegations
        if not outgoing and kind == "session.started":
            session = event.get("session")
            session_id = session.get("id") if isinstance(session, dict) else None
            if isinstance(session_id, str) and 0 < len(session_id) <= 256:
                if tracker is None or tracker.session_id != session_id:
                    if tracker is not None:
                        ready.extend((tracker, record) for record in tracker.finish(interrupted=True))
                    tracker = DelegationTracker(
                        session_id,
                        self._epoch_ns if now_ms == 0 else None,
                        self._epoch_ns + now_ms * 1_000_000,
                        self._started_mono + now_ms / 1_000,
                    )
                    self.capture_context.delegations = tracker
                else:
                    tracker.resume()
                    for call_id, observed in self._unconfirmed_results.items():
                        tracker.tool_result_sent(call_id, tracker.observation_ns(observed))
            self._unconfirmed_results.clear()
        if tracker is None:
            return
        if terminal:
            interrupted = kind != "session.closed" or event.get("reason") in ("connection_lost", "expired")
            ready.extend((tracker, record) for record in tracker.finish(interrupted=interrupted))
        elif not self._confirmed and outgoing and kind == "response.item.create":
            # The SDK may flush a tool result before session.started on the new
            # socket. Save only its identity until the provider confirms continuity.
            if (call_id := tool_result_id(event)) and tracker.tracks_tool_call(call_id):
                self._unconfirmed_results.setdefault(call_id, time.monotonic())
        elif self._confirmed and tracker.session_id == self._session_id and isinstance(kind, str):
            tracker.observe(event, kind, outgoing, tracker.observation_ns(time.monotonic()), self._backend_model)

    def _emit_delegation(self, session_id: str, record: Delegation, link: Optional[_SpanLink]) -> None:
        if not self._delegation_enabled():
            return
        responses = list(record.responses.values())
        last = max(responses, key=lambda response: response.end_ns, default=None)
        metadata: dict[str, Any] = {
            "delegation_id": record.id,
            "delegation_target": "responses",
            "response_count": len(responses),
            "completed_responses": sum(response.status == "completed" for response in responses),
            "failed_responses": sum(response.status == "failed" for response in responses),
            "tool_count": len(record.tools),
            "pending_tool_results": record.waiting_for_tools,
            "partial": record.partial,
            "timing_basis": "sdk_transport",
        }
        if record.offset_ms is not None:
            metadata["delegation_offset_ms"] = record.offset_ms
        if record.first_backend_ns is not None:
            metadata["first_backend_event_ms"] = (record.first_backend_ns - record.start_ns) / 1_000_000
        if record.last_terminal_ns is not None:
            metadata["last_response_end_ms"] = (record.last_terminal_ns - record.start_ns) / 1_000_000
        if record.error_code:
            metadata["error_code"] = record.error_code
        if record.truncated:
            metadata["collection_limit"] = "delegation_capture_budget"
        if last is not None:
            metadata["last_response_status"] = last.status
            if last.model:
                metadata["backend_model"] = last.model
                metadata["backend_model_source"] = "response"
        if "backend_model" not in metadata and record.configured_model:
            metadata["backend_model"] = record.configured_model
            metadata["backend_model_source"] = "session"
        if record.tools:
            metadata["tools"] = list(record.tools.values())
        links = [link] if link else []
        if self.capture_context.parent_link is not None:
            links.append(self.capture_context.parent_link)
        items: list[dict[str, Any]] = [
            {
                "name": "OpenAI Live delegation",
                "kind": "workflow",
                "start_ns": record.start_ns,
                "duration": record.end_ns - record.start_ns,
                "metadata": metadata,
                "span_links": links or None,
                "error": bool(record.error_code) or (last is not None and last.status == "failed"),
            }
        ]
        for response in responses:
            response_meta: dict[str, Any] = {
                "delegation_id": record.id,
                "response_id": response.id,
                "response_status": response.status,
                "partial": not response.terminal,
                "timing_basis": "sdk_transport",
            }
            if response.error_code:
                response_meta["error_code"] = response.error_code
            if response.finish_reason:
                response_meta["finish_reason"] = response.finish_reason
            if response.text_truncated:
                response_meta["collection_limit"] = "response_output_budget"
            items.append(
                {
                    "name": "OpenAI.createResponse",
                    "kind": "llm",
                    "start_ns": response.start_ns,
                    "duration": response.end_ns - response.start_ns,
                    "metadata": response_meta,
                    "metrics": response.metrics,
                    "model_name": response.model or None,
                    "output_messages": [{"role": "assistant", "content": response.output}] if response.output else None,
                    "error": response.status == "failed",
                }
            )
        self._emit_items(items, session_id)

    def _emit(self, turn: LiveTurn, observation: dict[str, Any]) -> None:
        if getpid() != self._pid or not self._integration.llmobs_enabled:
            return
        session_id = observation.pop("session_id")
        model = observation.pop("model")
        trace = turn.fixture(session_id, observation.pop("epoch_ns"))
        metadata = {**trace["metadata"], **observation}
        items = trace["spans"]
        for item in items:
            item["metadata"] = metadata
            item["model_name"] = model if item["kind"] == "llm" else None
        root = self._emit_items(items, session_id, voice=True)
        if root is not None:
            trace_id, span_id = root
            with self._lock:
                tracker = self.capture_context.delegations
                if tracker is not None and tracker.session_id == session_id:
                    tracker.record_window(
                        items[0]["start_ns"], items[0]["start_ns"] + items[0]["duration"], trace_id, span_id
                    )

    def _emit_items(
        self, items: list[dict[str, Any]], session_id: str, voice: bool = False
    ) -> Optional[tuple[str, str]]:
        if getpid() != self._pid or not self._integration.llmobs_enabled:
            return None
        token = _DD_LLMOBS_CONTEXTVAR.set(self._parent if voice else None)
        routing_token = _ROUTING_CONTEXTVAR.set(self._routing)
        previous = self._tracer.context_provider.active() if self._tracer is not None else None
        handles: list[tuple[Any, dict[str, Any]]] = []
        root = None
        try:
            if self._tracer is not None:
                self._tracer.context_provider.activate(self._apm_parent)
            for item in items:
                span = self._integration.trace(
                    item["name"].removeprefix("OpenAI."),
                    submit_to_llmobs=True,
                    activate=False,
                    instance=SimpleNamespace(_client=self._client),
                    parent_context=root if root is not None else self._apm_parent,
                )
                handles.append((span, item))
                span.start_ns = item["start_ns"]
                if item.get("error"):
                    span.error = 1
                parent_id: Optional[str] = str(root.span_id) if root is not None else None
                trace_id: Optional[str] = get_llmobs_trace_id(root) if root is not None else None
                _annotate_llmobs_span_data(
                    span,
                    name=item["name"],
                    kind=item["kind"],
                    session_id=session_id,
                    parent_id=parent_id,
                    trace_id=trace_id,
                    metadata=item["metadata"],
                    metrics=item.get("metrics"),
                    span_links=item.get("span_links"),
                    ml_app=self.capture_context.ml_app if not voice else None,
                    model_name=item.get("model_name"),
                    model_provider="openai" if item["kind"] == "llm" else None,
                    input_messages=item.get("input_messages"),
                    output_messages=item.get("output_messages"),
                    input_value=item.get("input_value"),
                    output_value=item.get("output_value"),
                )
                if root is None:
                    root = span
                    if not voice:
                        _DD_LLMOBS_CONTEXTVAR.set(root)
            if voice and root is not None:
                root_trace_id = get_llmobs_trace_id(root)
                if root_trace_id is not None:
                    return root_trace_id, str(root.span_id)
            return None
        finally:
            try:
                for span, item in reversed(handles):
                    try:
                        end_ns = item["start_ns"] + item["duration"]
                        if voice:
                            span.finish(finish_time=end_ns / 1e9)
                        else:
                            span._finish_ns(end_ns)
                    except Exception:
                        log.debug("Error finishing Live span", exc_info=True)
            finally:
                if self._tracer is not None:
                    self._tracer.context_provider.activate(previous)
                _ROUTING_CONTEXTVAR.reset(routing_token)
                _DD_LLMOBS_CONTEXTVAR.reset(token)
