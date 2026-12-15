"""
The ElevenLabs integration instruments Python Agents conversations and standalone
speech-to-text and text-to-speech calls.

Enable it with ``ddtrace-run`` or ``ddtrace.patch(elevenlabs=True)`` and enable
LLM Observability to collect conversation turns, transcripts, client tools, and audio.
Synchronous and asynchronous conversations with default or custom audio interfaces are
supported with ElevenLabs 2.70.0 and later.

Negotiated mono PCM16 audio is wrapped as WAV. Audio has a shared 4 MiB encoded
budget per response. Audio that exceeds the budget or uses an unsupported format is omitted
while transcripts remain.
Timing describes audio sent or handed to the SDK, with estimated playback and interruption
truncation. These turns opt out of time-to-first-agent-audio measurements.

For improved user-speaking colors, enable the optional ``vad_score`` client event
in the ElevenLabs agent's Advanced settings under Client Events and save the agent.
Retain the application's other client events. The integration never changes agent
configuration or event subscriptions. Without usable VAD, existing audio playback
and phase-based colors remain available. VAD timing is estimated and does not enable
latency measurements.

Standalone speech calls record audio and text on model spans. The integration supports:

- Synchronous and asynchronous ``speech_to_text.convert()``, including multichannel results.
  Requests with ``webhook=True`` report the submission. Transcription delivered later to the
  callback requires separate instrumentation.
- Synchronous and asynchronous ``text_to_speech.convert()`` and ``text_to_speech.stream()``,
  including both timestamp variants.
- Realtime ``speech_to_text.realtime.connect()`` through either SDK client, with one model span
  per connection and a workflow span per committed transcript.
- Realtime ``text_to_speech.convert_realtime()`` on the synchronous SDK client.

Standalone audio shares the same 4 MiB encoded limit per span. Realtime transcription
attaches attributable audio to the connection span and records transcripts on the segment spans. The integration
does not fetch remote audio or record raw transcripts for requests with entity redaction enabled.
Browser and direct WebSocket clients are outside the Python SDK integration.
"""
