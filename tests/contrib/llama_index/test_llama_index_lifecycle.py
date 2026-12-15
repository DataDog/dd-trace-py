"""SDK-backed preservation tests for deferred LlamaIndex stream completion."""

import asyncio
from contextlib import contextmanager
from unittest import mock

from llama_index.core.llms import ChatMessage
from llama_index.llms.openai import OpenAI
import openai
import pytest

from ddtrace.contrib.internal.openai.patch import patch as patch_openai
from ddtrace.contrib.internal.openai.patch import unpatch as unpatch_openai
from ddtrace.internal import core
from ddtrace.internal._exceptions import DDBlockException
from ddtrace.internal.core.exception import ContextExceptionEvent
from ddtrace.internal.span_bus import span_from_context
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY
from ddtrace.llmobs._subscribers import integration_for
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.trace import Span


CASSETTE = "llama_index_chat_stream.yaml"
MESSAGES = [ChatMessage(role="user", content="Hello")]
# Chunks the provider yields before failing; the second carries the first content delta.
CHUNKS_BEFORE_ERROR = 2


@pytest.fixture
def lifecycle(llama_index, llama_index_llmobs):
    started, finishing, errors = [], [], []

    def on_started(ctx):
        started.append(span_from_context(ctx))

    def on_finishing(ctx):
        finishing.append(span_from_context(ctx))

    def on_error(event):
        errors.append((span_from_context(event.context), event.exc_info[1]))

    core.on("context.started.llm.request", on_started)
    core.on("span.finishing.llm.request", on_finishing)
    core.on(ContextExceptionEvent.event_name, on_error)
    try:
        yield started, finishing, errors
    finally:
        core.reset_listeners("context.started.llm.request", on_started)
        core.reset_listeners("span.finishing.llm.request", on_finishing)
        core.reset_listeners(ContextExceptionEvent.event_name, on_error)


@pytest.fixture
def openai_patched():
    patch_openai()
    try:
        yield
    finally:
        unpatch_openai()


@contextmanager
def _provider_fails_mid_stream(error):
    """Make the OpenAI SDK stream raise after CHUNKS_BEFORE_ERROR chunks, as a dropped connection would."""
    stream_iter = openai.Stream.__iter__
    astream_iter = openai.AsyncStream.__aiter__

    def failing_iter(self):
        for i, chunk in enumerate(stream_iter(self)):
            if i == CHUNKS_BEFORE_ERROR:
                raise error
            yield chunk

    async def failing_aiter(self):
        i = 0
        async for chunk in astream_iter(self):
            if i == CHUNKS_BEFORE_ERROR:
                raise error
            i += 1
            yield chunk

    with (
        mock.patch.object(openai.Stream, "__iter__", failing_iter),
        mock.patch.object(openai.AsyncStream, "__aiter__", failing_aiter),
    ):
        yield


@contextmanager
def _record_error_writes():
    writes = []
    set_exc_info = Span.set_exc_info

    def record(span, *args):
        writes.append(span)
        return set_exc_info(span, *args)

    with mock.patch.object(Span, "set_exc_info", record):
        yield writes


async def _consume(is_async, consume_with_next=False):
    llm = OpenAI(model="gpt-4o-mini", max_tokens=100)
    chunks = []
    if is_async:
        stream = await llm.astream_chat(messages=MESSAGES)
        if consume_with_next:
            while True:
                try:
                    chunks.append(await stream.__anext__())
                except StopAsyncIteration:
                    break
        else:
            async for chunk in stream:
                chunks.append(chunk)
    else:
        stream = llm.stream_chat(messages=MESSAGES)
        if consume_with_next:
            while True:
                try:
                    chunks.append(next(stream))
                except StopIteration:
                    break
        else:
            for chunk in stream:
                chunks.append(chunk)
    return chunks


def _llama_spans(spans):
    return [span for span in spans if span.name == "llama_index.request"]


def _assert_finished(lifecycle, tracer, parent, error=None):
    started, finishing, errors = lifecycle
    llama_started = _llama_spans(started)
    assert len(llama_started) == 1
    span = llama_started[0]
    assert _llama_spans(finishing) == [span]
    assert span.finished
    assert span.parent_id == parent.span_id
    assert tracer.current_span() is parent
    assert span.get_tag("llama_index.request.model") == "gpt-4o-mini"
    assert span.get_tag("llama_index.request.provider") == "openai"
    llama_errors = [exc for errored, exc in errors if errored is span]
    if error is not None:
        assert llama_errors == [error]
        assert span.error == 1
        assert span.get_tag("error.message") == str(error)
        assert span.get_tag("error.stack")
    else:
        assert llama_errors == []
        assert span.error == 0
    return span


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("consume_with_next", [False, True])
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError, DDBlockException])
@pytest.mark.parametrize("enabled", [False, True])
async def test_partial_stream_error(lifecycle, tracer, request_vcr, is_async, consume_with_next, error_type, enabled):
    error = error_type("stream interrupted")
    if not enabled:
        LLMObs.disable()
    integration = integration_for("llama_index")
    extracted_errors = []
    extract = integration.llmobs_set_tags

    def extract_with_error(span, *args, **kwargs):
        extracted_errors.append(span.error)
        return extract(span, *args, **kwargs)

    with (
        request_vcr.use_cassette(CASSETTE),
        tracer.trace("parent") as parent,
        mock.patch.object(integration, "llmobs_set_tags", extract_with_error),
        _record_error_writes() as error_writes,
        _provider_fails_mid_stream(error),
    ):
        with pytest.raises(error_type) as raised:
            await _consume(is_async, consume_with_next)
        assert raised.value is error
        span = _assert_finished(lifecycle, tracer, parent, error)

    # Tracing records the error once, before LLMObs extracts the response.
    assert error_writes == [span]
    assert extracted_errors == [1]
    assert span.get_metric(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY) == int(enabled)
    assert span.get_tag("_dd.llmobs.span_kind") == "llm"
    if enabled:
        data = _get_llmobs_data_metastruct(span)
        # Errored LlamaIndex LLM spans omit partial output and usage.
        assert data["meta"]["output"]["messages"] == [{"content": "", "role": ""}]
        assert "metrics" not in data or not data["metrics"]


@pytest.mark.parametrize("is_async", [False, True])
async def test_early_close(lifecycle, tracer, request_vcr, is_async):
    llm = OpenAI(model="gpt-4o-mini", max_tokens=100)
    with request_vcr.use_cassette(CASSETTE), tracer.trace("parent") as parent:
        if is_async:
            stream = await llm.astream_chat(messages=MESSAGES)
            iterator = stream.__aiter__()
            for _ in range(CHUNKS_BEFORE_ERROR):
                await iterator.__anext__()
            await iterator.aclose()
        else:
            stream = llm.stream_chat(messages=MESSAGES)
            iterator = iter(stream)
            for _ in range(CHUNKS_BEFORE_ERROR):
                next(iterator)
            iterator.close()
        span = _assert_finished(lifecycle, tracer, parent)

    data = _get_llmobs_data_metastruct(span)
    assert data["meta"]["output"]["messages"] == [{"content": "Hello", "role": "assistant"}]


@pytest.mark.parametrize("is_async", [False, True])
async def test_stream_completes_once(lifecycle, tracer, request_vcr, is_async):
    with request_vcr.use_cassette(CASSETTE), tracer.trace("parent") as parent:
        chunks = await _consume(is_async)
        span = _assert_finished(lifecycle, tracer, parent)

    assert chunks
    data = _get_llmobs_data_metastruct(span)
    assert data["meta"]["output"]["messages"] == [{"content": chunks[-1].message.content, "role": "assistant"}]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("provider_error", [False, True])
async def test_nested_provider_stream(
    lifecycle, openai_patched, tracer, llama_index_llmobs, request_vcr, is_async, provider_error
):
    """A LlamaIndex stream wraps the OpenAI SDK stream: both spans nest, finish once, and share the error."""
    error = RuntimeError("connection dropped")
    started, finishing, errors = lifecycle
    with (
        request_vcr.use_cassette(CASSETTE),
        tracer.trace("parent") as parent,
        _record_error_writes() as error_writes,
    ):
        if provider_error:
            with _provider_fails_mid_stream(error), pytest.raises(RuntimeError) as raised:
                await _consume(is_async)
            assert raised.value is error
        else:
            await _consume(is_async)
        llama_span = _assert_finished(lifecycle, tracer, parent, error if provider_error else None)

    openai_spans = [span for span in started if span.name == "openai.request"]
    assert len(openai_spans) == 1
    openai_span = openai_spans[0]
    assert openai_span.parent_id == llama_span.span_id
    assert openai_span.finished
    assert [span for span in finishing if span is openai_span] == [openai_span]
    if provider_error:
        # Each layer records the provider failure on its own span exactly once.
        assert openai_span.error == 1
        assert [exc for span, exc in errors if span is openai_span] == [error]
        assert sorted(error_writes, key=id) == sorted([llama_span, openai_span], key=id)
    else:
        assert openai_span.error == 0
        assert errors == []
        assert error_writes == []

    llmobs_spans = [span for span in (llama_span, openai_span) if _get_llmobs_data_metastruct(span)]
    assert llmobs_spans == [llama_span, openai_span]
    assert _get_llmobs_data_metastruct(openai_span)["parent_id"] == str(llama_span.span_id)
