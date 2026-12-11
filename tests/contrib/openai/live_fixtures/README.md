# Live segmentation prototype

The segmenter is used by the OpenAI integration's primary Live SDK observer.
`overlap.json` describes synthetic PCM tone frames and transcript events so tests
and the manual audio lab can replay the same conversation without credentials.

The policy closes an observation window when both audio directions have been
inactive for 1.2 seconds, then retains it for a further 2 seconds for late text.
Audio activity in both directions uses an initial RMS threshold; output audio
positions follow projected playback. A transcript delivery pause never
defines a boundary. Continuous activity is split into partial windows after
20 seconds or before the shared raw-audio budget is exceeded. These are inferred
observation windows, not provider-defined turns. Forced continuations carry
`continuation_of_turn`. All Live windows opt out of TTFA with
`ttfa_eligible: false`, including complete windows with non-overlapping speech.
Speech spans remain available for playback placement; their boundaries are
estimates and do not establish a reliable latency measurement. The observer
copies this metadata onto both speech spans for reducer and frontend suppression.

Each turn produces the Realtime shape:

```text
gpt live audio turn                 workflow
├── user speech                    workflow
├── OpenAI.createLiveResponse       llm
└── agent speech                   workflow
```

All children have explicit parent IDs and the same session ID. Audio is PCM16
mono at 24 kHz, wrapped as WAV on the LLM's user and assistant messages. Speech
span boundaries match the retained clip windows. Interior gaps remain silent
samples rather than being concatenated away. Payload omission keeps timing spans
and uses an `[audio]` fallback when there is no transcript.

Trailing quiet audio no longer fills the speech buffer. Each role retains at most
200 ms of quiet samples separately, preserving exact samples across short pauses.
When speech resumes after a longer pause inside a window, the elapsed gap is
preserved with zero samples followed by the retained quiet tail. The added silence
is reported as `inserted_silence_ms`; RMS activity remains an estimate. This
bounded tail adds at most 19,200 raw bytes across the two roles beyond the shared
clip budget. It does not grow with session duration.

Before an active frame would exceed the shared clip budget, the preceding window
is preserved and the frame starts a continuation. A frame that cannot fit even
an empty window, or a clip exceeding the remaining encoded event budget, has an
explicit per-role `audio_omitted_reasons` entry. Timing spans and transcripts
survive an omitted attachment.

Regression tests cover the observed 6.3-second question plus a long answer inside
a 20-second window, exact short-pause PCM preservation, bounded long quiet gaps,
byte-budget and duration continuations with sample-for-sample continuity, and
explicit attachment omission. The combined serialized events stay below 5 MB.

The LLM span covers the observation window: GPT-Live does not expose a matching
voice-generation completion event. Its metadata explicitly marks generation
timing unavailable and playback estimated. This prototype does not implement
sideband attachment/replay, backend delegation spans, or device playback
acknowledgements. The contrib adapter observes successful wire sends, including
startup and reconnect queue flushes, and raw receives for the normal SDK path.
The observer snapshots parent and routing contexts for each manager entry and
retains that ownership across reconnects. Forked processes do not export inherited
capture. Emission happens outside the session lock; no background observer thread
is started.

Contract tests run through `scripts/run-tests`; discover the current environment
with `scripts/run-tests --list tests/contrib/openai/test_openai_live.py`.
