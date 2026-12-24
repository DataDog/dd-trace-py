import base64
import json
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from ddtrace.ext import SpanTypes
from ddtrace.internal.evp_proxy.constants import DEFAULT_EVP_EVENT_SIZE_LIMIT
from ddtrace.internal.utils.http import url_origin
from ddtrace.internal.utils.openai import openai_construct_message_from_streamed_chunks
from ddtrace.internal.utils.openai import openai_construct_tool_call_from_streamed_chunk
from ddtrace.llmobs._constants import IMAGE_FALLBACK_MARKER
from ddtrace.llmobs._constants import IMAGE_TOO_LARGE_MARKER
from ddtrace.llmobs._constants import PROMPT_MULTIMODAL
from ddtrace.llmobs._integrations.agent_manifest import MANUAL_FRAMEWORK_NAME
from ddtrace.llmobs._integrations.agent_manifest import MANUAL_MANIFEST_KEYS
from ddtrace.llmobs._integrations.agent_manifest import MAX_WIRE_DEPTH
from ddtrace.llmobs._integrations.agent_manifest import build_manual_agent_manifest
from ddtrace.llmobs._integrations.agent_manifest import is_number
from ddtrace.llmobs._integrations.agent_manifest import prune_empty
from ddtrace.llmobs._integrations.agent_manifest import wire_value
from ddtrace.llmobs._integrations.audio_utils import audio_mime_type_from_format
from ddtrace.llmobs._integrations.audio_utils import concat_base64_audio
from ddtrace.llmobs._integrations.audio_utils import format_audio_part
from ddtrace.llmobs._integrations.audio_utils import format_audio_part_with_guard
from ddtrace.llmobs._integrations.audio_utils import g711_to_pcm16
from ddtrace.llmobs._integrations.audio_utils import g711_variant
from ddtrace.llmobs._integrations.audio_utils import is_pcm16_audio_mime
from ddtrace.llmobs._integrations.audio_utils import is_renderable_audio_mime
from ddtrace.llmobs._integrations.audio_utils import pcm16_to_wav
from ddtrace.llmobs._integrations.audio_utils import realtime_audio_format_to_mime
from ddtrace.llmobs._integrations.utils import _capture_inline_image
from ddtrace.llmobs._integrations.utils import _encoded_image_len
from ddtrace.llmobs._integrations.utils import _extract_chat_template_from_instructions
from ddtrace.llmobs._integrations.utils import _extract_content_parts
from ddtrace.llmobs._integrations.utils import _inline_image_budget
from ddtrace.llmobs._integrations.utils import _normalize_prompt_variables
from ddtrace.llmobs._integrations.utils import _openai_parse_input_response_messages
from ddtrace.llmobs._integrations.utils import _openai_parse_output_response_messages
from ddtrace.llmobs._integrations.utils import capture_plain_text_tool_usage
from ddtrace.llmobs._integrations.utils import format_anthropic_tool_result_content
from ddtrace.llmobs._integrations.utils import format_image_part
from ddtrace.llmobs._integrations.utils import format_image_part_with_guard
from ddtrace.llmobs._integrations.utils import get_final_message_converse_stream_message
from ddtrace.llmobs._integrations.utils import get_messages_from_anthropic_content
from ddtrace.llmobs._integrations.utils import get_openai_server_tool_usage_metrics
from ddtrace.llmobs._integrations.utils import get_tool_definitions_from_anthropic_tools
from ddtrace.llmobs._integrations.utils import is_renderable_image_mime
from ddtrace.llmobs._integrations.utils import openai_get_metadata_from_response
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_chat
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_completion
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_response
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import get_llmobs_input_messages
from ddtrace.llmobs._utils import get_llmobs_input_prompt
from ddtrace.llmobs._utils import get_llmobs_metadata
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import safe_json
from tests.utils import override_global_config


def test_format_audio_part_from_bytes():
    """Raw bytes are base64-encoded into an AudioPart with the given mime type."""
    raw = b"\x00\x01\x02\x03"
    part = format_audio_part(raw, "audio/wav")
    assert part == {"mime_type": "audio/wav", "content": base64.b64encode(raw).decode("utf-8")}


def test_format_audio_part_from_base64_string():
    """An already-encoded base64 string is passed through unchanged."""
    part = format_audio_part("AAECAw==", "audio/mp3")
    assert part == {"mime_type": "audio/mp3", "content": "AAECAw=="}


def test_format_image_part_from_bytes():
    """Raw bytes are base64-encoded into an ImagePart with the given mime type."""
    raw = b"\x00\x01\x02\x03"
    part = format_image_part(raw, "image/png")
    assert part == {"mime_type": "image/png", "content": base64.b64encode(raw).decode("utf-8")}


def test_format_image_part_from_base64_string():
    """An already-encoded base64 string is passed through unchanged."""
    part = format_image_part("AAECAw==", "image/jpeg")
    assert part == {"mime_type": "image/jpeg", "content": "AAECAw=="}


def _data_url(b64, mime_type="image/png"):
    return f"data:{mime_type};base64,{b64}"


# Just over the live budget, so the oversize tests exercise the configured value, not a literal.
_OVERSIZE_B64 = "A" * (_inline_image_budget() + 4)


def test_audio_mime_type_from_format():
    """OpenAI audio formats map to MIME types, falling back to audio/<format>."""
    assert audio_mime_type_from_format("wav") == "audio/wav"
    assert audio_mime_type_from_format("mp3") == "audio/mpeg"
    assert audio_mime_type_from_format("FLAC") == "audio/flac"
    assert audio_mime_type_from_format("opus") == "audio/opus"
    assert audio_mime_type_from_format("  MP3 ") == "audio/mpeg"  # whitespace + case insensitive
    assert audio_mime_type_from_format("") == "audio/wav"


def test_extract_content_parts_collects_audio():
    """Captured input_audio becomes an AudioPart and leaves no '[audio]' text marker behind."""
    text, audio_parts, _ = _extract_content_parts(
        [
            {"type": "text", "text": "what is said here?"},
            {"type": "input_audio", "input_audio": {"data": "AAECAw==", "format": "mp3"}},
        ]
    )
    assert text == "what is said here?"
    assert audio_parts == [{"mime_type": "audio/mpeg", "content": "AAECAw=="}]


def test_extract_content_parts_multiple_audio_only():
    """A message with only input_audio parts captures each as an AudioPart and has empty text."""
    text, audio_parts, _ = _extract_content_parts(
        [
            {"type": "input_audio", "input_audio": {"data": "AAA=", "format": "wav"}},
            {"type": "input_audio", "input_audio": {"data": "BBB=", "format": "mp3"}},
        ]
    )
    assert text == ""
    assert audio_parts == [
        {"mime_type": "audio/wav", "content": "AAA="},
        {"mime_type": "audio/mpeg", "content": "BBB="},
    ]


def test_extract_content_parts_audio_marker_fallback_when_no_data():
    """When an input_audio part carries no data, fall back to the '[audio]' text marker."""
    text, audio_parts, _ = _extract_content_parts(
        [
            {"type": "text", "text": "listen:"},
            {"type": "input_audio", "input_audio": {"format": "wav"}},
        ]
    )
    assert text == "listen:\n[audio]"
    assert audio_parts == []


def test_format_image_part_with_guard_within_budget():
    """A renderable inline image within the cap is captured; a base64 string passes through unchanged."""
    assert format_image_part_with_guard("iVBORw0KGgo=", "image/png") == {
        "mime_type": "image/png",
        "content": "iVBORw0KGgo=",
    }
    # Inclusive at the cap, and the payload is captured whole (not truncated).
    part = format_image_part_with_guard("A" * 10, "image/png", max_bytes=10)
    assert part == {"mime_type": "image/png", "content": "A" * 10}


def test_format_image_part_with_guard_rejects_oversized():
    """Over the cap returns None, for an already-encoded string and for raw bytes alike."""
    assert format_image_part_with_guard("A" * 11, "image/png", max_bytes=10) is None
    # Raw bytes are sized once encoded (~4/3), so 9 raw bytes -> 12 encoded, over a 10-byte cap.
    assert format_image_part_with_guard(b"\x00" * 9, "image/png", max_bytes=10) is None
    assert format_image_part_with_guard(b"\x00" * 6, "image/png", max_bytes=10) is not None


def test_format_image_part_with_guard_sizes_non_ascii_by_bytes():
    """A non-ASCII str is sized by its UTF-8 bytes, not its character count.

    Real base64 is ASCII so the two agree, but sizing by len() would let a caller passing non-ASCII
    text through the guard understate its wire cost up to 4x and blow the per-event limit anyway.
    """
    four_byte_chars = "\U0001f600" * 3  # 3 chars, 12 UTF-8 bytes
    assert _encoded_image_len(four_byte_chars) == 12
    assert format_image_part_with_guard(four_byte_chars, "image/png", max_bytes=11) is None
    assert format_image_part_with_guard(four_byte_chars, "image/png", max_bytes=12) is not None


def test_format_image_part_with_guard_rejects_unrenderable_mime():
    """A non-image or unrenderable MIME type is not captured -- inline bytes the UI can't draw are waste,
    and this keeps caller-supplied mime strings from riding the span. Mirrors the audio guard.
    """
    assert format_image_part_with_guard("PHNjcmlwdD4=", "text/html") is None
    assert format_image_part_with_guard("PHN2Zz4=", "image/svg+xml") is None
    assert format_image_part_with_guard("QUJD", "") is None
    # The four renderable types (and Anthropic's whole media_type Literal) are accepted, case/space loose.
    for mime in ("image/png", "image/jpeg", "image/gif", "image/webp", "  IMAGE/PNG "):
        assert is_renderable_image_mime(mime), mime


def test_extract_content_parts_no_audio():
    """Text/image-only content yields no audio parts."""
    text, audio_parts, _ = _extract_content_parts(
        [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": "http://example.com/x.png"},
        ]
    )
    assert text == "hello\n[image]"
    assert audio_parts == []


def test_extract_content_parts_captures_inline_image():
    """An inline base64 data URL becomes an ImagePart and leaves no '[image]' text marker."""
    text, _, image_parts = _extract_content_parts(
        [
            {"type": "text", "text": "what is in this image?"},
            {"type": "image_url", "image_url": {"url": _data_url("AAECAw==")}},
        ]
    )
    assert text == "what is in this image?"
    assert image_parts == [{"mime_type": "image/png", "content": "AAECAw=="}]


def test_extract_content_parts_captures_inline_image_bare_string():
    """The URL may arrive as a bare string rather than the nested image_url.url object."""
    _, _, image_parts = _extract_content_parts(
        [{"type": "image_url", "image_url": _data_url("BBBB", mime_type="image/webp")}]
    )
    assert image_parts == [{"mime_type": "image/webp", "content": "BBBB"}]


def test_extract_content_parts_multiple_inline_images():
    """Each inline image is captured as its own part, preserving order and per-part mime type."""
    _, _, image_parts = _extract_content_parts(
        [
            {"type": "image_url", "image_url": {"url": _data_url("AAA=", mime_type="image/png")}},
            {"type": "image_url", "image_url": {"url": _data_url("BBB=", mime_type="image/jpeg")}},
        ]
    )
    assert image_parts == [
        {"mime_type": "image/png", "content": "AAA="},
        {"mime_type": "image/jpeg", "content": "BBB="},
    ]


def test_extract_content_parts_oversize_inline_image_keeps_marker_and_text():
    """An oversize inline image is dropped to a distinct marker; surrounding text is untouched."""
    text, _, image_parts = _extract_content_parts(
        [
            {"type": "text", "text": "describe this"},
            {"type": "image_url", "image_url": {"url": _data_url(_OVERSIZE_B64)}},
            {"type": "text", "text": "in one word"},
        ]
    )
    assert text == f"describe this\n{IMAGE_TOO_LARGE_MARKER}\nin one word"
    assert image_parts == []


def test_extract_content_parts_non_inline_image_keeps_generic_marker():
    """Remote URLs, missing URLs and malformed/non-image data URLs are not captured."""
    for image_url in (
        "https://example.com/x.png",
        {"url": "https://example.com/x.png"},
        {"url": "data:image/png;base64,"},  # no payload
        {"url": "data:image/png;base64,   \n "},  # whitespace-only payload
        {"url": "data:image/png;base64,not base64!!!<svg/>"},  # payload isn't base64
        {"url": "data:application/pdf;base64,AAA="},  # not an image
        {"url": "data:image/png,AAA="},  # not base64
        {"url": ""},
        {},
        None,
    ):
        text, _, image_parts = _extract_content_parts([{"type": "image_url", "image_url": image_url}])
        assert text == "[image]", image_url
        assert image_parts == [], image_url


def test_extract_content_parts_wrapped_base64_payload_is_normalized():
    """Whitespace used to wrap base64 across lines is stripped, not carried into the part."""
    _, _, image_parts = _extract_content_parts(
        [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA\nEC\nAw=="}}]
    )
    assert image_parts == [{"mime_type": "image/png", "content": "AAECAw=="}]


def test_extract_content_parts_data_url_variants_captured():
    """Extra media-type params, uppercase scheme and svg+xml are all still inline base64."""
    for url, expected_mime in (
        ("data:image/png;charset=utf-8;base64,AAA=", "image/png"),
        ("DATA:IMAGE/PNG;BASE64,AAA=", "image/png"),
        ("data:image/svg+xml;base64,AAA=", "image/svg+xml"),
    ):
        _, _, image_parts = _extract_content_parts([{"type": "image_url", "image_url": {"url": url}}])
        assert image_parts == [{"mime_type": expected_mime, "content": "AAA="}], url


def test_multiple_in_budget_images_can_still_exceed_the_event_size_limit():
    """Pins the known limit of a PER-IMAGE guard: it does not bound the event.

    Two images that each pass the guard still serialize past the per-event limit, at which point
    the writer drops the span's whole input and output. A cumulative per-request budget is the
    deliberate follow-up; this test exists so that gap cannot be mistaken for a guarantee.
    """
    half_budget_b64 = "A" * (_inline_image_budget() // 2)

    _, _, image_parts = _extract_content_parts(
        [
            {"type": "text", "text": "compare these"},
            {"type": "image_url", "image_url": {"url": _data_url(half_budget_b64)}},
            {"type": "image_url", "image_url": {"url": _data_url(half_budget_b64)}},
            {"type": "image_url", "image_url": {"url": _data_url(half_budget_b64)}},
        ]
    )
    assert len(image_parts) == 3
    assert len(safe_json(image_parts)) > DEFAULT_EVP_EVENT_SIZE_LIMIT


def test_capture_inline_image_rejects_oversize_at_every_scale():
    """Oversize inline images degrade to the marker whether barely or hugely over budget.

    Line-wrapped payloads must be measured after whitespace is stripped, so a wrapped image that
    fits once normalized is still captured.
    """
    assert _capture_inline_image(_data_url(_OVERSIZE_B64)) == (None, IMAGE_TOO_LARGE_MARKER)
    huge = _data_url("A" * (16 * _inline_image_budget()))
    assert _capture_inline_image(huge) == (None, IMAGE_TOO_LARGE_MARKER)

    wrapped = "\n".join(["A" * 76] * 8)  # MIME-style line wrapping, comfortably in budget
    part, marker = _capture_inline_image(_data_url(wrapped))
    assert marker is None
    assert part == {"mime_type": "image/png", "content": "A" * (76 * 8)}


def test_is_data_url_detects_scheme_after_long_leading_whitespace():
    """Leading whitespace of any length must not hide the scheme and let the payload reach text."""
    payload = "A" * 4096
    assert _capture_inline_image(_data_url(payload))[0] is not None  # unpadded still captures

    for pad in (" ", "\n" * 40, " \t\n" * 30):
        url = pad + _data_url(payload)
        # Whitespace defeats the regex's ^data: anchor, so this degrades to a marker rather than
        # being captured -- what matters is that the payload never reaches the text.
        assert _capture_inline_image(url) == (None, IMAGE_FALLBACK_MARKER), len(pad)
        text, _, _ = _extract_content_parts([{"type": "image_url", "image_url": {"url": url}}])
        assert payload not in text, len(pad)


def test_inline_image_budget_follows_configured_event_size_limit():
    """The guard must track DD_LLMOBS_EVENT_SIZE_BYTES, not a fixed 4 MiB.

    A lower configured limit means an image the fixed budget would admit is larger than the whole
    event allowance, so the writer would drop the span's entire input and output.
    """
    small = "A" * 200_000
    part, marker = _capture_inline_image(_data_url(small))
    assert marker is None and part is not None

    with override_global_config(dict(_llmobs_event_size_limit=100_000)):
        part, marker = _capture_inline_image(_data_url(small))
        assert (part, marker) == (None, IMAGE_TOO_LARGE_MARKER)


def test_oversize_marker_is_only_used_for_size():
    """The too-large marker must never stand in for another rejection reason.

    The shared guard also returns None for a bad mime or empty data; if the caller read size off
    that None, a customer would be told an image was too large when it never was.
    """
    for url in ("data:image/png;base64,", "data:application/pdf;base64,AAA=", "data:image/png,AAA="):
        assert _capture_inline_image(url)[1] == IMAGE_FALLBACK_MARKER, url


def test_capture_inline_image_never_leaks_unparsed_data_url_as_text():
    """Invariant: a data URL we cannot parse degrades to a marker, never to the raw payload.

    Leaking it would put the whole base64 blob in the message content — the bug this guards.
    """
    unparsable = "data:image/png;base64" + "A" * 64  # no "," separator
    part, marker = _capture_inline_image(unparsable)
    assert part is None
    assert marker == "[image]"
    _, _, image_parts = _extract_content_parts([{"type": "image_url", "image_url": {"url": unparsable}}])
    assert image_parts == []


def test_realtime_audio_format_to_mime_legacy_strings():
    """Legacy string realtime formats map to MIME types."""
    assert realtime_audio_format_to_mime("pcm16") == "audio/pcm"
    assert realtime_audio_format_to_mime("pcm") == "audio/pcm"
    assert realtime_audio_format_to_mime("g711_ulaw") == "audio/pcmu"
    assert realtime_audio_format_to_mime("g711_alaw") == "audio/pcma"
    assert realtime_audio_format_to_mime("wav") == "audio/wav"
    assert realtime_audio_format_to_mime("") == ""
    assert realtime_audio_format_to_mime(None) == ""


def test_realtime_audio_format_to_mime_object_form():
    """The newer discriminated-union object form carries a MIME type in its ``type`` field."""
    assert realtime_audio_format_to_mime(SimpleNamespace(type="audio/pcm")) == "audio/pcm"
    assert realtime_audio_format_to_mime({"type": "audio/pcmu"}) == "audio/pcmu"
    assert realtime_audio_format_to_mime({"type": "AUDIO/WAV"}) == "audio/wav"


def test_is_renderable_audio_mime():
    """Raw PCM family formats are not renderable; common encoded formats are."""
    assert is_renderable_audio_mime("audio/wav")
    assert is_renderable_audio_mime("audio/mpeg")
    assert not is_renderable_audio_mime("audio/pcm")
    assert not is_renderable_audio_mime("audio/pcmu")
    assert not is_renderable_audio_mime("audio/pcma")
    assert not is_renderable_audio_mime("")


def test_concat_base64_audio():
    """Base64 chunks are decoded then concatenated at the byte level."""
    chunk1 = base64.b64encode(b"\x00\x01").decode("utf-8")
    chunk2 = base64.b64encode(b"\x02\x03\x04").decode("utf-8")
    assert concat_base64_audio([chunk1, chunk2]) == b"\x00\x01\x02\x03\x04"
    assert concat_base64_audio([]) == b""
    # Invalid chunks are skipped rather than raising.
    assert concat_base64_audio([chunk1, "!!!notb64", chunk2]) == b"\x00\x01\x02\x03\x04"


def test_format_audio_part_with_guard_renderable():
    """A renderable format within budget yields an inline AudioPart."""
    raw = b"\x00\x01\x02\x03"
    part = format_audio_part_with_guard(raw, "audio/wav")
    assert part == {"mime_type": "audio/wav", "content": base64.b64encode(raw).decode("utf-8")}


def test_format_audio_part_with_guard_non_renderable():
    """Raw PCM is not renderable, so no inline AudioPart is emitted."""
    assert format_audio_part_with_guard(b"\x00\x01\x02\x03", "audio/pcm") is None


def test_format_audio_part_with_guard_oversize():
    """Audio over the byte budget is dropped to respect the per-span-event size limit."""
    assert format_audio_part_with_guard(b"\x00" * 100, "audio/wav", max_bytes=10) is None


def test_format_audio_part_with_guard_uses_encoded_size():
    """The guard measures base64-encoded size: 8 raw bytes -> 12 encoded, over a 10-byte budget."""
    # Under the budget by raw size (8 <= 10) but over once base64-encoded (12 > 10) -> dropped.
    assert format_audio_part_with_guard(b"\x00" * 8, "audio/wav", max_bytes=10) is None


def test_g711_variant():
    """G.711 MIME types resolve to their companding variant; others are None."""
    assert g711_variant("audio/pcmu") == "ulaw"
    assert g711_variant("audio/g711_ulaw") == "ulaw"
    assert g711_variant("audio/pcma") == "alaw"
    assert g711_variant("audio/g711_alaw") == "alaw"
    assert g711_variant("AUDIO/PCMU") == "ulaw"
    assert g711_variant("audio/pcm") is None
    assert g711_variant("") is None


def test_g711_to_pcm16_decodes():
    """G.711 bytes decode to little-endian PCM16 (2 bytes/sample) with the standard zero values."""
    import struct

    # μ-law 0xFF and A-law 0xD5 are the encodings of (near-)silence.
    assert struct.unpack("<h", g711_to_pcm16(b"\xff", "ulaw"))[0] == 0
    assert struct.unpack("<h", g711_to_pcm16(b"\xd5", "alaw"))[0] == 8
    # One output sample (2 bytes) per input byte; μ-law and A-law differ for the same byte.
    assert len(g711_to_pcm16(b"\x01\x02\x03", "ulaw")) == 6
    assert g711_to_pcm16(b"\x12\x34", "ulaw") != g711_to_pcm16(b"\x12\x34", "alaw")


def test_format_audio_part_with_guard_empty():
    """No audio bytes yields no AudioPart."""
    assert format_audio_part_with_guard(b"", "audio/wav") is None


def test_is_pcm16_audio_mime():
    """PCM16 mime types are recognized; G.711 and encoded formats are not."""
    assert is_pcm16_audio_mime("audio/pcm")
    assert is_pcm16_audio_mime("audio/pcm16")
    assert is_pcm16_audio_mime("audio/l16")
    assert is_pcm16_audio_mime("AUDIO/PCM")
    assert not is_pcm16_audio_mime("audio/pcmu")
    assert not is_pcm16_audio_mime("audio/wav")
    assert not is_pcm16_audio_mime("")


def test_pcm16_to_wav_wraps_in_container():
    """pcm16_to_wav prepends a valid RIFF/WAVE header and preserves the PCM payload losslessly."""
    import io
    import wave

    pcm = b"\x01\x02\x03\x04\x05\x06\x07\x08"
    wav_bytes = pcm16_to_wav(pcm, sample_rate=24000, channels=1)
    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes[8:12] == b"WAVE"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        assert wav_file.getframerate() == 24000
        assert wav_file.readframes(wav_file.getnframes()) == pcm


def test_chat_streamed_output_does_not_leak_tool_results_into_input(tracer):
    """Regression: the streamed-output branch must use its own tool_results, not the input loop's.

    ReAct content in a streamed output previously appended to the last input message's tool_results
    list (the variable was discarded with ``_`` and a stale value leaked through), corrupting input.
    """
    react = "Action: search\nAction Input: weather\nObservation: {}"
    kwargs = {"messages": [{"role": "user", "content": react.format("from-input")}]}
    streamed_output = [{"role": "assistant", "content": react.format("from-output")}]
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        _annotate_llmobs_span_data(span, kind="llm")  # route input/output as messages, as the integration does
        openai_set_meta_tags_from_chat(span, kwargs, streamed_output)
        input_messages = get_llmobs_input_messages(span)

    assert len(input_messages) == 1
    tool_results = input_messages[0].get("tool_results", [])
    assert len(tool_results) == 1
    assert tool_results[0]["result"] == "from-input"


@pytest.mark.parametrize(
    "content,expected_name,expected_arguments,expected_observation",
    [
        ("Action: search\nAction Input: weather", "search", {"value": "weather"}, None),
        (
            'Thought: look it up\nAction: **search**\nAction Input: `{"q": "paris"}`\nObservation: sunny',
            "search",
            {"q": "paris"},
            "sunny",
        ),
        ('Action 1: calc\nAction 1 Input 1: "2+2"\nObservation: 4', "calc", {"value": "2+2"}, "4"),
        ("Action:  search \n\n Action Input:\n  weather\nObservation: done", "search", {"value": "weather"}, "done"),
        (
            "Action: first\nAction Input: a\nObservation: 1\nAction: second\nAction Input: b",
            "first",
            {"value": "a"},
            "1\nAction: second\nAction Input: b",
        ),
    ],
)
def test_capture_plain_text_tool_usage_parses_react_content(
    tracer, content, expected_name, expected_arguments, expected_observation
):
    tool_calls, tool_results = [], []
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        capture_plain_text_tool_usage(tool_calls, tool_results, content, span, is_input=True)

    assert [(call["name"], call["arguments"]) for call in tool_calls] == [(expected_name, expected_arguments)]
    assert [result["result"] for result in tool_results] == ([expected_observation] if expected_observation else [])


@pytest.mark.parametrize(
    "content",
    [
        "Action: search but no input",
        "Action Input: weather",
        "no markers at all",
    ],
)
def test_capture_plain_text_tool_usage_ignores_non_react_content(tracer, content):
    tool_calls, tool_results = [], []
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        capture_plain_text_tool_usage(tool_calls, tool_results, content, span, is_input=True)

    assert tool_calls == []
    assert tool_results == []


@pytest.mark.parametrize(
    "content",
    [
        "Action:" + " " * 3_000,
        "Action:" + "\n" * 3_000 + "x",
        "Action: " * 5_000,
        "Action" + " " * 60_000,
    ],
    ids=["action-colon-spaces", "action-colon-newlines-text", "repeated-action-colon", "action-spaces"],
)
def test_capture_plain_text_tool_usage_stays_fast_on_crafted_content(tracer, content):
    tool_calls, tool_results = [], []
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        start = time.monotonic()
        capture_plain_text_tool_usage(tool_calls, tool_results, content, span, is_input=True)
        elapsed = time.monotonic() - start

    assert tool_calls == []
    assert elapsed < 1.0


def _chat_choice(finish_reason, content="hi"):
    return SimpleNamespace(message=SimpleNamespace(role="assistant", content=content), finish_reason=finish_reason)


class TestOpenAIFinishReasonMetadata:
    """finish_reason must reach span metadata so content-filtered responses are distinguishable.

    A content-filtered chat completion is a successful (200) response whose content is empty, so
    without the finish_reason it is indistinguishable from a model that simply returned nothing.
    """

    def _metadata_from_chat(self, tracer, response):
        with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
            _annotate_llmobs_span_data(span, kind="llm")
            openai_set_meta_tags_from_chat(span, {"messages": [{"role": "user", "content": "hi"}]}, response)
            return get_llmobs_metadata(span)

    def test_chat_content_filter(self, tracer):
        response = SimpleNamespace(choices=[_chat_choice("content_filter", content=None)])
        assert self._metadata_from_chat(tracer, response)["finish_reason"] == "content_filter"

    def test_chat_stop(self, tracer):
        response = SimpleNamespace(choices=[_chat_choice("stop")])
        assert self._metadata_from_chat(tracer, response)["finish_reason"] == "stop"

    def test_chat_multiple_choices_comma_joined(self, tracer):
        """n > 1 stays a single string key, comma-joined in choice order."""
        response = SimpleNamespace(choices=[_chat_choice("stop"), _chat_choice("content_filter")])
        assert self._metadata_from_chat(tracer, response)["finish_reason"] == "stop,content_filter"

    def test_chat_streamed(self, tracer):
        streamed = [{"role": "assistant", "content": "", "finish_reason": "content_filter"}]
        assert self._metadata_from_chat(tracer, streamed)["finish_reason"] == "content_filter"

    def test_chat_absent_when_not_reported(self, tracer):
        response = SimpleNamespace(choices=[_chat_choice(None)])
        assert "finish_reason" not in self._metadata_from_chat(tracer, response)

    def test_chat_no_response_leaves_metadata_clean(self, tracer):
        assert "finish_reason" not in self._metadata_from_chat(tracer, None)

    def test_completion(self, tracer):
        response = SimpleNamespace(choices=[SimpleNamespace(text="", finish_reason="content_filter")])
        with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
            _annotate_llmobs_span_data(span, kind="llm")
            openai_set_meta_tags_from_completion(span, {"prompt": "hi"}, response)
            assert get_llmobs_metadata(span)["finish_reason"] == "content_filter"

    def test_completion_streamed(self, tracer):
        streamed = [{"text": "", "finish_reason": "content_filter"}]
        with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
            _annotate_llmobs_span_data(span, kind="llm")
            openai_set_meta_tags_from_completion(span, {"prompt": "hi"}, streamed)
            assert get_llmobs_metadata(span)["finish_reason"] == "content_filter"

    def test_response_api_incomplete_details(self):
        """The responses API reports the same signal under incomplete_details.reason."""
        response = SimpleNamespace(incomplete_details=SimpleNamespace(reason="content_filter"))
        assert openai_get_metadata_from_response(response)["finish_reason"] == "content_filter"

    def test_response_api_completed(self):
        response = SimpleNamespace(incomplete_details=None)
        assert "finish_reason" not in openai_get_metadata_from_response(response)


def test_basic_functionality():
    """Test basic variable replacement with multiple instructions and roles."""
    instructions = [
        {
            "role": "developer",
            "content": [{"text": "Be helpful"}],
        },
        {
            "role": "user",
            "content": [{"text": "Hello John, your email is john@example.com"}],
        },
    ]
    variables = {
        "name": "John",
        "email": "john@example.com",
    }

    result = _extract_chat_template_from_instructions(instructions, variables)

    assert len(result) == 2
    assert result[0]["role"] == "developer"
    assert result[0]["content"] == "Be helpful"
    assert result[1]["role"] == "user"
    assert result[1]["content"] == "Hello {{name}}, your email is {{email}}"


def test_overlapping_values_and_partial_matches():
    """Test longest-first matching for overlaps and partial word matches."""
    # Test 1: Overlapping values - longest should win
    instructions = [
        {
            "role": "user",
            "content": [{"text": "The phrase is: AI is cool"}],
        }
    ]
    variables = {"short": "AI", "long": "AI is cool"}
    result = _extract_chat_template_from_instructions(instructions, variables)
    assert result[0]["content"] == "The phrase is: {{long}}"

    # Test 2: Partial word matches should work (e.g., "test" inside "testing")
    instructions = [
        {
            "role": "user",
            "content": [{"text": "We are testing the feature"}],
        }
    ]
    variables = {"action": "test"}
    result = _extract_chat_template_from_instructions(instructions, variables)
    assert result[0]["content"] == "We are {{action}}ing the feature"


def test_special_characters_and_escaping():
    """Test that special characters are handled correctly."""
    instructions = [
        {
            "role": "user",
            "content": [{"text": "The price is $99.99 (plus $5.00 tax)"}],
        }
    ]
    variables = {"price": "$99.99", "tax": "$5.00"}

    result = _extract_chat_template_from_instructions(instructions, variables)

    assert result[0]["content"] == "The price is {{price}} (plus {{tax}} tax)"


def test_empty_and_edge_cases():
    """Test empty variables, empty values, and malformed instructions."""
    # Empty variables dict
    instructions = [{"role": "user", "content": [{"text": "No variables"}]}]
    result = _extract_chat_template_from_instructions(instructions, {})
    assert result[0]["content"] == "No variables"

    # Empty variable values are skipped
    instructions = [{"role": "user", "content": [{"text": "Hello world"}]}]
    result = _extract_chat_template_from_instructions(instructions, {"empty": "", "greeting": "Hello"})
    assert result[0]["content"] == "{{greeting}} world"

    # Instructions without role or content are skipped
    instructions = [
        {"content": [{"text": "No role"}]},
        {"role": "developer", "content": []},
        {"role": "user", "content": [{"text": "Valid"}]},
    ]
    result = _extract_chat_template_from_instructions(instructions, {})
    assert len(result) == 1
    assert result[0]["role"] == "user"


def test_response_input_text_objects():
    """Test handling of ResponseInputText objects with .text attribute."""

    class ResponseInputText:
        def __init__(self, text):
            self.text = text

    instructions = [
        {
            "role": "user",
            "content": [
                {"text": "Part one "},
                {"text": "Question: What is AI?"},
            ],
        }
    ]
    variables = {"question": ResponseInputText("What is AI?")}

    # Normalize variables before extraction (as done in openai_set_meta_tags_from_response)
    normalized_vars = _normalize_prompt_variables(variables)
    result = _extract_chat_template_from_instructions(instructions, normalized_vars)

    # Also tests that multiple content items are concatenated
    assert result[0]["content"] == "Part one Question: {{question}}"


def test_normalize_prompt_variables():
    """Test normalization of complex variable types."""

    class ResponseInputText:
        def __init__(self, text):
            self.text = text

    class ResponseInputImage:
        def __init__(self, image_url=None, file_id=None):
            self.type = "input_image"
            self.image_url = image_url
            self.file_id = file_id

    class ResponseInputFile:
        def __init__(self, file_url=None, file_id=None, filename=None, file_data=None):
            self.type = "input_file"
            self.file_url = file_url
            self.file_id = file_id
            self.filename = filename
            self.file_data = file_data

    variables = {
        "plain_string": "hello",
        "text_obj": ResponseInputText("world"),
        "image_url": ResponseInputImage(image_url="https://example.com/img.png"),
        "image_file": ResponseInputImage(file_id="file-123"),
        "image_fallback": ResponseInputImage(),
        "file_url": ResponseInputFile(file_url="https://example.com/doc.pdf"),
        "file_name": ResponseInputFile(filename="report.pdf"),
        "file_data": ResponseInputFile(file_data="Some content"),
        "file_fallback": ResponseInputFile(),
    }

    result = _normalize_prompt_variables(variables)

    assert result["plain_string"] == "hello"
    assert result["text_obj"] == "world"
    assert result["image_url"] == "https://example.com/img.png"
    assert result["image_file"] == "file-123"
    assert result["image_fallback"] == "[image]"
    assert result["file_url"] == "https://example.com/doc.pdf"
    assert result["file_name"] == "report.pdf"
    assert result["file_data"] == "[file]"
    assert result["file_fallback"] == "[file]"


def test_output_image_generation_call_does_not_leak_base64():
    """A generated image's base64 result must not be stringified into the output message.

    Unhandled output item types fall back to str(item), which on the SDK's pydantic model
    renders every field value -- including a multi-megabyte result.
    """

    from openai.types.responses.response_output_item import ImageGenerationCall

    item = ImageGenerationCall(id="ig_1", type="image_generation_call", status="completed", result="A" * 8192)
    assert "A" * 64 in str(item)  # the leak this guards: pydantic str() renders every field value

    processed, _, _ = _openai_parse_output_response_messages([item])
    assert processed == [{"content": "[image]", "role": "assistant"}]


def test_output_computer_call_screenshot_does_not_leak_base64():
    """A computer-use screenshot keeps a remote reference but never an inline data URL."""

    class Screenshot:
        def __init__(self, image_url=None, file_id=None):
            self.type = "computer_screenshot"
            self.image_url = image_url
            self.file_id = file_id

    class ComputerCallOutput:
        def __init__(self, output):
            self.type = "computer_call_output"
            self.output = output

    inline, _, _ = _openai_parse_output_response_messages([ComputerCallOutput(Screenshot(_data_url("A" * 8192)))])
    # role=user mirrors function_call_output: a tool result supplied to the model, not its own output.
    assert inline == [{"content": "[image]", "role": "user"}]

    remote, _, _ = _openai_parse_output_response_messages(
        [ComputerCallOutput(Screenshot(image_url="https://example.com/shot.png"))]
    )
    assert remote == [{"content": "https://example.com/shot.png", "role": "user"}]


_HOSTED_TOOL_ITEMS = [
    (
        {
            "id": "ws_1",
            "type": "web_search_call",
            "status": "completed",
            "action": {
                "type": "search",
                "query": "JFK to LIS nonstop",
                "queries": ["JFK to LIS nonstop", "JFK LIS December"],
                "sources": [
                    {"type": "url", "url": "https://a.example", "title": "A"},
                    {"type": "url", "url": "https://b.example"},
                ],
            },
        },
        "web_search",
        {"type": "search", "query": "JFK to LIS nonstop", "queries": ["JFK to LIS nonstop", "JFK LIS December"]},
        {"status": "completed", "sources": [{"url": "https://a.example", "title": "A"}, {"url": "https://b.example"}]},
    ),
    (
        {"id": "ws_2", "type": "web_search_call", "status": "failed", "action": {"type": "search", "query": "q"}},
        "web_search",
        {"type": "search", "query": "q"},
        {"status": "failed"},
    ),
    (
        {
            "id": "fs_1",
            "type": "file_search_call",
            "status": "completed",
            "queries": ["refund policy"],
            "results": [{"file_id": "file_1", "filename": "policy.pdf", "score": 0.9, "text": "full chunk text"}],
        },
        "file_search",
        {"queries": ["refund policy"]},
        {"status": "completed", "results": [{"file_id": "file_1", "filename": "policy.pdf", "score": 0.9}]},
    ),
    (
        {"id": "fs_2", "type": "file_search_call", "status": "failed", "queries": ["q"], "results": None},
        "file_search",
        {"queries": ["q"]},
        {"status": "failed"},
    ),
    (
        {
            "id": "ci_1",
            "type": "code_interpreter_call",
            "status": "completed",
            "code": "print(1)",
            "container_id": "cntr_1",
            "outputs": [{"type": "logs", "logs": "1\n"}, {"type": "image", "url": "https://img.example"}],
        },
        "code_interpreter",
        {"code": "print(1)", "container_id": "cntr_1"},
        {"status": "completed", "outputs": ["1\n", IMAGE_FALLBACK_MARKER]},
    ),
    (
        {"id": "ci_2", "type": "code_interpreter_call", "status": "failed", "code": "1/0", "container_id": "cntr_1"},
        "code_interpreter",
        {"code": "1/0", "container_id": "cntr_1"},
        {"status": "failed"},
    ),
    (
        # Unknown action keys (e.g. a future page-text field) are dropped, not recorded.
        {
            "id": "ws_3",
            "type": "web_search_call",
            "status": "completed",
            "action": {"type": "open_page", "url": "https://a.example", "page_text": "full page body"},
        },
        "web_search",
        {"type": "open_page", "url": "https://a.example"},
        {"status": "completed"},
    ),
    (
        # Large stdout is capped so an oversized event cannot drop the span's whole input and output.
        {
            "id": "ci_3",
            "type": "code_interpreter_call",
            "status": "completed",
            "code": "print('x' * 10000)",
            "container_id": "cntr_1",
            "outputs": [{"type": "logs", "logs": "x" * 10000}],
        },
        "code_interpreter",
        {"code": "print('x' * 10000)", "container_id": "cntr_1"},
        {"status": "completed", "outputs": ["x" * 4096]},
    ),
]


@pytest.mark.parametrize("item,name,arguments,result", _HOSTED_TOOL_ITEMS)
@pytest.mark.parametrize("direction", ["output", "input"])
def test_openai_hosted_tool_call_and_result(item, name, arguments, result, direction):
    """Hosted tool items become a tool call plus its result, on output and when passed back as input."""
    if direction == "output":
        processed, tool_call_outputs, _ = _openai_parse_output_response_messages([item])
        assert tool_call_outputs == []  # no client-side tool span will consume a span link
    else:
        processed, tool_call_ids = _openai_parse_input_response_messages([item])
        assert tool_call_ids == []
    assert processed == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"name": name, "arguments": arguments, "tool_id": item["id"], "type": item["type"]}],
            "tool_results": [{"name": name, "result": safe_json(result), "tool_id": item["id"], "type": "tool_result"}],
        }
    ]


def test_openai_hosted_tool_call_from_sdk_object():
    """SDK response objects parse the same as the dict form."""
    from openai.types.responses import ResponseFunctionWebSearch

    item = ResponseFunctionWebSearch.model_validate(_HOSTED_TOOL_ITEMS[0][0])
    processed, _, _ = _openai_parse_output_response_messages([item])
    assert processed[0]["tool_calls"][0]["arguments"] == _HOSTED_TOOL_ITEMS[0][2]
    assert processed[0]["tool_results"][0]["result"] == safe_json(_HOSTED_TOOL_ITEMS[0][3])


def test_normalize_prompt_variables_inline_image_degrades_to_marker():
    """A prompt variable holding an inline data URL must not put base64 on the span.

    Prompt variables are a plain string map, so there is nowhere to attach an ImagePart; the marker
    keeps the payload off the event. Remote URLs and file_ids still keep their reference.
    """

    class ResponseInputImage:
        def __init__(self, image_url=None, file_id=None):
            self.type = "input_image"
            self.image_url = image_url
            self.file_id = file_id

    result = _normalize_prompt_variables(
        {
            "inline": ResponseInputImage(image_url=_data_url("A" * 4096)),
            "remote": ResponseInputImage(image_url="https://example.com/img.png"),
            "by_id": ResponseInputImage(file_id="file-123"),
        }
    )
    assert result["inline"] == "[image]"
    assert result["remote"] == "https://example.com/img.png"
    assert result["by_id"] == "file-123"


class _ResponseInputImage:
    def __init__(self, image_url=None, file_id=None):
        self.type = "input_image"
        self.image_url = image_url
        self.file_id = file_id


@pytest.mark.parametrize(
    "response",
    [
        None,
        SimpleNamespace(instructions=None, output=[]),
        SimpleNamespace(instructions=[], output=[]),
    ],
    ids=["no_response", "instructions_none", "instructions_empty"],
)
def test_prompt_variable_image_is_normalized_off_the_chat_template_path(tracer, response):
    """Regression: normalization must not depend on the chat_template path being taken.

    It used to run only when a response echoed instructions back AND a template could be built from
    them, so a failed request or an unechoed instruction left the raw data URL on the span.
    """
    payload = "A" * 4096
    kwargs = {"prompt": {"id": "pmpt-1", "variables": {"pic": _ResponseInputImage(image_url=_data_url(payload))}}}
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        _annotate_llmobs_span_data(span, kind="llm")
        openai_set_meta_tags_from_response(span, kwargs, response)
        serialized = safe_json(get_llmobs_input_prompt(span))

    assert payload not in serialized
    assert IMAGE_FALLBACK_MARKER in serialized


def test_prompt_variable_image_is_normalized_when_caller_supplies_template(tracer):
    """A caller-supplied template skips the extraction branch entirely.

    This is ordinary usage rather than an error path, so it was the widest instance of the leak:
    the branch that normalized variables was never reached when template was already set.
    """
    payload = "B" * 4096
    kwargs = {
        "prompt": {
            "id": "pmpt-1",
            "template": "describe {{pic}}",
            "variables": {"pic": _ResponseInputImage(image_url=_data_url(payload))},
        }
    }
    response = SimpleNamespace(instructions=[SimpleNamespace(role="user", content="describe")], output=[])
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        _annotate_llmobs_span_data(span, kind="llm")
        openai_set_meta_tags_from_response(span, kwargs, response)
        serialized = safe_json(get_llmobs_input_prompt(span))

    assert payload not in serialized
    assert IMAGE_FALLBACK_MARKER in serialized


def test_prompt_multimodal_tag_survives_normalization(tracer):
    """The multimodal tag reads the SDK object's type attr, which normalizing to strings discards.

    Pins the ordering: normalize after the check, never before.
    """
    kwargs = {"prompt": {"id": "pmpt-1", "variables": {"pic": _ResponseInputImage(image_url=_data_url("C" * 32))}}}
    with tracer.trace("openai.request", span_type=SpanTypes.LLM) as span:
        _annotate_llmobs_span_data(span, kind="llm")
        openai_set_meta_tags_from_response(span, kwargs, None)
        tags = get_llmobs_tags(span) or {}

    assert tags.get(PROMPT_MULTIMODAL) == "true"


def test_extract_chat_template_with_falsy_values():
    """Test that falsy but valid values (0, False) are preserved in template extraction."""

    instructions = [
        {
            "role": "user",
            "content": [
                {"text": "Count: 0, Flag: False, Empty: "},
            ],
        }
    ]
    variables = {"count": 0, "flag": False, "empty": ""}

    result = _extract_chat_template_from_instructions(instructions, variables)

    # 0 and False should be replaced with placeholders
    # Empty string should remain as-is (not replaceable through reverse-templating)
    assert result[0]["content"] == "Count: {{count}}, Flag: {{flag}}, Empty: "


class TestOpenAIParseInputResponseMessages:
    """Tests for _openai_parse_input_response_messages with both dict and SDK object inputs."""

    def test_dict_regular_message(self):
        messages = [{"role": "user", "content": "Hello"}]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "user"
        assert processed[0]["content"] == "Hello"
        assert tool_call_ids == []

    def test_dict_function_call(self):
        messages = [
            {
                "type": "function_call",
                "call_id": "call_abc",
                "name": "get_weather",
                "arguments": '{"location": "SF"}',
            }
        ]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "assistant"
        tc = processed[0]["tool_calls"][0]
        assert tc["tool_id"] == "call_abc"
        assert tc["name"] == "get_weather"
        assert tc["arguments"] == {"location": "SF"}
        assert tc["type"] == "function_call"

    def test_dict_function_call_output(self):
        messages = [
            {
                "type": "function_call_output",
                "call_id": "call_abc",
                "output": '{"temp": "72F"}',
            }
        ]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "user"
        tr = processed[0]["tool_results"][0]
        assert tr["tool_id"] == "call_abc"
        assert tr["result"] == '{"temp": "72F"}'
        assert tool_call_ids == ["call_abc"]

    def test_sdk_object_function_call(self):
        """SDK objects (e.g. ResponseFunctionToolCall) must be handled via _get_attr, not dict access."""

        class FakeResponseFunctionToolCall:
            type = "function_call"
            call_id = "call_sdk_123"
            name = "search"
            arguments = '{"query": "python"}'

        messages = [FakeResponseFunctionToolCall()]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "assistant"
        tc = processed[0]["tool_calls"][0]
        assert tc["tool_id"] == "call_sdk_123"
        assert tc["name"] == "search"
        assert tc["arguments"] == {"query": "python"}
        assert tc["type"] == "function_call"
        assert tool_call_ids == []

    def test_sdk_object_function_call_output(self):
        """SDK objects representing function call output must be parsed correctly."""

        class FakeFunctionCallOutput:
            type = "function_call_output"
            call_id = "call_sdk_456"
            output = '{"result": "42"}'
            name = "calculate"

        messages = [FakeFunctionCallOutput()]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "user"
        tr = processed[0]["tool_results"][0]
        assert tr["tool_id"] == "call_sdk_456"
        assert tr["result"] == '{"result": "42"}'
        assert tool_call_ids == ["call_sdk_456"]

    def test_mixed_dict_and_sdk_objects(self):
        """A list mixing dicts and SDK objects should all be parsed correctly."""

        class FakeResponseFunctionToolCall:
            type = "function_call"
            call_id = "call_mixed_1"
            name = "get_weather"
            arguments = '{"location": "NYC"}'

        class FakeFunctionCallOutput:
            type = "function_call_output"
            call_id = "call_mixed_1"
            output = "sunny"
            name = "get_weather"

        messages = [
            {"role": "user", "content": "What's the weather?"},
            FakeResponseFunctionToolCall(),
            FakeFunctionCallOutput(),
        ]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 3
        assert processed[0]["role"] == "user"
        assert processed[0]["content"] == "What's the weather?"
        assert processed[1]["role"] == "assistant"
        assert processed[1]["tool_calls"][0]["tool_id"] == "call_mixed_1"
        assert processed[2]["role"] == "user"
        assert processed[2]["tool_results"][0]["tool_id"] == "call_mixed_1"
        assert tool_call_ids == ["call_mixed_1"]

    def test_function_call_output_list_output(self):
        """output as a list: only input_text parts are captured; images/files are skipped."""

        class TextPart:
            type = "input_text"
            text = "42 degrees"

        class ImagePart:
            type = "input_image"
            image_url = "https://example.com/img.png"

        messages = [
            {
                "type": "function_call_output",
                "call_id": "call_list",
                "output": [TextPart(), ImagePart()],
            }
        ]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "user"
        tr = processed[0]["tool_results"][0]
        assert tr["tool_id"] == "call_list"
        assert tr["result"] == "42 degrees"
        assert tool_call_ids == ["call_list"]

    def test_sdk_reasoning_item_skipped(self):
        """ResponseReasoningItem (type='reasoning') should be skipped silently."""

        class FakeResponseReasoningItem:
            type = "reasoning"
            id = "reasoning_1"
            summary = []

        messages = [
            {"role": "user", "content": "Think about this"},
            FakeResponseReasoningItem(),
        ]
        processed, tool_call_ids = _openai_parse_input_response_messages(messages)
        assert len(processed) == 1
        assert processed[0]["role"] == "user"
        assert tool_call_ids == []

    def test_input_image_inline_base64_captured(self):
        """An input_image data URL is captured as an ImagePart, not concatenated into the text."""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "what is this?"},
                    {"type": "input_image", "image_url": _data_url("AAECAw==")},
                ],
            }
        ]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert processed == [
            {
                "content": "what is this?",
                "role": "user",
                "image_parts": [{"mime_type": "image/png", "content": "AAECAw=="}],
            }
        ]

    def test_input_image_only_message_is_still_emitted(self):
        """A message whose only content was a captured image must not be dropped."""
        messages = [{"role": "user", "content": [{"type": "input_image", "image_url": _data_url("AAA=")}]}]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert processed == [
            {"content": "", "role": "user", "image_parts": [{"mime_type": "image/png", "content": "AAA="}]}
        ]

    def test_input_image_oversize_keeps_marker_and_text(self):
        """An oversize inline image degrades to a marker; the surrounding text survives."""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "describe: "},
                    {"type": "input_image", "image_url": _data_url(_OVERSIZE_B64)},
                ],
            }
        ]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert processed == [{"content": f"describe: {IMAGE_TOO_LARGE_MARKER}", "role": "user"}]

    def test_input_image_remote_url_and_file_id_references_preserved(self):
        """Capture is bytes-only: remote URLs and file_ids keep their existing reference text."""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_image", "image_url": "https://example.com/x.png"},
                    {"type": "input_image", "file_id": "file-abc123"},
                    {"type": "input_image"},
                ],
            }
        ]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert processed == [{"content": "https://example.com/x.pngfile-abc123[image]", "role": "user"}]
        assert "image_parts" not in processed[0]

    def test_input_image_chat_shaped_url_object_does_not_leak(self):
        """A chat-shaped nested image_url sent to the Responses parser must not reach the text.

        The SDK does not enforce the Responses shape at runtime, so this is what a user migrating
        chat -> responses sends. It previously stringified the dict into the message content.
        """
        payload = "A" * 4096
        messages = [
            {
                "role": "user",
                "content": [{"type": "input_image", "image_url": {"url": _data_url(payload)}}],
            }
        ]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert payload not in processed[0]["content"]  # never in the message text
        assert processed[0]["image_parts"] == [{"mime_type": "image/png", "content": payload}]

    def test_input_image_leading_whitespace_data_url_does_not_leak(self):
        """Leading whitespace must not let a data URL bypass the inline check into message text."""
        payload = "B" * 4096
        messages = [
            {
                "role": "user",
                "content": [{"type": "input_image", "image_url": "\n " + _data_url(payload)}],
            }
        ]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert payload not in safe_json(processed)

    def test_computer_call_output_screenshot_on_input_is_not_dropped(self):
        """A computer-use screenshot arrives on the NEXT request's input, not in response.output.

        ComputerCallOutput carries only call_id/output/type -- no role, no content -- so without
        its own branch the item matches nothing and the screenshot is lost from the span.
        """
        payload = "A" * 4096
        inline = [
            {
                "type": "computer_call_output",
                "call_id": "call_1",
                "output": {"type": "computer_screenshot", "image_url": _data_url(payload)},
            }
        ]
        processed, _ = _openai_parse_input_response_messages(inline)
        assert processed == [{"role": "user", "content": IMAGE_FALLBACK_MARKER}]

        remote = [
            {
                "type": "computer_call_output",
                "call_id": "call_2",
                "output": {"type": "computer_screenshot", "image_url": "https://example.com/shot.png"},
            }
        ]
        processed, _ = _openai_parse_input_response_messages(remote)
        assert processed == [{"role": "user", "content": "https://example.com/shot.png"}]

    def test_input_image_sdk_object_captured(self):
        """SDK objects (attribute access, detail present) are captured the same as dicts."""

        class ResponseInputImage:
            type = "input_image"
            detail = "auto"
            file_id = None
            image_url = _data_url("AAECAw==", mime_type="image/jpeg")

        messages = [{"role": "user", "content": [ResponseInputImage()]}]
        processed, _ = _openai_parse_input_response_messages(messages)
        assert processed[0]["image_parts"] == [{"mime_type": "image/jpeg", "content": "AAECAw=="}]


def _chunk(content=None, reasoning_content=None, role=None, finish_reason=None):
    delta = SimpleNamespace(content=content, reasoning_content=reasoning_content, role=role)
    return SimpleNamespace(delta=delta, finish_reason=finish_reason, usage=None, index=0)


class TestOpenAIConstructMessageFromStreamedChunks:
    def test_reasoning_then_content_chunks_aggregate_both(self):
        # OpenAI-compatible reasoning providers (DeepSeek, Qwen, etc.) typically emit
        # reasoning_content chunks first, then content chunks.
        chunks = [
            _chunk(role="assistant"),
            _chunk(reasoning_content="Let me "),
            _chunk(reasoning_content="think..."),
            _chunk(content="The answer "),
            _chunk(content="is 391."),
            _chunk(finish_reason="stop"),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert message["reasoning_content"] == "Let me think..."
        assert message["content"] == "The answer is 391."
        assert message["role"] == "assistant"
        assert message["finish_reason"] == "stop"

    def test_reasoning_only_stream(self):
        chunks = [
            _chunk(role="assistant"),
            _chunk(reasoning_content="hmm"),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert message["reasoning_content"] == "hmm"
        assert message["content"] == ""

    def test_no_reasoning_key_when_absent(self):
        chunks = [_chunk(role="assistant"), _chunk(content="hello")]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert "reasoning_content" not in message
        assert message["content"] == "hello"

    def test_interleaved_reasoning_and_content_in_same_chunk(self):
        chunks = [
            _chunk(role="assistant"),
            _chunk(reasoning_content="r", content="c"),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert message["reasoning_content"] == "r"
        assert message["content"] == "c"


class TestOpenAIConstructToolCallFromStreamedChunk:
    """OpenAI-compatible backends (e.g. DashScope/Qwen) may stream a tool-call delta with
    ``function.arguments`` / ``custom.input`` set to ``None`` rather than ``""``. ``getattr``
    returns that ``None`` (the default only applies when the attribute is absent), so the
    ``str += None`` accumulation used to raise TypeError and drop the whole LLMObs span.
    """

    def test_function_call_chunk_with_none_arguments(self):
        function_call = SimpleNamespace(name="get_weather", arguments=None)
        stored = []
        openai_construct_tool_call_from_streamed_chunk(stored, function_call_chunk=function_call)
        assert stored[0]["arguments"] == ""

    def test_tool_call_chunk_with_none_function_arguments(self):
        function = SimpleNamespace(name="get_weather", arguments=None)
        tool_call = SimpleNamespace(index=0, id="call_1", type="function", function=function, custom=None)
        stored = []
        openai_construct_tool_call_from_streamed_chunk(stored, tool_call_chunk=tool_call)
        assert stored[0]["function"]["arguments"] == ""

    def test_tool_call_chunk_with_none_custom_input(self):
        custom = SimpleNamespace(name="my_tool", input=None)
        tool_call = SimpleNamespace(index=0, id="call_2", type="custom", function=None, custom=custom)
        stored = []
        openai_construct_tool_call_from_streamed_chunk(stored, tool_call_chunk=tool_call)
        assert stored[0]["custom"]["input"] == ""

    def test_none_then_value_arguments_accumulate(self):
        # DashScope emits arguments=None in the first tool-call delta, then the JSON in later deltas.
        first = SimpleNamespace(name="get_weather", arguments=None)
        later = SimpleNamespace(name=None, arguments='{"city": "NYC"}')
        stored = []
        openai_construct_tool_call_from_streamed_chunk(
            stored, tool_call_chunk=SimpleNamespace(index=0, id="call_1", type="function", function=first, custom=None)
        )
        openai_construct_tool_call_from_streamed_chunk(
            stored, tool_call_chunk=SimpleNamespace(index=0, id=None, type=None, function=later, custom=None)
        )
        assert stored[0]["function"]["arguments"] == '{"city": "NYC"}'


def _tool_call_choice(index, call_id, name, arguments):
    function = SimpleNamespace(name=name, arguments=arguments)
    tool_call = SimpleNamespace(
        index=index, id=call_id, type="function" if call_id else None, function=function, custom=None
    )
    delta = SimpleNamespace(role="assistant", content=None, tool_calls=[tool_call], function_call=None)
    return SimpleNamespace(index=0, delta=delta, finish_reason=None)


class TestOpenAIConstructMessageWithUnindexedToolCalls:
    """Gemini's OpenAI-compatible endpoint streams each parallel tool call whole in its own chunk and
    leaves tool_calls[].index unset, so every call arrives with index=None.
    """

    def test_parallel_calls_without_index_stay_separate(self):
        chunks = [
            _tool_call_choice(None, "call_1", "get_weather", '{"city":"Paris"}'),
            _tool_call_choice(None, "call_2", "get_weather", '{"city":"Tokyo"}'),
            SimpleNamespace(index=0, delta=SimpleNamespace(role=None, content=None), finish_reason="stop"),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert [(tc["id"], tc["function"]["arguments"]) for tc in message["tool_calls"]] == [
            ("call_1", '{"city":"Paris"}'),
            ("call_2", '{"city":"Tokyo"}'),
        ]

    def test_unindexed_fragment_without_id_or_name_continues_latest_call(self):
        chunks = [
            _tool_call_choice(None, "call_1", "get_weather", '{"city":'),
            _tool_call_choice(None, None, None, '"Paris"}'),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert len(message["tool_calls"]) == 1
        assert message["tool_calls"][0]["function"]["arguments"] == '{"city":"Paris"}'

    def test_unindexed_fragments_repeating_the_name_without_an_id_continue_the_call(self):
        chunks = [
            _tool_call_choice(None, None, "get_weather", '{"city":'),
            _tool_call_choice(None, None, "get_weather", '"Paris"}'),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert len(message["tool_calls"]) == 1
        assert message["tool_calls"][0]["function"]["arguments"] == '{"city":"Paris"}'

    def test_unindexed_interleaved_fragments_rejoin_their_call_by_id(self):
        chunks = [
            _tool_call_choice(None, "call_1", "get_weather", '{"city":'),
            _tool_call_choice(None, "call_2", "get_weather", '{"city":'),
            _tool_call_choice(None, "call_1", None, '"Paris"}'),
            _tool_call_choice(None, "call_2", None, '"Tokyo"}'),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert [(tc["id"], tc["function"]["arguments"]) for tc in message["tool_calls"]] == [
            ("call_1", '{"city":"Paris"}'),
            ("call_2", '{"city":"Tokyo"}'),
        ]

    def test_unindexed_fragments_repeating_the_same_id_continue_the_call(self):
        chunks = [
            _tool_call_choice(None, "call_1", "get_weather", '{"city":'),
            _tool_call_choice(None, "call_1", None, '"Paris"}'),
        ]
        message = openai_construct_message_from_streamed_chunks(chunks)
        assert len(message["tool_calls"]) == 1
        assert message["tool_calls"][0]["id"] == "call_1"
        assert message["tool_calls"][0]["function"]["arguments"] == '{"city":"Paris"}'


class TestAgentManifestPrimitives:
    """The coercion every integration's manifest needs on the way out.

    These exist because an unencodable value does not fail politely: the span encoder reprs it, and a
    bare NaN or Infinity token is not valid JSON. Spans ship batched, so one bad value discards every
    span batched with it.
    """

    def test_prune_empty_drops_what_means_not_configured(self):
        """Sections assign unconditionally so mypy can check key names; this is what drops the blanks."""
        assert prune_empty(
            {
                "framework": "PydanticAI",
                "instructions": "",
                "system_prompts": [],
                "capabilities": [],
                "metadata": {},
            }
        ) == {"framework": "PydanticAI"}

    def test_prune_empty_keeps_false_and_zero(self):
        """A configured temperature of 0 is not an absent one, which truthiness filtering loses."""
        assert prune_empty({"temperature": 0, "parallel_tool_calls": False, "top_p": 0.0}) == {
            "temperature": 0,
            "parallel_tool_calls": False,
            "top_p": 0.0,
        }

    def test_prune_empty_is_depth_first(self):
        """A container emptied by its own children has to drop too, or an empty husk ships."""
        assert prune_empty({"agent_settings": {"retries": None}, "tools": [{"name": "x", "description": ""}]}) == {
            "tools": [{"name": "x"}]
        }

    def test_is_number_rejects_bool_and_non_finite(self):
        assert is_number(0) and is_number(1.5) and is_number(-3)
        assert not is_number(True), "bool is an int subclass and would otherwise ship as true"
        assert not is_number(float("nan"))
        assert not is_number(float("inf"))
        assert not is_number(float("-inf"))
        assert not is_number("1") and not is_number(None)
        assert is_number(10**400), "a huge int is finite, and converting it to float to check would raise"

    def test_wire_value_drops_non_finite_and_unencodable(self):
        assert wire_value(float("nan")) is None
        assert wire_value(float("inf")) is None
        assert wire_value(object()) is None
        assert wire_value({"good": 1, "bad": object()}) == {"good": 1}
        assert wire_value([1, object()]) is None, "one unencodable element costs the list"

    def test_wire_value_coerces_keys_and_terminates(self):
        assert wire_value({1: "a"}) == {"1": "a"}
        cyclic = {"k": 1}
        cyclic["self"] = cyclic
        assert wire_value(cyclic) == {"k": 1}
        deep = current = {}
        for _ in range(MAX_WIRE_DEPTH + 10):
            current["n"] = {}
            current = current["n"]
        wire_value(deep)

    def test_wire_value_bounds_shared_subtrees(self):
        """Depth alone does not bound the work: shared children expand into a tree.

        Twenty dicts each referencing the same child twice is 2**20 nodes, which took seconds and
        tens of megabytes before the node budget. Cycle detection cannot catch it, because a shared
        child is a second visit rather than an ancestor.
        """
        node = {"leaf": 1}
        for _ in range(20):
            node = {"a": node, "b": node}

        wired = wire_value(node)

        assert len(safe_json(wired)) < 200_000, "the node budget is what keeps this off the wire"

    def test_wire_value_keeps_a_shared_subtree_that_fits(self):
        """A repeated child is legitimate, so the budget must not turn sharing into a drop."""
        child = {"region": "us1", "tier": "gold"}

        assert wire_value({"primary": child, "replica": child}) == {
            "primary": {"region": "us1", "tier": "gold"},
            "replica": {"region": "us1", "tier": "gold"},
        }


class TestManualAgentManifest:
    """The manifest a caller declares by hand: what is reported and what is refused."""

    def test_declared_configuration_is_reported(self):
        manifest = build_manual_agent_manifest(
            {
                "version": "v1",
                "name": "travel_desk",
                "instructions": "Book travel.",
                "model": "gpt-4o",
                "model_settings": {"temperature": 0.1, "max_tokens": 1024, "top_p": 0.85},
                "tools": [
                    {
                        "name": "get_weather",
                        "description": "Look up the weather.",
                        "parameters": {"city": {"type": "string", "required": True}},
                    }
                ],
            }
        )

        assert manifest == {
            "framework": MANUAL_FRAMEWORK_NAME,
            "name": "travel_desk",
            "instructions": "Book travel.",
            "model": "gpt-4o",
            "model_settings": {"temperature": 0.1, "max_tokens": 1024, "top_p": 0.85},
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Look up the weather.",
                    "parameters": {"city": {"type": "string", "required": True}},
                }
            ],
        }
        assert "version" not in manifest, "version identifies the agent as a tag, not as manifest content"

    def test_a_single_declared_field_is_enough(self):
        """Every key is optional, so a partial declaration reports what it has rather than nothing."""
        assert build_manual_agent_manifest({"instructions": "Be brief."}) == {
            "framework": MANUAL_FRAMEWORK_NAME,
            "instructions": "Be brief.",
        }

    def test_caller_supplied_framework_is_not_read(self):
        """framework names where the document came from, so the SDK owns it."""
        assert build_manual_agent_manifest({"framework": "TotallyRealFramework", "name": "a"}) == {
            "framework": MANUAL_FRAMEWORK_NAME,
            "name": "a",
        }

    @pytest.mark.parametrize("agent", [{}, {"version": "v1"}, "not_a_dict", 42, None, []])
    def test_nothing_declared_reports_no_manifest(self, agent):
        """framework alone would render an empty manifest panel, so it does not ship on its own."""
        assert build_manual_agent_manifest(agent) == {}

    def test_non_string_labels_are_dropped_not_repred(self):
        """A repr can carry whatever the object holds, so a non-str is dropped, not repr'd."""

        class Connection:
            def __repr__(self):
                return "postgres://user:hunter2@db.internal/prod"

        manifest = build_manual_agent_manifest(
            {"name": Connection(), "instructions": Connection(), "model": Connection()}
        )

        assert manifest == {}
        assert "hunter2" not in safe_json(manifest)

    def test_model_settings_outside_the_allowlist_are_dropped(self):
        """model_settings is the one field whose key set the caller controls."""
        manifest = build_manual_agent_manifest(
            {"model_settings": {"temperature": 0.2, "api_key": "sk-secret", "extra_headers": {"x": "y"}}}
        )

        assert manifest["model_settings"] == {"temperature": 0.2}
        assert "sk-secret" not in safe_json(manifest)

    def test_model_settings_nested_values_are_dropped(self):
        """No allowlisted setting nests in its declared type, so a nested one should not arrive."""
        manifest = build_manual_agent_manifest(
            {"model_settings": {"temperature": 0.2, "tool_choice": {"function": {"name": "x"}}}}
        )

        assert manifest["model_settings"] == {"temperature": 0.2}

    def test_model_settings_keeps_zero_and_false(self):
        """A configured temperature of 0 is not an absent one, which truthiness filtering loses."""
        manifest = build_manual_agent_manifest(
            {"model_settings": {"temperature": 0, "parallel_tool_calls": False, "stop_sequences": ["\n"]}}
        )

        assert manifest["model_settings"] == {
            "temperature": 0,
            "parallel_tool_calls": False,
            "stop_sequences": ["\n"],
        }

    @pytest.mark.parametrize("tools", [{"name": "x"}, "get_weather", 7])
    def test_tools_that_are_not_a_list_are_dropped(self, tools):
        manifest = build_manual_agent_manifest({"name": "a", "tools": tools})

        assert "tools" not in manifest
        assert manifest["name"] == "a", "one malformed section must not blank the rest"

    def test_unnamed_tools_are_dropped(self):
        """A tool the manifest cannot name is not identifiable once it ships."""
        manifest = build_manual_agent_manifest(
            {"tools": [{"description": "no name"}, {"name": ""}, {"name": 42}, "not_a_dict", {"name": "kept"}]}
        )

        assert manifest["tools"] == [{"name": "kept"}]

    def test_tool_required_is_omitted_when_false(self):
        """Optional is the default, so only a required parameter carries the key."""
        manifest = build_manual_agent_manifest(
            {
                "tools": [
                    {
                        "name": "book",
                        "parameters": {
                            "city": {"type": "string", "required": True},
                            "when": {"type": "string", "required": False},
                            "note": {"type": "string"},
                        },
                    }
                ]
            }
        )

        assert manifest["tools"] == [
            {
                "name": "book",
                "parameters": {
                    "city": {"type": "string", "required": True},
                    "when": {"type": "string"},
                    "note": {"type": "string"},
                },
            }
        ]

    def test_tool_parameter_type_is_string_only(self):
        """wire_value coerces rather than drops, so an ungated type would ship a nested mapping."""
        manifest = build_manual_agent_manifest(
            {
                "tools": [
                    {
                        "name": "book",
                        "parameters": {
                            "city": {"type": "string"},
                            "count": {"type": 123},
                            "blob": {"type": {"secret": "hunter2"}},
                            "flag": {"type": True, "required": True},
                        },
                    }
                ]
            }
        )

        assert manifest["tools"] == [
            {"name": "book", "parameters": {"city": {"type": "string"}, "flag": {"required": True}}}
        ]
        assert "hunter2" not in safe_json(manifest)

    def test_tool_parameters_accept_a_json_schema(self):
        """The shape an OpenAI, Gemini or MCP tool definition carries, flattened like the
        integrations already flatten it, rather than reported as a tool with no parameters.
        """
        manifest = build_manual_agent_manifest(
            {
                "tools": [
                    {
                        "name": "book",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}, "note": {"type": "string"}},
                            "required": ["city"],
                        },
                    }
                ]
            }
        )

        assert manifest["tools"] == [
            {"name": "book", "parameters": {"city": {"type": "string", "required": True}, "note": {"type": "string"}}}
        ]

    def test_tool_parameters_accept_a_json_schema_without_required(self):
        """type: object alone marks a schema, so all-optional parameters still flatten."""
        manifest = build_manual_agent_manifest(
            {"tools": [{"name": "book", "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}]}
        )

        assert manifest["tools"] == [{"name": "book", "parameters": {"city": {"type": "string"}}}]

    def test_a_parameter_named_properties_is_not_read_as_a_schema(self):
        """Two markers, not properties alone, so the documented mapping keeps working."""
        manifest = build_manual_agent_manifest(
            {"tools": [{"name": "book", "parameters": {"properties": {"type": "string", "required": True}}}]}
        )

        assert manifest["tools"] == [
            {"name": "book", "parameters": {"properties": {"type": "string", "required": True}}}
        ]

    def test_tool_parameters_that_cannot_ship_are_dropped(self):
        """An unencodable value does not fail politely: the encoder reprs it into the payload."""
        manifest = build_manual_agent_manifest(
            {"tools": [{"name": "book", "description": object(), "parameters": {"city": {"type": object()}}}]}
        )

        assert manifest["tools"] == [{"name": "book"}]

    def test_manual_manifest_keys_match_the_builder(self):
        """A key a section reads but this set omits would silently stop being reported."""
        declared = {
            "name": "travel_desk",
            "instructions": "Book travel.",
            "model": "gpt-4o",
            "model_settings": {"temperature": 0.1},
            "tools": [{"name": "get_weather"}],
        }

        assert set(declared) == set(MANUAL_MANIFEST_KEYS)
        for key, value in declared.items():
            assert build_manual_agent_manifest({key: value}), f"{key} is in the key set but reports nothing"
        assert build_manual_agent_manifest({"version": "v1", "framework": "X"}) == {}

    def test_a_malformed_section_costs_only_that_section(self):
        """An escaping error would cost the whole span event, not just the manifest."""

        class ExplodingSettings(dict):
            def items(self):
                raise RuntimeError("boom")

        manifest = build_manual_agent_manifest({"name": "travel_desk", "model_settings": ExplodingSettings(a=1)})

        assert manifest == {"framework": MANUAL_FRAMEWORK_NAME, "name": "travel_desk"}

    def test_malformed_model_settings_does_not_drop_valid_model(self):
        """model and model_settings are independent sections; a bad settings dict must not discard
        a valid model string that was already validated before the settings loop ran.
        """

        class ExplodingSettings(dict):
            def items(self):
                raise RuntimeError("boom")

        manifest = build_manual_agent_manifest({"model": "gpt-4o", "model_settings": ExplodingSettings(a=1)})

        assert manifest["model"] == "gpt-4o", "valid model must survive a malformed model_settings"
        assert "model_settings" not in manifest

    def test_non_string_tool_parameter_names_are_dropped(self):
        """Non-string parameter names are dropped rather than coerced via str(), which would invoke
        __repr__ and can serialize secrets embedded in a custom object's string representation.
        """

        class CredentialKey:
            def __repr__(self):
                return "api_key=sk-secret"

            def __str__(self):
                return "api_key=sk-secret"

        manifest = build_manual_agent_manifest(
            {
                "tools": [
                    {
                        "name": "book",
                        "parameters": {
                            "city": {"type": "string"},
                            CredentialKey(): {"type": "string"},
                            42: {"type": "string"},
                        },
                    }
                ]
            }
        )

        assert manifest["tools"] == [{"name": "book", "parameters": {"city": {"type": "string"}}}]
        assert "sk-secret" not in safe_json(manifest)

    def test_tools_key_absent_when_all_entries_are_invalid(self):
        """When every tool entry fails validation the tools key must be absent, not null."""
        manifest = build_manual_agent_manifest(
            {"name": "a", "tools": [{"description": "no name"}, "not_a_dict", {"name": ""}]}
        )

        assert "tools" not in manifest
        assert manifest["name"] == "a", "other fields must survive"


class TestAnthropicContentBlocks:
    """Anthropic Messages responses are a list of tagged content blocks.

    The Anthropic SDK and Bedrock InvokeModel integrations both receive this shape, since
    Bedrock passes Anthropic request/response bodies through unchanged.
    """

    TOOL_USE = {"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Paris"}}
    TEXT = {"type": "text", "text": "Let me check."}
    THINKING = {"type": "thinking", "thinking": "They want Paris weather."}

    def test_text_block(self):
        assert get_messages_from_anthropic_content("assistant", [self.TEXT]) == [
            {"content": "Let me check.", "role": "assistant"}
        ]

    def test_string_content(self):
        assert get_messages_from_anthropic_content("assistant", "hello") == [{"content": "hello", "role": "assistant"}]

    def test_tool_use_block_captures_the_tool_call(self):
        assert get_messages_from_anthropic_content("assistant", [self.TOOL_USE]) == [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "get_weather",
                        "arguments": {"city": "Paris"},
                        "tool_id": "toolu_01",
                        "type": "tool_use",
                    }
                ],
            }
        ]

    def test_tool_use_after_text_does_not_drop_the_text(self):
        """A block list is walked in full: indexing only the first block loses later blocks."""
        messages = get_messages_from_anthropic_content("assistant", [self.TOOL_USE, self.TEXT])

        assert len(messages) == 2
        assert messages[0]["tool_calls"][0]["name"] == "get_weather"
        assert messages[1]["content"] == "Let me check."

    def test_parallel_tool_use_blocks(self):
        second = {"type": "tool_use", "id": "toolu_02", "name": "get_time", "input": {"tz": "CET"}}

        messages = get_messages_from_anthropic_content("assistant", [self.TOOL_USE, second])

        assert [m["tool_calls"][0]["name"] for m in messages] == ["get_weather", "get_time"]

    def test_thinking_block_becomes_a_reasoning_message(self):
        messages = get_messages_from_anthropic_content("assistant", [self.THINKING, self.TEXT])

        assert messages[0] == {"content": "They want Paris weather.", "role": "reasoning"}
        assert messages[1] == {"content": "Let me check.", "role": "assistant"}

    def test_tool_use_arguments_given_as_a_json_string(self):
        block = dict(self.TOOL_USE, input='{"city": "Paris"}')

        messages = get_messages_from_anthropic_content("assistant", [block])

        assert messages[0]["tool_calls"][0]["arguments"] == {"city": "Paris"}

    def test_tool_result_block(self):
        block = {"type": "tool_result", "tool_use_id": "toolu_01", "content": [{"text": "18C"}]}

        messages = get_messages_from_anthropic_content("user", [block])

        assert messages[0]["tool_results"] == [{"result": "18C", "tool_id": "toolu_01", "type": "tool_result"}]

    def test_non_iterable_content(self):
        assert get_messages_from_anthropic_content("assistant", None) == []


class TestBedrockInvokeModelOutputMessages:
    """`_extract_output_message` handles every Bedrock provider's response shape.

    Non-Anthropic providers hand it a string or list of strings; Anthropic models hand it
    the Messages API content-block list.
    """

    @pytest.fixture
    def extract(self):
        from ddtrace.llmobs._integrations.bedrock import BedrockIntegration

        return BedrockIntegration._extract_output_message

    def test_plain_string_response(self, extract):
        assert extract({"text": "hello"}) == [{"content": "hello"}]

    def test_list_of_strings_response(self, extract):
        assert extract({"text": ["a", "b"]}) == [
            {"content": "a"},
            {"content": "b"},
        ]

    def test_empty_response(self, extract):
        assert extract({"text": []}) == []

    def test_anthropic_tool_use_only_response(self, extract):
        """Claude returning only a tool call must still produce a tool call on the span."""
        response = {"text": [{"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Paris"}}]}

        messages = extract(response)

        assert messages == [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "get_weather",
                        "arguments": {"city": "Paris"},
                        "tool_id": "toolu_01",
                        "type": "tool_use",
                    }
                ],
            }
        ]

    def test_anthropic_text_and_tool_use_response(self, extract):
        response = {
            "text": [
                {"type": "text", "text": "Let me check."},
                {"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Paris"}},
            ]
        }

        messages = extract(response)

        assert len(messages) == 2
        assert messages[0]["content"] == "Let me check."
        assert messages[1]["tool_calls"][0]["name"] == "get_weather"

    def test_anthropic_thinking_then_text_response(self, extract):
        """Extended thinking puts a non-text block first; the answer must survive it."""
        response = {
            "text": [
                {"type": "thinking", "thinking": "They want Paris weather."},
                {"type": "text", "text": "It is 18C."},
            ]
        }

        messages = extract(response)

        assert messages[0]["role"] == "reasoning"
        assert messages[1]["content"] == "It is 18C."


class TestBedrockInvokeModelInputMessages:
    """Anthropic conversation history sent back to `InvokeModel` contains tool blocks.

    Agent loops replay the assistant's `tool_use` and the user's `tool_result`, so those
    blocks have to survive input extraction or the trace shows a model answering from nowhere.
    """

    @pytest.fixture
    def extract(self):
        from ddtrace.llmobs._integrations.bedrock import BedrockIntegration

        return BedrockIntegration._extract_input_message

    def test_plain_string_prompt(self, extract):
        assert extract("hello") == [{"content": "hello"}]

    def test_text_blocks(self, extract):
        prompt = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]

        assert extract(prompt) == [{"content": "hi", "role": "user"}]

    def test_document_blocks_preserve_string_content(self, extract):
        source = {"type": "content", "content": "Quarterly report"}
        prompt = [{"role": "user", "content": [{"type": "document", "source": source}]}]

        assert extract(prompt) == [{"content": "Quarterly report", "role": "user"}]

    @pytest.mark.parametrize(
        "title,context,expected",
        [
            ("Report", None, "Title: Report\nSummary"),
            ("", "Final", "Context: Final\nSummary"),
            ({"ignored": 1}, b"ignored", "Summary"),
        ],
    )
    def test_document_optional_metadata(self, extract, title, context, expected):
        source = {"type": "content", "content": "Summary"}
        block = {"type": "document", "title": title, "context": context, "source": source}
        assert extract([{"role": "user", "content": [block]}]) == [{"content": expected, "role": "user"}]

    def test_document_metadata_leaves_room_for_binary_marker(self, extract):
        source = {"type": "base64", "media_type": "application/pdf", "data": "omitted payload"}
        block = {"type": "document", "title": "Report", "context": "x" * 5000, "source": source}
        content = extract([{"role": "user", "content": [block]}])[0]["content"]

        assert len(content) == 4096
        assert content.startswith("Title: Report\nContext: x")
        assert content.endswith("\n[document omitted: application/pdf]")
        assert source["data"] not in content

    @pytest.mark.parametrize(
        "source,label",
        [
            ({"type": "url", "url": "https://example.com/report.pdf"}, "https://example.com"),
            (
                {"type": "url", "url": "https://user:pass@example.com:8443/token/report.pdf?signature=secret#page=2"},
                "https://example.com:8443",
            ),
            ({"type": "url", "url": "data:application/pdf;base64,QUJD"}, "unknown"),
            ({"type": "url", "url": "https://example.com/" + "x" * 5000}, "unknown"),
            ({"type": "url", "url": None}, "unknown"),
            ({"type": "file", "file_id": "file_011abc"}, "file_011abc"),
            ({"type": "file"}, "unknown"),
            ({"type": "base64", "media_type": "x" * 5000, "data": "QUJD"}, "unknown"),
            ({"type": "base64", "media_type": 1, "data": "QUJD"}, "unknown"),
            ({"type": "content", "content": [{"type": "image", "source": {"data": "QUJD"}}]}, "unknown"),
        ],
    )
    def test_document_marker_identifies_source(self, extract, source, label):
        prompt = [{"role": "user", "content": [{"type": "document", "source": source}]}]

        assert extract(prompt) == [{"content": f"[document omitted: {label}]", "role": "user"}]

    def test_document_metadata_leaves_room_for_non_text_content_marker(self, extract):
        source = {"type": "content", "content": [{"type": "image", "source": {"data": "QUJD"}}]}
        block = {"type": "document", "context": "x" * 5000, "source": source}
        content = extract([{"role": "user", "content": [block]}])[0]["content"]

        assert len(content) == 4096
        assert content.endswith("\n[document omitted: unknown]")

    def test_document_blocks_limit_mixed_content(self, extract):
        blocks = [
            {"type": "text", "text": "a" * 4095},
            {"type": "image", "source": {"type": "base64", "data": "omitted"}},
            {"type": "text", "text": "bc"},
            {"type": "text", "text": "beyond the limit"},
        ]
        source = {"type": "content", "content": blocks}
        prompt = [{"role": "user", "content": [{"type": "document", "source": source}]}]

        assert extract(prompt) == [{"content": "a" * 4095 + "b", "role": "user"}]

    def test_document_blocks_leave_iterators_unread(self, extract):
        """The application may reuse the request, for example after a blocked call."""
        block = {"type": "text", "text": "hi"}
        content = (item for item in [block])
        prompt = [
            {"role": "user", "content": [{"type": "document", "source": {"type": "content", "content": content}}]}
        ]

        assert extract(prompt) == [{"content": "[document omitted: unknown]", "role": "user"}]
        assert list(content) == [block]

    @pytest.mark.parametrize(
        "url",
        [
            "https://user:pass@example.com:8443/token/report.pdf?signature=secret#page=2",
            "https://user:p@ss@example.com:8443?signature=secret",
            "https://example.com:8443#secret@host",
        ],
    )
    def test_document_url_credentials_are_not_parsed(self, extract, url):
        """The URL parser's process-wide cache would keep the credentials in memory."""
        prompt = [{"role": "user", "content": [{"type": "document", "source": {"type": "url", "url": url}}]}]

        with mock.patch("ddtrace.llmobs._integrations.utils.url_origin", wraps=url_origin) as parse:
            assert extract(prompt) == [{"content": "[document omitted: https://example.com:8443]", "role": "user"}]
        parse.assert_called_once_with("https://example.com:8443")

    @pytest.mark.parametrize("prefix", ["https://example.com/", "data:application/pdf;base64,"])
    def test_document_oversized_url_is_not_parsed(self, extract, prefix):
        """The URL parser's process-wide cache would keep the whole URL alive."""
        prompt = [
            {"role": "user", "content": [{"type": "document", "source": {"type": "url", "url": prefix + "A" * 5000}}]}
        ]

        with mock.patch("ddtrace.llmobs._integrations.utils.url_origin") as parse:
            assert extract(prompt) == [{"content": "[document omitted: unknown]", "role": "user"}]
        parse.assert_not_called()

    def test_document_blocks_omit_binary_payload(self, extract):
        payload = "A" * 5_000_000
        prompt = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": payload},
                    },
                    {"type": "text", "text": "Summarize this file."},
                ],
            }
        ]

        messages = extract(prompt)

        assert messages == [
            {"content": "[document omitted: application/pdf]", "role": "user"},
            {"content": "Summarize this file.", "role": "user"},
        ]
        assert payload not in json.dumps(messages)

    def test_tool_use_block_is_captured(self, extract):
        prompt = [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Paris"}}],
            }
        ]

        messages = extract(prompt)

        assert messages == [
            {
                "content": "",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "get_weather",
                        "arguments": {"city": "Paris"},
                        "tool_id": "toolu_01",
                        "type": "tool_use",
                    }
                ],
            }
        ]

    def test_tool_result_block_is_captured(self, extract):
        prompt = [
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "content": [{"text": "18C"}]}],
            }
        ]

        messages = extract(prompt)

        assert messages[0]["tool_results"] == [{"result": "18C", "tool_id": "toolu_01", "type": "tool_result"}]

    def test_full_agent_loop_history(self, extract):
        """The whole replayed conversation must survive, not just its text turns."""
        prompt = [
            {"role": "user", "content": [{"type": "text", "text": "weather in Paris?"}]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Paris"}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "content": [{"text": "18C"}]}],
            },
        ]

        messages = extract(prompt)

        assert len(messages) == 3
        assert messages[0]["content"] == "weather in Paris?"
        assert messages[1]["tool_calls"][0]["name"] == "get_weather"
        assert messages[2]["tool_results"][0]["result"] == "18C"

    def test_thinking_block_becomes_reasoning(self, extract):
        prompt = [{"role": "assistant", "content": [{"type": "thinking", "thinking": "considering"}]}]

        assert extract(prompt) == [{"content": "considering", "role": "reasoning"}]

    def test_unknown_block_type_is_stringified_not_dropped(self, extract):
        """A block type we do not model yet must still be visible on the span."""
        prompt = [{"role": "user", "content": [{"type": "some_future_type", "payload": 1}]}]

        messages = extract(prompt)

        assert len(messages) == 1
        assert "some_future_type" in messages[0]["content"]


class TestAnthropicToolDefinitions:
    """Bedrock `InvokeModel` sends Anthropic-format tool definitions, not the Converse shape."""

    def test_empty(self):
        assert get_tool_definitions_from_anthropic_tools([]) == []
        assert get_tool_definitions_from_anthropic_tools(None) == []

    def test_tool_definition(self):
        tools = [
            {
                "name": "get_weather",
                "description": "Get the weather",
                "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
            }
        ]

        assert get_tool_definitions_from_anthropic_tools(tools) == [
            {
                "name": "get_weather",
                "description": "Get the weather",
                "schema": {"type": "object", "properties": {"city": {"type": "string"}}},
            }
        ]

    def test_deferred_tool_omits_description_and_schema(self):
        tools = [
            {
                "name": "deferred",
                "description": "should not be captured",
                "input_schema": {"type": "object"},
                "defer_loading": True,
            }
        ]

        assert get_tool_definitions_from_anthropic_tools(tools) == [
            {"name": "deferred", "description": "", "schema": {}}
        ]


def _web_search_call(status="completed", action_type="search"):
    return {"type": "web_search_call", "id": "ws_1", "status": status, "action": {"type": action_type}}


def _file_search_call(status="completed", queries=("company holiday policy",)):
    return {"type": "file_search_call", "id": "fs_1", "status": status, "queries": list(queries), "results": None}


_MESSAGE_ITEM = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}


class TestOpenAIServerToolUsageMetrics:
    """Server-side web/file search calls are counted from tool_usage or the Responses output array."""

    def test_no_tool_calls_omits_metrics(self):
        assert get_openai_server_tool_usage_metrics({"output": [_MESSAGE_ITEM]}) == {}
        assert get_openai_server_tool_usage_metrics({"output": []}) == {}
        assert get_openai_server_tool_usage_metrics({}) == {}
        assert get_openai_server_tool_usage_metrics(None) == {}

    def test_chat_completion_has_no_output(self):
        assert get_openai_server_tool_usage_metrics({"choices": [{"message": {"content": "hi"}}]}) == {}

    def test_both_tools_interleaved_with_messages(self):
        # Observed real-world order: tool calls are not grouped ahead of the messages.
        resp = {"output": [_web_search_call(), _MESSAGE_ITEM, _file_search_call(), _MESSAGE_ITEM]}
        assert get_openai_server_tool_usage_metrics(resp) == {"web_search_count": 1, "storage_search_count": 1}

    def test_only_search_actions_counted(self):
        # Only search actions incur a tool call cost; reasoning models' open_page / find_in_page
        # steps are free. Observed: 2 search + 3 open_page reported tool_usage num_requests=2.
        resp = {
            "output": [
                _web_search_call(action_type="search"),
                _web_search_call(action_type="open_page"),
                _web_search_call(action_type="open_page"),
                _web_search_call(action_type="find_in_page"),
                _web_search_call(action_type="search"),
            ]
        }
        assert get_openai_server_tool_usage_metrics(resp) == {"web_search_count": 2}

    def test_only_non_search_actions_omits_metric(self):
        resp = {"output": [_web_search_call(action_type="open_page"), _web_search_call(action_type="find_in_page")]}
        assert get_openai_server_tool_usage_metrics(resp) == {}

    def test_web_search_without_action_counted(self):
        resp = {"output": [{"type": "web_search_call", "id": "ws_1", "status": "completed"}]}
        assert get_openai_server_tool_usage_metrics(resp) == {"web_search_count": 1}

    def test_multiple_queries_count_as_one_call(self):
        resp = {"output": [_file_search_call(queries=("a", "b", "c"))]}
        assert get_openai_server_tool_usage_metrics(resp) == {"storage_search_count": 1}

    @pytest.mark.parametrize("status", ["in_progress", "searching", "incomplete", "failed", None])
    def test_non_completed_not_counted(self, status):
        resp = {"output": [_web_search_call(status=status), _file_search_call(status=status)]}
        assert get_openai_server_tool_usage_metrics(resp) == {}

    def test_sdk_response_objects(self):
        # _get_attr reads both dicts and SDK model attributes.
        resp = SimpleNamespace(
            output=[
                SimpleNamespace(type="web_search_call", status="completed"),
                SimpleNamespace(type="message", status="completed"),
                SimpleNamespace(type="file_search_call", status="completed"),
            ]
        )
        assert get_openai_server_tool_usage_metrics(resp) == {"web_search_count": 1, "storage_search_count": 1}

    def test_tool_usage_web_search_takes_precedence(self):
        resp = {
            "output": [_web_search_call(), _file_search_call()],
            "tool_usage": {"image_gen": {"total_tokens": 0}, "web_search": {"num_requests": 3}},
        }
        assert get_openai_server_tool_usage_metrics(resp) == {"web_search_count": 3, "storage_search_count": 1}

    def test_tool_usage_zero_web_search_omits_metric(self):
        resp = {"output": [_web_search_call()], "tool_usage": {"web_search": {"num_requests": 0}}}
        assert get_openai_server_tool_usage_metrics(resp) == {}

    @pytest.mark.parametrize(
        "tool_usage", [None, {}, {"image_gen": {"total_tokens": 0}}, {"web_search": {}}, {"web_search": None}]
    )
    def test_tool_usage_without_web_search_count_falls_back(self, tool_usage):
        resp = {"output": [_web_search_call(), _web_search_call(action_type="open_page")], "tool_usage": tool_usage}
        assert get_openai_server_tool_usage_metrics(resp) == {"web_search_count": 1}


@pytest.mark.parametrize(
    "tool_input,expected_arguments",
    [
        ('{"city": "Paris"}', {"city": "Paris"}),
        ({"city": "Paris"}, {"city": "Paris"}),
        ("not json", {"input": "not json"}),
        (["Paris"], {"input": ["Paris"]}),
    ],
)
def test_get_final_message_converse_stream_message_tool_input(tool_input, expected_arguments):
    message = {"role": "assistant", "content_block_indicies": [0]}
    tool_blocks = {0: {"toolUseId": "tool-1", "name": "get_weather", "input": tool_input}}

    result = get_final_message_converse_stream_message(message, {}, tool_blocks)

    assert result["tool_calls"] == [
        {"name": "get_weather", "tool_id": "tool-1", "arguments": expected_arguments, "type": "toolUse"}
    ]


def test_format_anthropic_tool_result_content_web_search():
    """Web search results keep url and title only; error objects stay JSON."""
    results = [
        {"type": "web_search_result", "url": "https://a.example", "title": "A", "encrypted_content": "x" * 100},
        {"type": "web_search_result", "url": "https://b.example", "page_age": "1 day"},
    ]
    assert json.loads(format_anthropic_tool_result_content(results)) == {
        "sources": [{"url": "https://a.example", "title": "A"}, {"url": "https://b.example"}]
    }
    error = {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}
    assert json.loads(format_anthropic_tool_result_content(error)) == error
    assert format_anthropic_tool_result_content([{"type": "text", "text": "hi"}]) == "hi"


def _web_fetch_result(source):
    return {
        "type": "web_fetch_result",
        "url": "https://a.example/doc",
        "retrieved_at": "2026-11-25T10:00:00Z",
        "content": {"type": "document", "title": "Doc", "source": source},
    }


def test_format_anthropic_tool_result_content_web_fetch():
    """Web fetch results keep url, title and capped page text; binary documents become a marker."""
    text = _web_fetch_result({"type": "text", "media_type": "text/plain", "data": "y" * 10000})
    assert json.loads(format_anthropic_tool_result_content(text)) == {
        "url": "https://a.example/doc",
        "retrieved_at": "2026-11-25T10:00:00Z",
        "title": "Doc",
        "text": "y" * 4096,
    }
    pdf = _web_fetch_result({"type": "base64", "media_type": "application/pdf", "data": "J" * 100000})
    result = format_anthropic_tool_result_content(pdf)
    assert "JJJJ" not in result
    assert json.loads(result) == {
        "url": "https://a.example/doc",
        "retrieved_at": "2026-11-25T10:00:00Z",
        "title": "Doc",
        "document": "[document omitted: application/pdf]",
    }
    error = {"type": "web_fetch_tool_error", "error_code": "url_not_accessible"}
    assert json.loads(format_anthropic_tool_result_content(error)) == error
