"""Exercise OpenAI error reporting through the shared lifecycle subscribers."""

import asyncio
from unittest import mock

import pytest

from ddtrace.internal import core
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.version import parse_version
from ddtrace.llmobs._subscribers import integration_for
from ddtrace.llmobs._utils import get_llmobs_output_messages
from ddtrace.trace import tracer
from tests.contrib.openai.test_openai_stream_hook import MODEL
from tests.contrib.openai.test_openai_stream_hook import _client
from tests.contrib.openai.test_openai_stream_hook import _messages


@pytest.fixture
def lifecycle_errors():
    notifications = []
    finishing = []

    def on_exception(event):
        notifications.append(event.exc_info[1])

    def on_finishing(ctx):
        span = span_from_context(ctx)
        finishing.append((span.error, span.finished))

    core.on(ContextExceptionEvent.event_name, on_exception)
    core.on("span.finishing.llm.request", on_finishing)
    try:
        yield notifications, finishing
    finally:
        core.reset_listeners(ContextExceptionEvent.event_name, on_exception)
        core.reset_listeners("span.finishing.llm.request", on_finishing)


def test_request_error_reaches_subscriber_before_finishing(
    openai, openai_llmobs, test_spans, lifecycle_errors, monkeypatch
):
    client = _client(openai)
    error = ValueError("request failed")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(client.chat.completions, "_post", fail)
    with pytest.raises(ValueError) as raised:
        client.chat.completions.create(model=MODEL, messages=_messages())

    assert raised.value is error
    notifications, finishing = lifecycle_errors
    assert notifications == [error]
    assert finishing == [(1, False)]
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len(spans) == 1
    assert spans[0].get_tag("error.message") == "request failed"


@pytest.mark.parametrize("error_type", [ValueError, asyncio.CancelledError])
def test_stream_error_reaches_subscriber_before_finishing(
    openai, openai_llmobs, test_spans, lifecycle_errors, error_type
):
    if parse_version(openai.version.VERSION) < (1, 6):
        pytest.skip("This SDK uses the legacy stream lifecycle")
    response = _client(openai).chat.completions.create(model=MODEL, messages=_messages(), stream=True)
    iterator = iter(response)
    assert next(iterator).choices[0].delta.content == "Hello"
    error = error_type("stream failed")
    with pytest.raises(error_type) as raised:
        iterator.throw(error)

    assert raised.value is error
    notifications, finishing = lifecycle_errors
    assert notifications == [error]
    assert finishing == [(1, False)]
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len(spans) == 1
    assert get_llmobs_output_messages(spans[0]) == [{"content": "Hello", "role": "assistant"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [ValueError, asyncio.CancelledError])
async def test_async_stream_error_reaches_subscriber_before_finishing(
    openai, openai_llmobs, test_spans, lifecycle_errors, error_type
):
    if parse_version(openai.version.VERSION) < (1, 6):
        pytest.skip("This SDK uses the legacy stream lifecycle")
    response = await _client(openai, is_async=True).chat.completions.create(
        model=MODEL, messages=_messages(), stream=True
    )
    iterator = response.__aiter__()
    assert (await iterator.__anext__()).choices[0].delta.content == "Hello"
    error = error_type("stream failed")
    with pytest.raises(error_type) as raised:
        await iterator.athrow(error)

    assert raised.value is error
    notifications, finishing = lifecycle_errors
    assert notifications == [error]
    assert finishing == [(1, False)]
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    assert len(spans) == 1
    assert get_llmobs_output_messages(spans[0]) == [{"content": "Hello", "role": "assistant"}]


def test_stream_keeps_original_subscriber_after_repatch(openai, openai_llmobs, test_spans):
    from ddtrace.contrib.internal.openai.patch import patch
    from ddtrace.contrib.internal.openai.patch import unpatch

    original = integration_for("openai")
    with mock.patch.object(original, "llmobs_set_tags", wraps=original.llmobs_set_tags) as extract:
        with tracer.trace("parent") as parent:
            response = _client(openai).chat.completions.create(model=MODEL, messages=_messages(), stream=True)
            iterator = iter(response)
            assert next(iterator).choices[0].delta.content == "Hello"
            unpatch()
            patch()
            replacement = integration_for("openai")
            assert replacement is not original
            with mock.patch.object(replacement, "llmobs_set_tags", wraps=replacement.llmobs_set_tags) as replaced:
                list(iterator)
                extract.assert_called_once()
                replaced.assert_not_called()

    spans = [span for trace in test_spans.pop_traces() for span in trace]
    requests = [span for span in spans if span.name == "openai.request"]
    assert len(requests) == 1
    assert requests[0].parent_id == parent.span_id
    assert requests[0].finished
    assert get_llmobs_output_messages(requests[0]) == [{"content": "Hello", "role": "assistant"}]


@pytest.mark.subprocess(env={"_DD_GLOBAL_TRACER_INIT": "false"})
def test_deferred_manual_patch_preserves_request_and_stream_errors():
    import asyncio

    import openai

    import ddtrace
    from ddtrace.contrib.internal.openai.patch import patch
    from ddtrace.internal import core
    from ddtrace.internal.utils.version import parse_version
    from ddtrace.trace import tracer
    from tests.contrib.openai.test_openai_stream_hook import MODEL
    from tests.contrib.openai.test_openai_stream_hook import _client
    from tests.contrib.openai.test_openai_stream_hook import _messages
    from tests.utils import scoped_tracer

    # Supply the public tracer explicitly without running product startup.
    ddtrace.tracer = tracer
    patch()
    with scoped_tracer() as tracer:
        client = _client(openai)
        error = ValueError("request failed")

        def fail(*args, **kwargs):
            raise error

        client.chat.completions._post = fail
        try:
            client.chat.completions.create(model=MODEL, messages=_messages())
        except ValueError as raised:
            assert raised is error
        spans = tracer._span_aggregator.writer.pop()
        assert len(spans) == 1
        assert spans[0].error == 1
        assert spans[0].get_tag("error.message") == "request failed"

        if parse_version(openai.version.VERSION) >= (1, 6):
            response = _client(openai).chat.completions.create(model=MODEL, messages=_messages(), stream=True)
            iterator = iter(response)
            next(iterator)
            try:
                iterator.throw(error)
            except ValueError as raised:
                assert raised is error

            async def cancelled():
                response = await _client(openai, is_async=True).chat.completions.create(
                    model=MODEL, messages=_messages(), stream=True
                )
                iterator = response.__aiter__()
                await iterator.__anext__()
                try:
                    await iterator.athrow(asyncio.CancelledError("stream cancelled"))
                except asyncio.CancelledError:
                    pass

            asyncio.run(cancelled())
            spans = tracer._span_aggregator.writer.pop()
            assert len(spans) == 2
            assert all(span.finished and span.error == 1 for span in spans)
            assert {span.get_tag("error.type") for span in spans} == {
                "builtins.ValueError",
                "asyncio.exceptions.CancelledError",
            }
        assert tracer.current_span() is None
        assert core.has_listeners("context.exception")
