import base64
import io
import math
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.llmobs._constants import AUDIO_FALLBACK_MARKER
from ddtrace.llmobs._integration_api import is_enabled
from ddtrace.llmobs._integrations.audio_utils import LLMOBS_AUDIO_INLINE_MAX_BYTES
from ddtrace.llmobs._integrations.audio_utils import format_audio_part_with_guard
from ddtrace.llmobs._integrations.audio_utils import g711_to_pcm16
from ddtrace.llmobs._integrations.audio_utils import pcm16_to_wav
from ddtrace.llmobs.types import AudioPart
from ddtrace.llmobs.types import Message


try:
    from typing import TypeGuard
except ImportError:
    from typing_extensions import TypeGuard  # Python < 3.10


# Leave room for the WAV header before base64 encoding.
RAW_AUDIO_LIMIT = LLMOBS_AUDIO_INLINE_MAX_BYTES * 3 // 4 - 44
MAX_TEXT = 100_000
_MIME_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/ogg", "flac": "audio/flac"}
_INPUT_MIME_TYPES = {"audio/mp3": "audio/mpeg", **{mime: mime for mime in _MIME_TYPES.values()}}


def bounded_text(value: Any) -> str:
    return value[:MAX_TEXT] if isinstance(value, str) else ""


def _nonnegative_number(value: Any) -> TypeGuard[Union[int, float]]:
    return type(value) in (int, float) and 0 <= value < math.inf


def audio_part(data: bytes, fmt: Any, mime: str = "") -> Optional[AudioPart]:
    if not data or len(data) > RAW_AUDIO_LIMIT:
        return None
    codec, _, rate = fmt.partition("_") if isinstance(fmt, str) else ("", "", "")
    # Some PCM format names express their codec and sample rate differently.
    if fmt == "pcm_s16le_16":
        codec, rate = "pcm", "16000"
    if codec == "pcm" and rate.isascii() and rate.isdigit() and len(rate) <= 5 and 8000 <= int(rate) <= 48000:
        if len(data) % 2:
            return None
        return format_audio_part_with_guard(pcm16_to_wav(data, int(rate)), "audio/wav")
    if fmt in ("ulaw_8000", "alaw_8000"):
        if len(data) > RAW_AUDIO_LIMIT // 2:
            return None
        chunk_size = 16 * 1024
        pcm = b"".join(
            g711_to_pcm16(data[start : start + chunk_size], codec) for start in range(0, len(data), chunk_size)
        )
        return format_audio_part_with_guard(pcm16_to_wav(pcm, 8000), "audio/wav")
    media_type = _MIME_TYPES.get(codec) or _INPUT_MIME_TYPES.get(mime)
    return format_audio_part_with_guard(data, media_type) if media_type else None


def _identify_mime(data: bytes) -> str:
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"ID3") or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    return ""


def _file_audio(file: Any, fmt: Any) -> Optional[AudioPart]:
    mime = ""
    if isinstance(file, tuple) and 2 <= len(file) <= 4:
        if len(file) >= 3 and isinstance(file[2], str):
            mime = file[2].lower()
        file = file[1]
    if isinstance(file, bytes):
        data = file
    elif type(file) is io.BytesIO or type(file) is io.BufferedReader:
        if not file.seekable() or file.closed:
            return None
        position = file.tell()
        try:
            # HTTPX seeks seekable multipart files back to byte zero.
            file.seek(0)
            data = file.read(RAW_AUDIO_LIMIT + 1)
        finally:
            file.seek(position)
    else:
        # Never read a pipe, custom file object, path, or remote URL.
        return None
    return audio_part(data, fmt, _identify_mime(data) or mime)


class SpeechCapture:
    def __init__(self) -> None:
        self.data = bytearray()
        self.overflow = False
        self.invalid = False
        self.input_text = ""
        self.text_truncated = False

    def audio(self, chunk: Any) -> None:
        if self.overflow or self.invalid:
            return
        if not isinstance(chunk, bytes):
            encoded = getattr(chunk, "audio_base_64", None)
            if not isinstance(encoded, str):
                return
            if len(encoded) > ((RAW_AUDIO_LIMIT - len(self.data) + 2) // 3) * 4:
                self.data.clear()
                self.overflow = True
                return
            try:
                chunk = base64.b64decode(encoded, validate=True)
            except ValueError:
                self.data.clear()
                self.invalid = True
                return
        if len(self.data) + len(chunk) > RAW_AUDIO_LIMIT:
            self.data.clear()
            self.overflow = True
        else:
            self.data.extend(chunk)

    def text(self, chunk: str) -> None:
        if isinstance(chunk, str) and not self.text_truncated:
            remaining = MAX_TEXT - len(self.input_text)
            self.input_text += chunk[:remaining]
            self.text_truncated = len(chunk) > remaining


def capture_speech(params: dict[str, Any]) -> Optional[SpeechCapture]:
    if is_enabled() and params.get("enable_logging") is not False:
        return SpeechCapture()
    return None


def _metadata(params: dict[str, Any], operation: str, response: dict[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {"operation": operation, "ttfa_eligible": False}
    for key in ("voice_id", "output_format", "language_code", "file_format", "timestamps_granularity"):
        value = params.get(key)
        if isinstance(value, str):
            metadata[key] = value[:256]
    for key in ("diarize", "tag_audio_events", "use_multi_channel", "webhook"):
        value = params.get(key)
        if isinstance(value, bool):
            metadata[key] = value
    headers = response.get("headers", {})
    for key in ("request-id", "transcription-id"):
        if headers.get(key):
            metadata[key.replace("-", "_")] = headers[key][:256]
    character_cost = headers.get("character-cost", "")
    if character_cost.isascii() and character_cost.isdigit() and len(character_cost) <= 16:
        metadata["character_cost"] = int(character_cost)
    return metadata


def speech_span_data(params: dict[str, Any], operation: str, response: Any) -> dict[str, Any]:
    response = response or {}
    metadata = _metadata(params, operation, response)
    model = params.get("model_id")
    is_tts = operation.startswith("text_to_speech.")
    attributes: dict[str, Any] = {
        "kind": "llm",
        "name": "elevenlabs " + ("text to speech" if is_tts else "speech to text"),
        "model_provider": "elevenlabs",
        "model_name": model if isinstance(model, str) else None,
        "metadata": metadata,
    }
    if "complete" in response and not response["complete"]:
        metadata["stream_incomplete"] = True
    if "first_audio_seconds" in response:
        metadata["time_to_first_audio_seconds"] = response["first_audio_seconds"]
    result = response.get("data")
    recording_enabled = params.get("enable_logging") is not False
    if is_tts:
        capture = response.get("capture")
        if capture is None and result is not None and recording_enabled:
            capture = SpeechCapture()
            capture.audio(result)
        fmt = params.get("output_format")
        mime = response.get("headers", {}).get("content-type", "").partition(";")[0].strip()
        input_text = capture.input_text if operation.endswith("convert_realtime") and capture else params.get("text")
        if recording_enabled and isinstance(input_text, str):
            attributes["input_messages"] = [Message(role="user", content=bounded_text(input_text))]
        if capture is not None:
            part = audio_part(bytes(capture.data), fmt, mime)
            if part is not None:
                attributes["output_messages"] = [Message(role="assistant", audio_parts=[part])]
            elif capture.overflow or capture.invalid or capture.data:
                attributes["output_messages"] = [Message(role="assistant", content=AUDIO_FALLBACK_MARKER)]
                metadata["audio_omitted"] = True
            if capture.text_truncated:
                metadata["input_text_truncated"] = True
        return attributes

    if params.get("remote_audio"):
        metadata["audio_source"] = "url"
    file = params.get("file")
    redaction = params.get("entity_redaction")
    capture_content = recording_enabled and (redaction is None or redaction is False or redaction is Ellipsis)
    if capture_content and file is not None and file is not Ellipsis:
        try:
            part = _file_audio(file, params.get("file_format"))
        except (OSError, ValueError):
            part = None
        if part is not None:
            attributes["input_messages"] = [Message(role="user", audio_parts=[part])]
        else:
            metadata["audio_omitted"] = True
            attributes["input_messages"] = [Message(role="user", content=AUDIO_FALLBACK_MARKER)]
    for key in ("transcription_id", "language_code"):
        value = getattr(result, key, None)
        if isinstance(value, str):
            metadata[key] = value[:256]
    for key in ("audio_duration_secs", "language_probability"):
        value = getattr(result, key, None)
        if _nonnegative_number(value):
            metadata[key] = value
    if params.get("webhook") is True:
        metadata["transcription_status"] = "submitted" if result is not None else "submission_incomplete"
        request_id = getattr(result, "request_id", None)
        if isinstance(request_id, str):
            metadata["request_id"] = request_id[:256]
        return attributes

    if capture_content:
        transcripts = getattr(result, "transcripts", None)
        if isinstance(transcripts, list):
            outputs = []
            channels = []
            remaining = MAX_TEXT
            for transcript in transcripts[:32]:
                text = getattr(transcript, "text", None)
                if not isinstance(text, str):
                    continue
                outputs.append(Message(role="assistant", content=text[:remaining]))
                remaining -= len(outputs[-1].get("content", ""))
                channels.append(getattr(transcript, "channel_index", None))
            if outputs:
                attributes["output_messages"] = outputs
                metadata["transcript_channel_indices"] = channels
        elif isinstance(text := getattr(result, "text", None), str):
            attributes["output_messages"] = [Message(role="assistant", content=bounded_text(text))]
    return attributes
