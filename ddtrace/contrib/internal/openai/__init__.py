"""
The OpenAI integration instruments the OpenAI Python library to emit traces for requests made to the models,
completions, chat completions, images, embeddings, audio, files, and moderations endpoints.

All traces submitted from the OpenAI integration are tagged by:

- ``service``, ``env``, ``version``: see the `Unified Service Tagging docs <https://docs.datadoghq.com/getting_started/tagging/unified_service_tagging>`_.
- ``openai.request.endpoint``: OpenAI API endpoint used in the request.
- ``openai.request.method``: HTTP method type used in the request.
- ``openai.request.model``: OpenAI model used in the request.
- ``openai.organization.name``: OpenAI organization name used in the request.
- ``openai.organization.id``: OpenAI organization ID used in the request (when available).
- ``openai.user.api_key``: OpenAI API key used to make the request (obfuscated to match the OpenAI UI representation ``sk-...XXXX`` where ``XXXX`` is the last 4 digits of the key).


Streamed Responses Support
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The OpenAI integration **estimates** prompt and completion token counts for streamed completion/chat completion responses if
``stream_options["include_usage"]`` is set to ``False`` in the request. This is because the ``usage`` field is not returned
by default in streamed completion/chat completions, which is what the integration relies on for reporting token metrics.

The ``_est_tokens`` function implements token count estimations. It returns the average of simple
token estimation techniques that do not rely on installing a tokenizer.


Enabling
~~~~~~~~

The OpenAI integration is enabled automatically when you use
:ref:`ddtrace-run<ddtracerun>` or :ref:`import ddtrace.auto<ddtraceauto>`.

Note that these commands also enable the ``requests`` and ``aiohttp``
integrations which trace HTTP requests from the OpenAI library.

Alternatively, use :func:`patch() <ddtrace.patch>` to manually enable the OpenAI integration::

    from ddtrace import config, patch

    # Note: be sure to configure the integration before calling ``patch()``!
    # eg. config.openai["logs_enabled"] = True

    patch(openai=True)

    # to trace synchronous HTTP requests from the OpenAI library
    # patch(openai=True, requests=True)

    # to trace asynchronous HTTP requests from the OpenAI library
    # patch(openai=True, aiohttp=True)


Realtime token usage
~~~~~~~~~~~~~~~~~~~~

LLM Observability preserves the Realtime API's audio and cached-token breakdown
when reported: ``input_audio_tokens``, ``output_audio_tokens``,
``cache_audio_read_tokens``, and ``cache_read_input_tokens``. It also records
``input_text_tokens``, ``output_text_tokens``, ``input_image_tokens``,
``cache_text_read_tokens``, and ``cache_image_read_tokens`` when reported. Modality and cache counts
are subsets of the existing input/output totals, so those totals remain unchanged.
Missing breakdowns remain absent rather than being reported as zero. These metrics
allow the backend to apply separate text, audio, and cached-audio rates.


Realtime input recordings
~~~~~~~~~~~~~~~~~~~~~~~~~

Input recordings are trimmed to the provider's speech-start offset, including its
prefix padding. When an input recording cannot be aligned safely with the speech
phase, LLM Observability omits its audio attachment and records
``input_audio_alignment="unavailable"`` in the response metadata. Transcripts and
audio presence markers remain available. VAD trimming applies only to microphone
appends; standalone audio items remain intact. Alignment is retried when microphone
samples arrive after a speech-start event.


Realtime output playback
~~~~~~~~~~~~~~~~~~~~~~~~

Assistant audio recordings remain amendable through estimated playback from the first
response. A reported playback truncation caps both the stored recording and its
agent-speech window. Audio turns can therefore be submitted after generation completes;
a new response or connection cleanup flushes remaining holds.

Playback timing remains estimated. The agent-speech phase starts when the first
output audio chunk is received and ends after the estimated played duration.
Client buffering and device latency can shift actual playback later; this variable
offset is not measured or corrected. A reported truncation caps the recording and
phase duration, but does not establish the device's playback start time. Transcripts
remain the provider's generated text because word-level playback boundaries are unavailable.


Generation metadata retains the settings in effect when the response started;
settings from a replaced session do not carry into a new session. Reconnect targets
use the actual WebSocket handshake, including client defaults, and take effect only
after the SDK completes recovery. Unfinished generations from a replaced call or a
failed recovery end at the original disconnect time.

Recovery preserves queued microphone recordings when their delivery and the new
input-buffer origin are known. Audio queued after an explicit format update keeps
that selected codec through the replacement session's initial default settings.
If the codec changes after audio has entered the recovery queue, the recording
is omitted and its alignment is marked unavailable. When alignment is uncertain, input metadata records
``input_audio_alignment="unavailable"`` and omits the recording, while queued text,
transcripts and audio presence remain.


Configuration
~~~~~~~~~~~~~

.. py:data:: ddtrace.config.openai["service"]

   The service name reported by default for OpenAI requests.

   Alternatively, set this option with the ``DD_OPENAI_SERVICE`` environment variable.


.. py:data:: DD_OPENAI_REALTIME_ENABLED

   Enables instrumentation of the OpenAI Realtime API. Set to ``false`` to disable Realtime
   instrumentation while keeping the rest of the OpenAI integration enabled.

   Default: ``true``
"""  # noqa: E501
