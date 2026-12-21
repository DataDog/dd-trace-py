"""
The AWS SDK Bedrock Runtime integration traces Amazon Nova 2 Sonic voice
conversations made with the asynchronous ``aws-sdk-bedrock-runtime`` package
(version 0.11.0 or later, Python 3.12 or later).

Enabling
~~~~~~~~

Enable LLM Observability and use :ref:`ddtrace-run<ddtracerun>` or
:ref:`import ddtrace.auto<ddtraceauto>`. You can also enable it explicitly::

    from ddtrace import patch

    patch(aws_sdk_bedrock_runtime=True)

The integration observes ``AsyncBedrockRuntimeClient.invoke_model_with_bidirectional_stream``
for model ``amazon.nova-2-sonic-v1:0``. Other models and operations are unchanged.
It uses the application's existing AWS credentials.

Conversation turns
~~~~~~~~~~~~~~~~~~

Each response has a ``nova sonic audio turn`` workflow, with direct
``user speech``, ``nova sonic response`` (LLM), and ``agent speech`` children.
Turns share a session ID and preserve the caller's parent context. Organization
routing selected with ``LLMObs.routing_context`` is captured at invocation and
preserved when output is consumed outside that context. The LLM
span contains transcripts, token usage, tool calls/results, and bounded WAV
attachments. Audio usage is recorded as ``input_audio_tokens`` and
``output_audio_tokens``, which are subsets of the existing input/output token
totals and enable separate text/audio cost estimates. Missing or invalid
breakdowns are omitted.

Tool invocations
~~~~~~~~~~~~~~~~

Each observed application-side tool invocation can produce a direct ``tool``
child of the requesting turn, named for the tool. Its duration is the
request-to-result latency observed by the Python SDK, from consuming
``toolUse`` to successfully sending the matching ``toolResult``. This includes
application scheduling, tool work, result preparation, and the SDK send.
Use an application-level span to measure exact handler runtime.

The tool span records ``tool_use_id`` and ``tool_status``. A status of
``result_sent`` means the SDK accepted the result. The application determines
whether the payload represents success. ``incomplete`` records elapsed time
through stream termination and can be excluded from completed-call latency.
Tool arguments and results continue to appear on the LLM span.

The requesting turn can export while its tool is still running. A late result
uses that turn as its parent, even if the application has started another turn.

Speech timing
~~~~~~~~~~~~~

Input clips use provider speech offsets across input content containers.
The initial latency boundary matches OpenAI Realtime: receipt of the speech-end
notification to receipt of the first output audio. It excludes speech-end
detection delay and device playback latency.

Assistant playback is projected from chunk arrival and PCM duration. Queued
chunks are serialized, and silence fills gaps when the audio queue empties. Interruptions
cut this projection at notification receipt. This is an estimate: the SDK
does not report how many samples the user's device actually played.
The span metadata labels this timing and retains speech/detection offsets.

Limitations
~~~~~~~~~~~

Only mono, base64-encoded 16-bit LPCM with a supported negotiated sample rate
is converted to WAV. Oversize, invalid, unavailable, or changed-format audio
falls back to text. Input and output share the inline audio payload budget.
Attachment limits preserve valid speech phases and their latency boundaries.
When output audio is omitted, ``output_audio_omitted_reason`` records
``retention_limit``, ``payload_limit``, or ``invalid_audio``. Long pauses keep
their original timing; they are not shortened to fit an attachment.
Per-turn usage is attributed when events arrive; cumulative session counters
are converted to increments so they are not charged repeatedly. Reported
``details.total`` text and speech counters populate ``input_text_tokens``,
``output_text_tokens``, ``input_audio_tokens``, and ``output_audio_tokens``.
These counts are subsets of the inclusive totals. Missing or invalid counters
remain absent, while explicit zero counts are preserved.

Use a new connection for each prompt. Reusing input content containers within
one prompt preserves the sample offset origin. If a different prompt starts on
the same connection, tracing stops after flushing the first prompt because
the second prompt's offset origin has not been verified.

Consume or explicitly close the output stream (or use its async context
manager) to flush the last turn. Closing only the input half permits output
to drain. Final transcripts may arrive late, so a response is retained until
the next response begins or the stream ends.

This integration captures conversation text and audio when LLM Observability
is enabled. Audio stays in bounded in-memory buffers and is submitted
only as an inline WAV attachment.
"""
