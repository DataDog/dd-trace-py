"""Measure the per-request cost of the openai endpoint hooks.

The customer entry point is ``client.chat.completions.create()`` on a patched
openai SDK: ``ddtrace/contrib/internal/openai/patch.py:_traced_endpoint`` runs
``_EndpointHook.handle_request`` (which calls ``_record_request``) on every
request, and streaming requests additionally run
``_BaseCompletionHook._handle_streamed_response`` when the response is recorded.
This scenario drives those two hooks directly with prepared span/kwargs/stream
fixtures so the timed region contains only the hook work, not SDK client or HTTP
cost. One loop iteration is one request's hook call.
"""

import bm

# A streaming chat completion body in the shape the openai SDK returns for
# ``client.chat.completions.create(stream=True)``. The benchmark wraps the
# stream but never consumes it, so the body only needs a representative shape.
_STREAM_SSE_BODY = (
    'data: {"id": "chatcmpl-benchmark", "object": "chat.completion.chunk", "created": 0, '
    '"model": "gpt-4o-mini", "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": null}]}\n\n'
    'data: {"id": "chatcmpl-benchmark", "object": "chat.completion.chunk", "created": 0, '
    '"model": "gpt-4o-mini", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}\n\n'
    "data: [DONE]\n\n"
).encode()

# A chat completion request as customers send it: a system and a user message
# with string content, the common model, and typical sampling parameters.
_CHAT_KWARGS = {
    "messages": [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Summarize this quarter's incident report."},
    ],
    "model": "gpt-4o-mini",
    "temperature": 0.7,
    "max_tokens": 512,
}


class OpenAIEndpointHooks(bm.Scenario):
    mode: str
    cprofile_loops: int = 0

    def run(self):
        import httpx
        import openai

        from ddtrace._trace.span import Span
        from ddtrace.contrib.internal.openai._endpoint_hooks import _ChatCompletionHook

        hook = _ChatCompletionHook()
        span = Span(name="openai.chat.completions.create", service="openai", resource="chat.completions.create")

        if self.mode in ("chat-record-request", "chat-record-request-nostream"):
            streamed = self.mode == "chat-record-request"
            if not streamed:
                # A non-streaming request is never mutated by the hook, so one
                # kwargs dict is reused for every loop iteration.
                no_stream_kwargs = dict(_CHAT_KWARGS, stream=False)

                def run_record_request(loops):
                    for _ in range(loops):
                        hook._record_request(None, None, span, (), no_stream_kwargs)

            else:

                def run_record_request(loops):
                    for _ in range(loops):
                        # The hook opts streaming requests into usage accounting
                        # by mutating kwargs (stream_options), so build fresh
                        # kwargs per request like a real caller does.
                        hook._record_request(None, None, span, (), dict(_CHAT_KWARGS, stream=True))

            yield run_record_request
            return

        if self.mode == "chat-streamed-response":
            client = openai.OpenAI(api_key="sk-not-a-real-key")
            response = httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
                content=_STREAM_SSE_BODY,
            )
            # The Stream object the SDK returns for a streaming request; the
            # openai >= 1.6 branch of _handle_streamed_response wraps it.
            stream = openai.Stream(cast_to=object, response=response, client=client)
            kwargs = dict(_CHAT_KWARGS, stream=True, stream_options={"include_usage": True})

            def run_streamed_response(loops):
                for _ in range(loops):
                    traced = hook._handle_streamed_response(None, span, kwargs, stream, operation_type="chat")
                    # The benchmark never consumes the stream, and consuming it
                    # (chunk parsing, handler.process_chunk) is customer-side
                    # work outside this hook call. Opt the fresh handler out of
                    # the __del__ finalize path so GC of the wrapper stays free
                    # inside the timed loop.
                    traced._self_handler._finalized = True

            yield run_streamed_response
            return

        raise ValueError("Unknown mode: %s" % self.mode)
