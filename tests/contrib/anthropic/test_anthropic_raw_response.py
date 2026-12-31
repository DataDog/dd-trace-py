import asyncio
import json

import pytest

from ddtrace.internal.utils.version import parse_version
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from tests.contrib.anthropic.utils import httpx


MODEL = "claude-3-opus-20240229"
CREATE_KWARGS = dict(model=MODEL, max_tokens=15, messages=[{"role": "user", "content": "Hello"}])
EXPECTED_OUTPUT = [{"content": "hi there", "role": "assistant"}]
EXPECTED_METRICS = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}


def _messages_response(request):
    body = {
        "id": "msg_raw",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": "hi there"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }
    return httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps(body).encode())


async def _async_messages_response(request):
    return _messages_response(request)


def _sync_client(anthropic):
    return anthropic.Anthropic(
        api_key="<not-a-real-key>", http_client=httpx.Client(transport=httpx.MockTransport(_messages_response))
    )


def _async_client(anthropic):
    return anthropic.AsyncAnthropic(
        api_key="<not-a-real-key>",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_async_messages_response)),
    )


def _assert_recorded(test_spans):
    spans = [s for trace in test_spans.pop_traces() for s in trace]
    assert len(spans) == 1
    data = _get_llmobs_data_metastruct(spans[0])
    assert data["meta"]["output"]["messages"] == EXPECTED_OUTPUT
    for key, value in EXPECTED_METRICS.items():
        assert data["metrics"][key] == value


def test_with_raw_response_records_output(anthropic, anthropic_llmobs, test_spans):
    raw = _sync_client(anthropic).messages.with_raw_response.create(**CREATE_KWARGS)
    assert raw.parse().content[0].text == "hi there"
    _assert_recorded(test_spans)


def test_with_streaming_response_records_output(anthropic, anthropic_llmobs, test_spans):
    with _sync_client(anthropic).messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
        assert raw.parse().content[0].text == "hi there"
    _assert_recorded(test_spans)


async def test_async_with_raw_response_records_output(anthropic, anthropic_llmobs, test_spans):
    raw = await _async_client(anthropic).messages.with_raw_response.create(**CREATE_KWARGS)
    parsed = raw.parse()
    if hasattr(parsed, "__await__"):
        parsed = await parsed
    assert parsed.content[0].text == "hi there"
    _assert_recorded(test_spans)


async def test_async_with_streaming_response_records_output(anthropic, anthropic_llmobs, test_spans):
    async with _async_client(anthropic).messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
        parsed = await raw.parse()
        assert parsed.content[0].text == "hi there"
    _assert_recorded(test_spans)


class _FailingBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, exc):
        self._exc = exc
        self.closed = False

    def close(self):
        self.closed = True

    async def aclose(self):
        self.closed = True

    def __iter__(self):
        raise self._exc
        yield b""

    async def __aiter__(self):
        raise self._exc
        yield b""


def _failing_body_response(body):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=body)

    return handler


def _body_read_timeout_type(anthropic):
    """Return the error type that a caller sees when the transport times out reading a successful body.

    anthropic 2.18 wraps the body of a successful response and raises its own APITimeoutError, with the
    transport error as its cause. Earlier SDKs let the transport error through.
    """
    if parse_version(anthropic.__version__) >= (2, 18):
        return anthropic.APITimeoutError
    return httpx.ReadTimeout


def _assert_read_timeout_cause(anthropic, exc):
    if parse_version(anthropic.__version__) >= (2, 18):
        assert isinstance(exc.__cause__, httpx.ReadTimeout)


def _assert_errored(test_spans, exc_type):
    spans = [s for trace in test_spans.pop_traces() for s in trace]
    assert len(spans) == 1
    assert spans[0].error == 1
    assert spans[0].get_tag("error.type").endswith(exc_type.__name__)


def test_with_streaming_response_body_read_error_propagates(anthropic, anthropic_llmobs, test_spans):
    body = _FailingBody(httpx.ReadTimeout("body read timed out"))
    client = anthropic.Anthropic(
        api_key="<not-a-real-key>",
        http_client=httpx.Client(transport=httpx.MockTransport(_failing_body_response(body))),
        max_retries=0,
    )
    expected = _body_read_timeout_type(anthropic)
    with pytest.raises(expected) as exc_info:
        with client.messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
            raw.parse()
    _assert_read_timeout_cause(anthropic, exc_info.value)
    _assert_errored(test_spans, expected)
    assert body.closed


async def test_async_with_streaming_response_body_read_error_propagates(anthropic, anthropic_llmobs, test_spans):
    body = _FailingBody(httpx.ReadTimeout("body read timed out"))

    async def handler(request):
        return _failing_body_response(body)(request)

    client = anthropic.AsyncAnthropic(
        api_key="<not-a-real-key>",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    expected = _body_read_timeout_type(anthropic)
    with pytest.raises(expected) as exc_info:
        async with client.messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
            await raw.parse()
    _assert_read_timeout_cause(anthropic, exc_info.value)
    _assert_errored(test_spans, expected)
    assert body.closed


async def test_async_with_streaming_response_cancelled_body_read_finishes_span(anthropic, anthropic_llmobs, test_spans):
    body = _FailingBody(asyncio.CancelledError())

    async def handler(request):
        return _failing_body_response(body)(request)

    client = anthropic.AsyncAnthropic(
        api_key="<not-a-real-key>",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    with pytest.raises(asyncio.CancelledError):
        async with client.messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
            await raw.parse()
    _assert_errored(test_spans, asyncio.CancelledError)
    assert body.closed


class _FailingCloseBody(_FailingBody):
    async def aclose(self):
        self.closed = True
        raise RuntimeError("close failed")


async def test_async_with_streaming_response_close_error_keeps_read_error(anthropic, anthropic_llmobs, test_spans):
    if httpx.__name__ == "httpx2":
        # httpx2 closes the stream in a finally inside Response.aiter_raw, so its own close error
        # replaces the read error before the integration sees it; uninstrumented callers get the
        # same RuntimeError. Only httpx leaves the close to the integration's cleanup.
        pytest.skip("httpx2 raises the stream's close error itself during a failed read")
    body = _FailingCloseBody(httpx.ReadTimeout("body read timed out"))

    async def handler(request):
        return _failing_body_response(body)(request)

    client = anthropic.AsyncAnthropic(
        api_key="<not-a-real-key>",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    with pytest.raises(httpx.ReadTimeout):
        async with client.messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
            await raw.parse()
    _assert_errored(test_spans, httpx.ReadTimeout)
    assert body.closed


def test_with_streaming_response_body_stays_readable(anthropic, anthropic_llmobs, test_spans):
    with _sync_client(anthropic).messages.with_streaming_response.create(**CREATE_KWARGS) as raw:
        assert json.loads(b"".join(raw.iter_bytes()))["content"][0]["text"] == "hi there"
        assert raw.json()["id"] == "msg_raw"
    _assert_recorded(test_spans)


def test_wrapper_parse_failure_returns_wrapper_unchanged():
    from ddtrace.contrib.internal.anthropic.patch import _parse_wrapped_response

    class _BrokenWrapper:
        http_response = None

        def parse(self):
            raise ValueError("boom")

    wrapper = _BrokenWrapper()
    assert _parse_wrapped_response(wrapper) is wrapper


@pytest.mark.parametrize("resp", [None, object(), {"content": []}])
def test_non_wrapper_passes_through(resp):
    from ddtrace.contrib.internal.anthropic.patch import _parse_wrapped_response

    assert _parse_wrapped_response(resp) is resp


_SSE_EVENTS = [
    (
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": "msg_raw",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 7, "output_tokens": 1},
            },
        },
    ),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}}),
    (
        "content_block_delta",
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " there"}},
    ),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    (
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 3},
        },
    ),
    ("message_stop", {"type": "message_stop"}),
]
_SSE_BODY = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in _SSE_EVENTS).encode()


def _sse_response(request):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_SSE_BODY)


async def _async_sse_response(request):
    return _sse_response(request)


def _sync_sse_client(anthropic):
    return anthropic.Anthropic(
        api_key="<not-a-real-key>", http_client=httpx.Client(transport=httpx.MockTransport(_sse_response))
    )


def _async_sse_client(anthropic):
    return anthropic.AsyncAnthropic(
        api_key="<not-a-real-key>", http_client=httpx.AsyncClient(transport=httpx.MockTransport(_async_sse_response))
    )


def _text_of(events):
    return "".join(e.delta.text for e in events if e.type == "content_block_delta")


def test_with_raw_response_stream_records_output(anthropic, anthropic_llmobs, test_spans):
    raw = _sync_sse_client(anthropic).messages.with_raw_response.create(stream=True, **CREATE_KWARGS)
    assert _text_of(raw.parse()) == "hi there"
    _assert_recorded(test_spans)


def test_with_streaming_response_stream_records_output(anthropic, anthropic_llmobs, test_spans):
    with _sync_sse_client(anthropic).messages.with_streaming_response.create(stream=True, **CREATE_KWARGS) as raw:
        assert _text_of(raw.parse()) == "hi there"
    _assert_recorded(test_spans)


async def test_async_with_raw_response_stream_records_output(anthropic, anthropic_llmobs, test_spans):
    raw = await _async_sse_client(anthropic).messages.with_raw_response.create(stream=True, **CREATE_KWARGS)
    stream = raw.parse()
    if hasattr(stream, "__await__"):
        stream = await stream
    assert _text_of([e async for e in stream]) == "hi there"
    _assert_recorded(test_spans)


async def test_async_with_streaming_response_stream_records_output(anthropic, anthropic_llmobs, test_spans):
    client = _async_sse_client(anthropic)
    async with client.messages.with_streaming_response.create(stream=True, **CREATE_KWARGS) as raw:
        stream = await raw.parse()
        assert _text_of([e async for e in stream]) == "hi there"
    _assert_recorded(test_spans)


def _assert_finished(test_spans):
    spans = [s for trace in test_spans.pop_traces() for s in trace]
    assert len(spans) == 1
    assert spans[0].duration is not None


@pytest.mark.parametrize("read", [None, "iter_bytes", "next_parse"])
def test_with_streaming_response_stream_finishes_span_on_close(anthropic, anthropic_llmobs, test_spans, read):
    with _sync_sse_client(anthropic).messages.with_streaming_response.create(stream=True, **CREATE_KWARGS) as raw:
        if read == "iter_bytes":
            assert b"".join(raw.iter_bytes()) == _SSE_BODY
        elif read == "next_parse":
            events = iter(raw.parse())
            assert next(events).type == "message_start"
    _assert_finished(test_spans)


@pytest.mark.parametrize("read", [None, "iter_bytes", "next_parse"])
async def test_async_with_streaming_response_stream_finishes_span_on_close(
    anthropic, anthropic_llmobs, test_spans, read
):
    client = _async_sse_client(anthropic)
    async with client.messages.with_streaming_response.create(stream=True, **CREATE_KWARGS) as raw:
        if read == "iter_bytes":
            assert b"".join([chunk async for chunk in raw.iter_bytes()]) == _SSE_BODY
        elif read == "next_parse":
            events = (await raw.parse()).__aiter__()
            assert (await events.__anext__()).type == "message_start"
    _assert_finished(test_spans)
