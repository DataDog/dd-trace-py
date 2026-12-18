"""SDK-backed preservation tests for deferred Anthropic request completion."""

import asyncio
from unittest.mock import patch

import pytest

from ddtrace.contrib.internal.anthropic.patch import patch as patch_anthropic
from ddtrace.contrib.internal.anthropic.patch import unpatch as unpatch_anthropic
from ddtrace.internal import core
from ddtrace.internal._exceptions import DDBlockException
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.span_bus import span_from_context
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._subscribers import integration_for
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.trace import Span
from tests.contrib.anthropic.test_anthropic_stream_hook import MODEL
from tests.contrib.anthropic.test_anthropic_stream_hook import _client


CREATE = dict(model=MODEL, max_tokens=8, messages=[{"role": "user", "content": "Hi"}])


@pytest.fixture
def lifecycle(anthropic, anthropic_llmobs):
    started, finishing, errors = [], [], []

    def on_started(ctx):
        started.append(span_from_context(ctx))

    def on_finishing(ctx):
        finishing.append(span_from_context(ctx))

    def on_error(event):
        errors.append(event.exc_info[1])

    core.on("context.started.llm.request", on_started)
    core.on("span.finishing.llm.request", on_finishing)
    core.on(ContextExceptionEvent.event_name, on_error)
    try:
        yield started, finishing, errors
    finally:
        core.reset_listeners("context.started.llm.request", on_started)
        core.reset_listeners("span.finishing.llm.request", on_finishing)
        core.reset_listeners(ContextExceptionEvent.event_name, on_error)


def _assert_finished(lifecycle, tracer, parent, error=None):
    started, finishing, errors = lifecycle
    assert len(started) == 1
    span = started[0]
    assert finishing == [span]
    assert span.finished
    assert span.parent_id == parent.span_id
    assert tracer.current_span() is parent
    assert span.name == "anthropic.request"
    assert span.get_tag("anthropic.request.model") == MODEL
    if error is not None:
        assert errors == [error]
        assert span.error == 1
        assert span.get_tag("error.message") == str(error)
        assert span.get_tag("error.stack")
    else:
        assert errors == []
        assert span.error == 0
    return span


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError, DDBlockException])
@pytest.mark.parametrize("operation", ["create", "stream"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_partial_stream_error(
    anthropic,
    lifecycle,
    tracer,
    is_async,
    error_type,
    operation,
    enabled,
):
    error = error_type("stream interrupted")

    if not enabled:
        LLMObs.disable()
    client = _client(anthropic, is_async=is_async)
    integration = integration_for("anthropic")
    extracted_errors = []
    extract = integration.llmobs_set_tags

    def extract_with_error(span, *args, **kwargs):
        extracted_errors.append(span.error)
        return extract(span, *args, **kwargs)

    error_writes = []
    set_exc_info = Span.set_exc_info

    def record_error(span, *args):
        error_writes.append(span)
        return set_exc_info(span, *args)

    try:
        with (
            tracer.trace("parent") as parent,
            patch.object(integration, "llmobs_set_tags", extract_with_error),
            patch.object(Span, "set_exc_info", record_error),
        ):
            if operation == "stream":
                stream = client.messages.stream(**CREATE)
            else:
                stream = client.messages.create(**CREATE, stream=True)
                if is_async:
                    stream = await stream
            # The started request must retain its extractor across a new patch generation.
            unpatch_anthropic()
            patch_anthropic()
            assert integration_for("anthropic") is not integration
            chunks = []
            with pytest.raises(error_type) as raised:
                if is_async:
                    async with stream as entered:
                        iterator = entered.__aiter__()
                        async for chunk in iterator:
                            chunks.append(chunk)
                            if chunk.type == "message_delta":
                                break
                        await iterator.athrow(error)
                else:
                    with stream as entered:
                        iterator = iter(entered)
                        for chunk in iterator:
                            chunks.append(chunk)
                            if chunk.type == "message_delta":
                                break
                        iterator.throw(error)
            assert raised.value is error
            span = _assert_finished(lifecycle, tracer, parent, error)
            assert chunks
            assert extracted_errors == [1]
            assert error_writes == [span]
            assert span.get_metric(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY) == int(enabled)
            assert span.get_metric(LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY) == 1
            assert span.get_metric(LLMOBS_APM_SHADOW_OUTPUT_TOKENS_METRIC_KEY) == 1
            if enabled:
                data = _get_llmobs_data_metastruct(span)
                assert data["meta"]["output"]["messages"] == [{"role": "assistant", "content": "Hello"}]
                assert data["metrics"] == {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    finally:
        if is_async:
            await client.close()
        else:
            client.close()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("operation", ["create", "stream"])
async def test_early_close(anthropic, lifecycle, tracer, is_async, operation):
    client = _client(anthropic, is_async=is_async)
    try:
        with tracer.trace("parent") as parent:
            stream = (
                client.messages.stream(**CREATE)
                if operation == "stream"
                else client.messages.create(**CREATE, stream=True)
            )
            if is_async and operation == "create":
                stream = await stream
            if is_async:
                async with stream as entered:
                    for _ in range(3):
                        await entered.__anext__()
            else:
                with stream as entered:
                    for _ in range(3):
                        next(entered)
            span = _assert_finished(lifecycle, tracer, parent)
            assert _get_llmobs_data_metastruct(span)["meta"]["output"]["messages"] == [
                {"role": "assistant", "content": "Hello"}
            ]
    finally:
        if is_async:
            await client.close()
        else:
            client.close()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("error_type", [SystemExit, KeyboardInterrupt, GeneratorExit])
async def test_context_body_control_flow_error(anthropic, lifecycle, tracer, is_async, error_type):
    # Control-flow exceptions (e.g. GeneratorExit when a consumer stops early) end the stream
    # but are not stream errors, so the span finishes without error.
    error = error_type("caller interrupted")
    client = _client(anthropic, is_async=is_async)
    try:
        with tracer.trace("parent") as parent:
            stream = client.messages.create(**CREATE, stream=True)
            if is_async:
                stream = await stream
            with pytest.raises(error_type) as raised:
                if is_async:
                    async with stream:
                        raise error
                else:
                    with stream:
                        raise error
            assert raised.value is error
            _assert_finished(lifecycle, tracer, parent)
    finally:
        if is_async:
            await client.close()
        else:
            client.close()


@pytest.mark.subprocess(parametrize={"_DD_GLOBAL_TRACER_INIT": ["true", "false"]})
def test_manual_patch_and_exception_listener_restoration():
    import asyncio
    import warnings

    import anthropic

    import ddtrace
    from ddtrace._trace._registration import MANUAL_SUBSCRIBER_BUNDLES
    from ddtrace._trace._registration import register_subscribers
    from ddtrace.contrib.internal.anthropic.patch import patch
    from ddtrace.internal import core
    from ddtrace.trace import tracer
    from tests.contrib.anthropic.test_anthropic_stream_hook import MODEL
    from tests.contrib.anthropic.test_anthropic_stream_hook import _client
    from tests.contrib.anthropic.test_anthropic_stream_hook import _messages
    from tests.utils import scoped_tracer

    # Newer SDKs warn on deprecated models; the subprocess marker fails on any stderr output.
    warnings.filterwarnings("ignore", message="The model .* is deprecated", category=DeprecationWarning)

    ddtrace.tracer = tracer
    patch()
    core.reset_listeners("context.exception")
    assert not core.has_listeners("context.exception")
    register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)
    register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)
    assert core.has_listeners("context.exception")
    with scoped_tracer() as tracer:
        with _client(anthropic) as client:
            stream = client.messages.create(model=MODEL, max_tokens=8, messages=_messages(), stream=True)
            iterator = iter(stream)
            next(iterator)
            error = ValueError("stream failed")
            try:
                iterator.throw(error)
            except ValueError as raised:
                assert raised is error
            else:
                raise AssertionError("stream error was swallowed")

        async def cancelled():
            async with _client(anthropic, is_async=True) as client:
                stream = await client.messages.create(model=MODEL, max_tokens=8, messages=_messages(), stream=True)
                iterator = stream.__aiter__()
                await iterator.__anext__()
                try:
                    await iterator.athrow(asyncio.CancelledError("stream cancelled"))
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("stream cancellation was swallowed")

        asyncio.run(cancelled())
        spans = tracer._span_aggregator.writer.pop()
        assert len(spans) == 2
        assert all(span.finished and span.error == 1 for span in spans)
        assert {span.get_tag("error.type") for span in spans} == {
            "builtins.ValueError",
            "asyncio.exceptions.CancelledError",
        }
        assert tracer.current_span() is None


class TestStreamErrorSnapshots:
    @pytest.fixture
    def use_dummy_writer(self):
        return False

    @pytest.mark.parametrize("enabled", [False, True])
    def test_partial_stream_error_snapshot(self, anthropic, anthropic_llmobs, tracer, snapshot_context, enabled):
        if not enabled:
            LLMObs.disable()
        mode = "enabled" if enabled else "disabled"
        token = f"tests.contrib.anthropic.test_anthropic_lifecycle.partial_stream_error_{mode}"
        with snapshot_context(
            token=token, ignores=["meta.error.stack", "meta.llmobs_trace_id", "meta.llmobs_parent_id", "meta_struct"]
        ):
            with tracer.trace("parent"), _client(anthropic) as client:
                stream = client.messages.create(**CREATE, stream=True)
                iterator = iter(stream)
                for chunk in iterator:
                    if chunk.type == "message_delta":
                        break
                with pytest.raises(ValueError, match="stream interrupted"):
                    iterator.throw(ValueError("stream interrupted"))
