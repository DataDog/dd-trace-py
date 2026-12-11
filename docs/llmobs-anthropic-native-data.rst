:orphan:

Anthropic native-data boundary
==============================

This entry describes Anthropic's request and stream boundary after its stream-error
ownership refactor. Other providers and normalized native-data contracts are separate work.

Ownership
---------

``ddtrace/contrib/internal/anthropic/patch.py`` emits ``LlmRequestEvent`` with the
request kwargs, native Messages instance, model, and response. For raw or streaming
HTTP response wrappers, the integration reads and parses the wrapper, retaining
its return value for the application.

``ddtrace/llmobs/_subscribers.py`` selects the extractor by component and retains
it on each started request. Unpatch removes admission and the cached extractor
for new requests. An in-flight request keeps its original extractor across repatching.
The listeners also support APM shadow tags while LLMObs submission is disabled.

``ddtrace/llmobs/_integrations/anthropic.py`` owns content, tools, media, usage,
provider attribution, and LLMObs extraction. Tracing owns span creation, error
recording, and completion. The adapter retains access to the request span when
constructing its stream handler; this refactor does not establish package independence.

Retained native data
--------------------

* ``request_kwargs`` retains provider-shaped messages, system instructions, tool
  definitions, and generation parameters. Message content may contain SDK objects.
* ``instance`` is the SDK Messages resource. Extraction uses its client base URL
  for provider and proxy attribution. The request model is supplied separately.
* ``response`` is a native Message, a parsed response wrapper, or a reconstructed
  dictionary for a stream. Unrecognized or failed parse results retain the wrapper.
* The stream handler retains native chunks until completion. The reconstructed
  dictionary remains provider-specific; it is not a normalized request/result contract.

``messages`` and ``system`` supply input messages. ``tools[].name``,
``description``, and ``input_schema`` supply tool definitions. Generation parameters
supply request metadata. Native or dictionary ``role`` and ``content`` fields
supply output text, thinking, and tool calls/results. ``stop_reason``, or a stream's
reconstructed ``finish_reason``, supplies response metadata when present.

Usage extraction reads input and output tokens, cache reads and writes, cache-write
TTL splits, and billed web-search counts. It includes cache tokens in input totals.
Legacy cache-write counts fall back to the five-minute category. Image extraction
retains its existing per-image guards and cumulative-budget limitation.

Stream completion
-----------------

The integration reconstructs content, tool JSON, stop reason, and usage from native
start/delta/stop events. SDK ``text_stream``, ``until_done``, and final-message
helpers consume through the traced proxy.

On failure, ``BaseAnthropicStreamHandler.finalize_stream`` emits
``ContextExceptionEvent`` before reconstructing the response and dispatching the
ended event. The shared handler's completion guard admits finalization once.
The inherited direct span-error write is bypassed. Tracing records the failure
before LLMObs extracts partial output and before tracing finishes the span.
Context-body and SDK cleanup exceptions use the same completion path.

A response can exist on an errored span, including after an AI Guard decision.
Extraction therefore checks response presence rather than requiring success.
Early close retains only the chunks and usage observed before completion.

Preservation coverage and deferred work
---------------------------------------

``tests/contrib/anthropic/test_anthropic_lifecycle.py`` covers sync and async
stream errors/cancellation, partial output and usage, early close, parent restoration,
exactly-once error recording and completion, disabled-submission shadow tags,
manual/deferred tracing, listener restoration, and in-flight repatching.
Existing ``test_anthropic_llmobs.py`` and ``test_anthropic_raw_response.py`` cover
request results/errors, tools, media, cache usage, patch/enable ordering, raw response
parsing, and cancellation during a response-body read. Test names describe assertions;
validation receipts record the executed SDK and Python versions.

Changes to initial-request cancellation and stream-manager entry behavior require
separate behavior fixes. Normalized messages/results/usage, SDK extraction changes,
package separation, and other provider cleanup remain deferred.
