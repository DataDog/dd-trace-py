"""The anthropic.stream.created hook on the event source of the SDK streams."""

import asyncio
from functools import cached_property
import gc
import json

import pytest

from ddtrace.contrib.internal._sdk_streams import ANTHROPIC_STREAM_CREATED
from ddtrace.internal import core


MODEL = "claude-3-opus-20240229"


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _message_body(text="Hello"):
    message = {
        "id": "msg_hook",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 0},
    }
    return b"".join(
        [
            _sse("message_start", {"type": "message_start", "message": message}),
            _sse(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            ),
            _sse(
                "content_block_delta",
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            ),
            _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            _sse("message_stop", {"type": "message_stop"}),
        ]
    )


def _httpx(anthropic):
    """The httpx module of this SDK version (anthropic>=2 uses httpx2)."""
    return getattr(anthropic._base_client, "httpx2", None) or anthropic._base_client.httpx


def _client(anthropic, is_async=False):
    httpx = _httpx(anthropic)

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_message_body())

    transport = httpx.MockTransport(handler)
    if is_async:
        return anthropic.AsyncAnthropic(api_key="<not-a-real-key>", http_client=httpx.AsyncClient(transport=transport))
    return anthropic.Anthropic(api_key="<not-a-real-key>", http_client=httpx.Client(transport=transport))


def _without_text_deltas(events):
    for event in events:
        if event.type != "content_block_delta":
            yield event


async def _async_without_text_deltas(events):
    async for event in events:
        if event.type != "content_block_delta":
            yield event


@pytest.fixture
def stream_listener():
    """Record the stream.created events and drop the text deltas of every stream."""
    seen = []

    def listener(events):
        seen.append((events.response.request.url.path, events.is_async))
        replace = _async_without_text_deltas if events.is_async else _without_text_deltas
        events.iterator = replace(events.iterator)

    core.on(ANTHROPIC_STREAM_CREATED, listener)
    try:
        yield seen
    finally:
        core.reset_listeners(ANTHROPIC_STREAM_CREATED, listener)


def _messages():
    return [{"role": "user", "content": "Hi"}]


def test_create_stream_reads_the_replaced_events(anthropic, stream_listener):
    stream = _client(anthropic).messages.create(model=MODEL, max_tokens=8, messages=_messages(), stream=True)

    assert [event.type for event in stream].count("content_block_delta") == 0
    assert stream_listener == [("/v1/messages", False)]


def test_message_stream_accumulates_the_replaced_events(anthropic, stream_listener):
    """The SDK message accumulator reads the replaced events, so its final message has no text."""
    with _client(anthropic).messages.stream(model=MODEL, max_tokens=8, messages=_messages()) as stream:
        final = stream.get_final_message()

    assert [block.text for block in final.content] == [""]
    assert ("/v1/messages", False) in stream_listener


@pytest.mark.asyncio
async def test_async_message_stream_accumulates_the_replaced_events(anthropic, stream_listener):
    async with _client(anthropic, is_async=True).messages.stream(
        model=MODEL, max_tokens=8, messages=_messages()
    ) as stream:
        final = await stream.get_final_message()

    assert [block.text for block in final.content] == [""]
    assert ("/v1/messages", True) in stream_listener


def test_stream_unchanged_without_listener(anthropic):
    with _client(anthropic).messages.stream(model=MODEL, max_tokens=8, messages=_messages()) as stream:
        final = stream.get_final_message()

    assert [block.text for block in final.content] == ["Hello"]


def test_listener_that_keeps_the_events_leaves_the_stream_unchanged(anthropic):
    seen = []

    def listener(events):
        seen.append(events.response.request.url.path)

    core.on(ANTHROPIC_STREAM_CREATED, listener)
    try:
        with _client(anthropic).messages.stream(model=MODEL, max_tokens=8, messages=_messages()) as stream:
            final = stream.get_final_message()
    finally:
        core.reset_listeners(ANTHROPIC_STREAM_CREATED, listener)

    assert [block.text for block in final.content] == ["Hello"]
    assert "/v1/messages" in seen


class _WithoutTextDeltas:
    """An SSE decoder wrapper that drops the text deltas, to tell a late decoder from the default one."""

    def __init__(self, decoder):
        self._decoder = decoder

    def iter_bytes(self, iterator):
        for sse in self._decoder.iter_bytes(iterator):
            if sse.event != "content_block_delta":
                yield sse


def test_listener_sees_the_events_of_a_decoder_set_after_the_constructor(anthropic):
    """Like BedrockStream, a subclass that sets its decoder after super().__init__ keeps it."""
    httpx = _httpx(anthropic)

    class _LateDecoderStream(anthropic.Stream):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._decoder = _WithoutTextDeltas(self._decoder)

    seen = []

    def listener(events):
        source = events.iterator
        events.iterator = (seen.append(event.type) or event for event in source)

    core.on(ANTHROPIC_STREAM_CREATED, listener)
    try:
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx.Response(200, request=request, content=_message_body())
        stream = _LateDecoderStream(
            cast_to=anthropic.types.RawMessageStreamEvent, response=response, client=_client(anthropic)
        )
        types = [event.type for event in stream]
    finally:
        core.reset_listeners(ANTHROPIC_STREAM_CREATED, listener)

    assert (
        types == seen == ["message_start", "content_block_start", "content_block_stop", "message_delta", "message_stop"]
    )


def _require_lazy_iterator(stream_cls):
    if not isinstance(getattr(stream_cls, "_iterator", None), cached_property):
        pytest.skip("this SDK sets the stream iterator in __init__")


def _client_tracking_close(anthropic, closed, is_async):
    """A client whose streamed response body records when it is closed, one SSE event per chunk."""
    httpx = _httpx(anthropic)
    chunks = [event + b"\n\n" for event in _message_body().split(b"\n\n") if event]

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield from chunks

        def close(self):
            closed.append("closed")

    class AsyncBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

        async def aclose(self):
            closed.append("closed")

    def handler(request):
        body = AsyncBody() if is_async else Body()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    transport = httpx.MockTransport(handler)
    if is_async:
        return anthropic.AsyncAnthropic(api_key="<not-a-real-key>", http_client=httpx.AsyncClient(transport=transport))
    return anthropic.Anthropic(api_key="<not-a-real-key>", http_client=httpx.Client(transport=transport))


def test_dropped_partly_read_stream_closes_its_response(anthropic, stream_listener):
    """anthropic>=2 makes its events from a copy of the stream; a dropped, partly read stream still closes."""
    _require_lazy_iterator(anthropic.Stream)
    closed = []
    client = _client_tracking_close(anthropic, closed, is_async=False)
    stream = client.messages.create(model=MODEL, max_tokens=8, messages=_messages(), stream=True)
    # Each __next__ reads the SDK's _iterator again: it is the listener's replacement, which drops the delta.
    assert [stream.__next__().type for _ in range(3)] == ["message_start", "content_block_start", "content_block_stop"]

    gc.disable()
    try:
        del stream
        assert closed == ["closed"]
    finally:
        gc.enable()


@pytest.mark.asyncio
async def test_async_dropped_partly_read_stream_closes_its_response(anthropic, stream_listener):
    _require_lazy_iterator(anthropic.AsyncStream)
    closed = []
    client = _client_tracking_close(anthropic, closed, is_async=True)
    stream = await client.messages.create(model=MODEL, max_tokens=8, messages=_messages(), stream=True)
    events = [(await stream.__anext__()).type for _ in range(3)]
    assert events == ["message_start", "content_block_start", "content_block_stop"]

    gc.disable()
    try:
        del stream
        # The event loop closes dropped async generators in tasks of its own.
        for _ in range(10):
            await asyncio.sleep(0)
        assert closed == ["closed"]
    finally:
        gc.enable()
