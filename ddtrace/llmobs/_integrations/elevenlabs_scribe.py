import base64
from collections import deque
from dataclasses import dataclass
import time
from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.internal.native._native import Context
from ddtrace.llmobs._integrations.audio_utils import LLMOBS_AUDIO_INLINE_MAX_BYTES
from ddtrace.llmobs._integrations.elevenlabs_speech import RAW_AUDIO_LIMIT
from ddtrace.llmobs._integrations.elevenlabs_speech import _nonnegative_number
from ddtrace.llmobs._integrations.elevenlabs_speech import audio_part
from ddtrace.llmobs._integrations.elevenlabs_speech import bounded_text
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs.types import AudioPart
from ddtrace.llmobs.types import Message


_MAX_PENDING = 8
_ERRORS = frozenset(
    (
        "error",
        "auth_error",
        "quota_exceeded",
        "transcriber_error",
        "unaccepted_terms",
        "unaccepted_terms_error",
        "rate_limited",
        "input_error",
        "invalid_request",
        "resource_exhausted",
        "session_time_limit_exceeded",
        "queue_overflow",
    )
)
_SEGMENT_OPERATION = "speech_to_text.realtime.segment"
_SESSION_OPERATION = "speech_to_text.realtime.session"
_FORMATS = {
    "pcm_8000": (8000, 2),
    "pcm_16000": (16000, 2),
    "pcm_22050": (22050, 2),
    "pcm_24000": (24000, 2),
    "pcm_44100": (44100, 2),
    "pcm_48000": (48000, 2),
    "ulaw_8000": (8000, 1),
}


@dataclass
class _Segment:
    start: int
    end: int
    text: str
    index: int
    provider_index: Optional[int]
    audio_offsets: Optional[tuple[int, int]]


class ScribeCapture:
    def __init__(self, integration: Any, options: dict[str, Any], parent: Any) -> None:
        self.integration = integration
        self.routing = get_routing_context()
        self.root = integration.trace(
            _SESSION_OPERATION,
            submit_to_llmobs=True,
            activate=False,
            parent_context=parent if parent is not None else Context(),
            llmobs_parent=integration.capture_context(),
            routing_context=self.routing,
        )
        self.app_session = get_llmobs_session_id(self.root)
        self.provider_session: Optional[str] = None
        self.model = bounded_text(options.get("model_id"))[:256]
        self.strategy = bounded_text(options.get("commit_strategy", "manual"))[:32]
        fmt = options.get("audio_format", "pcm_16000" if "url" in options else "")
        self.format = fmt if isinstance(fmt, str) else ""
        self.enrich = options.get("include_timestamps") is True or options.get("include_language_detection") is True
        self.capture_audio = options.get("enable_logging") is not False and not options.get("entity_redaction")
        self.capture_text = self.capture_audio
        self.bytes_sent = 0
        self.audio = bytearray()
        self.committed_audio: dict[int, AudioPart] = {}
        self.audio_budget = LLMOBS_AUDIO_INLINE_MAX_BYTES
        # Reserve the same space for the span envelope as other voice integrations.
        self.event_audio_budget = max(0, config._llmobs_event_size_limit - 8192)
        self.valid_audio_clock = True
        self.segment_start: Optional[int] = None
        self.segment_count = 0
        self.manual_start: Optional[int] = 0
        self.manual_boundaries = True
        self.manual_commit: Optional[tuple[int, Optional[int]]] = None
        self.pending: deque[_Segment] = deque()
        self.ordered_enrichment = True
        self.last_error: Optional[str] = None
        self.closed = False
        _annotate_llmobs_span_data(self.root, kind="llm", name="elevenlabs realtime transcription")

    def send(self, message: dict[str, Any]) -> None:
        if self.closed or message.get("message_type") != "input_audio_chunk":
            return
        now = time.time_ns()
        encoded = message.get("audio_base_64")
        if isinstance(encoded, str) and encoded:
            if self.segment_start is None:
                self.segment_start = now
            if self.capture_audio and self.valid_audio_clock and self.format in _FORMATS:
                try:
                    if len(encoded) > ((RAW_AUDIO_LIMIT + 2) // 3) * 4:
                        raise ValueError("audio chunk exceeds capture limit")
                    chunk = base64.b64decode(encoded, validate=True)
                    _, width = _FORMATS[self.format]
                    if len(chunk) % width:
                        raise ValueError("incomplete audio sample")
                except ValueError:
                    # After an unknown number of samples, provider offsets
                    # cannot be mapped to this buffer for the rest of the session.
                    self.valid_audio_clock = False
                    self.audio.clear()
                else:
                    self.bytes_sent += len(chunk)
                    overflow = len(self.audio) + len(chunk) - RAW_AUDIO_LIMIT
                    if overflow > 0:
                        del self.audio[:overflow]
                    self.audio.extend(chunk[-RAW_AUDIO_LIMIT:])
        if message.get("commit") is True and self.strategy == "manual" and self.manual_boundaries:
            if self.manual_commit is not None:
                # Multiple in-flight manual commits cannot be disambiguated
                # without IDs. Word timestamps remain usable.
                self.manual_boundaries = False
                self.segment_start = self.manual_commit[1] or self.segment_start
                self.manual_commit = None
            elif self.segment_start is not None or self.manual_start is None:
                self.manual_commit = (self.bytes_sent, self.segment_start)
                self.segment_start = None

    def receive(self, message: dict[str, Any]) -> None:
        if self.closed:
            return
        kind = message.get("message_type")
        if kind == "session_started":
            value = message.get("session_id")
            if isinstance(value, str):
                self.provider_session = value[:256]
            settings = message.get("config")
            if isinstance(settings, dict):
                fmt = settings.get("audio_format")
                if isinstance(fmt, str) and fmt != self.format:
                    if self.bytes_sent:
                        self.valid_audio_clock = False
                        self.audio.clear()
                    self.format = fmt
                if settings.get("num_channels", 1) != 1:
                    self.valid_audio_clock = False
                model = settings.get("model_id")
                if isinstance(model, str):
                    self.model = model[:256]
        elif kind == "committed_transcript":
            self._commit(message)
        elif kind == "committed_transcript_with_timestamps":
            self._timed_commit(message)
        elif isinstance(kind, str) and kind in _ERRORS:
            self.last_error = kind
        elif kind in ("commit_throttled", "insufficient_audio_activity"):
            # A rejected manual commit no longer identifies a valid boundary.
            if self.manual_commit is not None:
                self.segment_start = self.manual_commit[1] or self.segment_start
                self.manual_commit = None
            self.manual_boundaries = False

    def _commit(self, message: dict[str, Any]) -> None:
        text = message.get("text")
        if not isinstance(text, str):
            return
        now = time.time_ns()
        offsets = None
        if self.manual_commit is not None:
            end, start = self.manual_commit
            self.manual_commit = None
            rate, width = _FORMATS.get(self.format, (0, 0))
            if self.manual_start is not None and 0 < end - self.manual_start < 30 * rate * width:
                offsets = (self.manual_start, end)
            self.manual_start = end
        else:
            # An unsolicited server commit leaves the starting byte unknown.
            # The next single manual acknowledgement reestablishes it.
            self.manual_start = None
            start = self.segment_start
            self.segment_start = None
        if not text:
            return
        self.segment_count += 1
        index = message.get("segment_index")
        segment = _Segment(
            start or now,
            now,
            bounded_text(text),
            self.segment_count,
            index if type(index) is int else None,
            offsets,
        )
        if self.enrich and (self.ordered_enrichment or segment.provider_index is not None):
            if self.pending and segment.provider_index is None:
                # Without segment IDs a missing companion event shifts every
                # later pairing. Stop enriching unkeyed commits after ambiguity.
                self.ordered_enrichment = False
                self._flush()
            elif len(self.pending) == _MAX_PENDING:
                self._emit(self.pending.popleft())
            if self.ordered_enrichment or segment.provider_index is not None:
                self.pending.append(segment)
                return
        self._emit(segment)

    def _timed_commit(self, message: dict[str, Any]) -> None:
        index = message.get("segment_index")
        if type(index) is int:
            segment = next((item for item in self.pending if item.provider_index == index), None)
        else:
            segment = self.pending[0] if self.ordered_enrichment and len(self.pending) == 1 else None
        if segment is None:
            return
        if segment.provider_index is None and bounded_text(message.get("text")) != segment.text:
            # Text can reject a mismatch but never identifies a segment.
            self.ordered_enrichment = False
            self._flush()
            return
        self.pending.remove(segment)
        self._emit(segment, message)

    def _flush(self) -> None:
        while self.pending:
            self._emit(self.pending.popleft())

    def _clip(self, segment: _Segment, enriched: dict[str, Any]) -> tuple[Optional[AudioPart], Optional[str]]:
        if not self.capture_audio or not self.valid_audio_clock or self.format not in _FORMATS or not self.audio:
            return None, None
        rate, width = _FORMATS[self.format]
        start, end = segment.audio_offsets or (0, 0)
        source = "manual_commit"
        if not end:
            words = enriched.get("words")
            if not isinstance(words, list):
                return None, None
            duration = self.bytes_sent / (rate * width)
            positions = [(word.get("start"), word.get("end")) for word in words[:10_000] if isinstance(word, dict)]
            valid = [
                (a, b) for a, b in positions if _nonnegative_number(a) and _nonnegative_number(b) and a < b <= duration
            ]
            if not valid:
                return None, None
            start = int(min(a for a, _ in valid) * rate) * width
            end = int(max(b for _, b in valid) * rate) * width
            source = "word_timestamps"
        base = self.bytes_sent - len(self.audio)
        if base <= start < end <= self.bytes_sent:
            return audio_part(bytes(self.audio[start - base : end - base]), self.format), source
        return None, None

    def _metadata(self, operation: str) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "operation": operation,
            "transport": "websocket",
            "commit_strategy": self.strategy,
            "ttfa_eligible": False,
        }
        if self.format:
            metadata["input_audio_format"] = self.format[:32]
        if self.provider_session:
            metadata["provider_session_id"] = self.provider_session
        return metadata

    def _emit(self, segment: _Segment, enriched: Optional[dict[str, Any]] = None) -> None:
        span = self.integration.trace(
            _SEGMENT_OPERATION,
            submit_to_llmobs=True,
            activate=False,
            parent_context=self.root,
            llmobs_parent=self.root,
            routing_context=self.routing,
        )
        span.start_ns = segment.start
        try:
            metadata = self._metadata(_SEGMENT_OPERATION)
            metadata["segment_index"] = segment.index
            enriched = enriched or {}
            language = enriched.get("language_code")
            if isinstance(language, str):
                metadata["language_code"] = language[:32]
            part, source = self._clip(segment, enriched)
            # Media belongs on the connection model span. Keep a shared
            # encoded size budget across all committed clips in that span.
            if part:
                audio_size = len(part["content"])
                # Account for the part fields, list separators, and segment index.
                event_size = audio_size + len(part["mime_type"]) + len(str(segment.index)) + 40
                if audio_size <= self.audio_budget and event_size <= self.event_audio_budget:
                    self.committed_audio[segment.index] = part
                    self.audio_budget -= audio_size
                    self.event_audio_budget -= event_size
                    metadata["audio_timing_source"] = source
            if self.capture_audio and segment.index not in self.committed_audio:
                metadata["audio_omitted"] = True
            _annotate_llmobs_span_data(
                span,
                kind="workflow",
                name="elevenlabs realtime speech to text",
                session_id=self.app_session or self.provider_session,
                metadata=metadata,
                output_value=segment.text if self.capture_text else None,
            )
        finally:
            span.finish(finish_time=segment.end / 1e9)

    def finish(self, error: Optional[BaseException]) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._flush()
            metadata = self._metadata(_SESSION_OPERATION)
            metadata["committed_segments"] = self.segment_count
            if self.segment_start is not None or self.manual_commit is not None:
                metadata["uncommitted_audio"] = True
            if self.last_error or error is not None:
                self.root.error = 1
                metadata["error_type"] = self.last_error or type(error).__name__
            indices = sorted(self.committed_audio)
            if indices:
                metadata["audio_segment_indices"] = indices
            _annotate_llmobs_span_data(
                self.root,
                model_provider="elevenlabs",
                model_name=self.model or None,
                session_id=self.app_session or self.provider_session,
                metadata=metadata,
                input_messages=[Message(role="user", audio_parts=[self.committed_audio[i] for i in indices])]
                if indices
                else None,
            )
        finally:
            self.audio.clear()
            self.pending.clear()
            self.committed_audio.clear()
            self.root.finish()
