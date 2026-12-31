"""Lock the ``start_stream`` lifecycle hook contract on ``BaseStreamHandler``
and ``TracedStream`` / ``TracedAsyncStream``. The hook is consumed by every
LLM contrib, so a regression here surfaces as silent breakage downstream.
"""

import asyncio
import gc
import sys
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from ddtrace.contrib.internal.stream_handler import AsyncStreamHandler
from ddtrace.contrib.internal.stream_handler import BaseStreamHandler
from ddtrace.contrib.internal.stream_handler import StreamHandler
from ddtrace.contrib.internal.stream_handler import make_traced_stream
from ddtrace.internal._exceptions import DDBlockException
from ddtrace.internal.utils import streaming


class _RecordingMixin:
    """Shared lifecycle-call counters for the test handlers."""

    def __init__(self):
        self.options = {}
        self.start_stream_calls = 0
        self.finalize_stream_calls = 0
        self.finalize_exceptions = []
        self.handle_exception_calls = []

    def start_stream(self):
        self.start_stream_calls += 1

    def handle_exception(self, exception):
        self.handle_exception_calls.append(exception)

    def finalize_stream(self, exception=None):
        self.finalize_stream_calls += 1
        self.finalize_exceptions.append(exception)


class _SyncRecordingHandler(_RecordingMixin, StreamHandler):
    def process_chunk(self, chunk, iterator=None):
        pass


class _AsyncRecordingHandler(_RecordingMixin, AsyncStreamHandler):
    async def process_chunk(self, chunk, iterator=None):
        pass


def _sync_chunks(n):
    for i in range(n):
        yield i


async def _async_chunks(n):
    for i in range(n):
        yield i


def test_base_handler_start_stream_default_is_noop():
    """``BaseStreamHandler.start_stream`` default implementation must be a
    side-effect-free no-op so contribs that do not override it are unaffected
    by the hook addition.
    """

    class _MinimalHandler(BaseStreamHandler):
        def __init__(self):
            self.options = {}

        def finalize_stream(self, exception=None):
            pass

    handler = _MinimalHandler()
    handler.start_stream()
    handler.start_stream()
    assert handler.options == {}


def test_traced_stream_does_not_fire_start_stream_on_construction():
    """Constructing the wrapper must NOT trigger ``start_stream`` — the hook
    only runs when the caller actually starts iterating. This is the codex
    P2 contract: unconsumed wrappers must not leak any setup the hook
    performs (e.g. AI Guard depth counter).
    """
    handler = _SyncRecordingHandler()
    make_traced_stream(_sync_chunks(3), handler)
    assert handler.start_stream_calls == 0


def test_traced_async_stream_does_not_fire_start_stream_on_construction():
    """Async variant of the lazy-construction contract."""
    handler = _AsyncRecordingHandler()
    make_traced_stream(_async_chunks(3), handler)
    assert handler.start_stream_calls == 0


def test_traced_stream_fires_start_stream_once_on_for_loop():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(3), handler)
    chunks = list(traced)
    assert chunks == [0, 1, 2]
    assert handler.start_stream_calls == 1
    assert handler.finalize_stream_calls == 1


def test_traced_stream_fires_start_stream_once_on_next_calls():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(3), handler)
    assert next(traced) == 0
    assert next(traced) == 1
    assert handler.start_stream_calls == 1


def test_traced_stream_fires_start_stream_once_when_mixing_next_then_for():
    """Idempotency contract: even if a caller pulls one chunk via ``next()``
    and then iterates with ``for``, ``start_stream`` runs exactly once.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(3), handler)
    assert next(traced) == 0
    remaining = list(traced)
    assert remaining == [1, 2]
    assert handler.start_stream_calls == 1


@pytest.mark.asyncio
async def test_traced_async_stream_fires_start_stream_once_on_async_for_loop():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks(3), handler)
    chunks = [chunk async for chunk in traced]
    assert chunks == [0, 1, 2]
    assert handler.start_stream_calls == 1
    assert handler.finalize_stream_calls == 1


@pytest.mark.asyncio
async def test_traced_async_stream_fires_start_stream_once_on_anext_calls():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks(3), handler)
    assert await traced.__anext__() == 0
    assert await traced.__anext__() == 1
    assert handler.start_stream_calls == 1


def test_traced_stream_start_stream_fires_before_first_chunk():
    """The hook must run before any chunk-processing observable side effect,
    so the downstream contrib (e.g. langchain ``BaseLangchainStreamHandler``)
    can set up state that the underlying SDK call depends on.
    """

    class _OrderRecordingHandler(_SyncRecordingHandler):
        def __init__(self):
            super().__init__()
            self.events = []

        def start_stream(self):
            self.events.append("start")
            super().start_stream()

        def process_chunk(self, chunk, iterator=None):
            self.events.append(("chunk", chunk))

    handler = _OrderRecordingHandler()
    traced = make_traced_stream(_sync_chunks(2), handler)
    list(traced)
    assert handler.events == ["start", ("chunk", 0), ("chunk", 1)]


class _CtxStream:
    """Iterator that also supports the context-manager protocol."""

    def __init__(self, n):
        self._it = iter(range(n))

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._it)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _AsyncCtxStream:
    """Async iterator that also supports the async context-manager protocol."""

    def __init__(self, n):
        self._it = iter(range(n))

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _StreamManager:
    """Context manager whose __enter__ returns a distinct stream object."""

    def __init__(self, n):
        self._n = n
        self.exits = 0

    def __enter__(self):
        return _CtxStream(self._n)

    def __exit__(self, *exc):
        self.exits += 1
        return False


class _AsyncStreamManager:
    """Async context manager whose __aenter__ returns a distinct stream object."""

    def __init__(self, n):
        self._n = n
        self.exits = 0

    async def __aenter__(self):
        return _AsyncCtxStream(self._n)

    async def __aexit__(self, *exc):
        self.exits += 1
        return False


class _ExitRaises(_CtxStream):
    def __exit__(self, *exc):
        raise RuntimeError("close failed")


class _AsyncExitRaises(_AsyncCtxStream):
    async def __aexit__(self, *exc):
        raise RuntimeError("close failed")


class _AsyncExitCancelled(_AsyncCtxStream):
    async def __aexit__(self, *exc):
        raise asyncio.CancelledError()


def test_traced_stream_finalizes_on_context_manager_exit_when_not_exhausted():
    """A caller that opens the stream with `with` and only pulls some chunks
    must still finalize. Otherwise the OpenAI/Anthropic span stays open and
    later requests on the same worker nest under it.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(5), handler)
    with traced as stream:
        assert next(stream) == 0
        assert next(stream) == 1
    assert handler.start_stream_calls == 1
    assert handler.finalize_stream_calls == 1


def test_traced_stream_finalizes_once_when_exhausted_inside_context_manager():
    """`with stream: for chunk in stream` hits both __iter__ and __exit__.
    finalize_stream must run exactly once.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(3), handler)
    with traced as stream:
        assert list(stream) == [0, 1, 2]
    assert handler.finalize_stream_calls == 1


def test_traced_stream_finalizes_on_context_manager_exit_without_iteration():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(3), handler)
    with traced:
        pass
    assert handler.start_stream_calls == 0
    assert handler.finalize_stream_calls == 1


def test_traced_stream_finalizes_when_dropped_after_partial_next():
    """A caller that pulls chunks with next() and then drops the stream never
    hits StopIteration, so finalize must run from GC. Otherwise the LLM span
    stays open and later requests on the same worker nest under it.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(5), handler)
    assert next(traced) == 0
    assert next(traced) == 1
    assert handler.finalize_stream_calls == 0
    del traced
    gc.collect()
    assert handler.finalize_stream_calls == 1


def test_traced_stream_gc_does_not_double_finalize_after_exhaust():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(3), handler)
    assert list(traced) == [0, 1, 2]
    assert handler.finalize_stream_calls == 1
    del traced
    gc.collect()
    assert handler.finalize_stream_calls == 1


@pytest.mark.asyncio
async def test_traced_async_stream_finalizes_on_context_manager_exit_when_not_exhausted():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncCtxStream(5), handler)
    async with traced as stream:
        assert await stream.__anext__() == 0
        assert await stream.__anext__() == 1
    assert handler.start_stream_calls == 1
    assert handler.finalize_stream_calls == 1


@pytest.mark.asyncio
async def test_traced_async_stream_finalizes_once_when_exhausted_inside_context_manager():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncCtxStream(3), handler)
    async with traced as stream:
        chunks = [chunk async for chunk in stream]
    assert chunks == [0, 1, 2]
    assert handler.finalize_stream_calls == 1


def test_traced_stream_records_exception_from_context_manager_body():
    """A raise inside `with stream:` after a partial consume must mark the span
    as an error. Iteration never saw the exception, so __exit__ has to.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(5), handler)
    with pytest.raises(ValueError, match="boom"):
        with traced as stream:
            assert next(stream) == 0
            raise ValueError("boom")
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], ValueError)
    assert isinstance(handler.finalize_exceptions[0], ValueError)


def test_traced_stream_does_not_attribute_exception_after_stream_completes():
    """Once the iterator is exhausted the LLM span is done. An error in later
    caller code must not be recorded as a stream failure.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(3), handler)
    with pytest.raises(ValueError, match="after"):
        with traced as stream:
            assert list(stream) == [0, 1, 2]
            raise ValueError("after")
    assert handler.finalize_stream_calls == 1
    assert handler.handle_exception_calls == []
    assert handler.finalize_exceptions == [None]


@pytest.mark.asyncio
async def test_traced_async_stream_records_exception_from_context_manager_body():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncCtxStream(5), handler)
    with pytest.raises(ValueError, match="boom"):
        async with traced as stream:
            assert await stream.__anext__() == 0
            raise ValueError("boom")
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], ValueError)


@pytest.mark.asyncio
async def test_traced_async_stream_finalizes_when_dropped_after_partial_anext():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks(5), handler)
    assert await traced.__anext__() == 0
    assert handler.finalize_stream_calls == 0
    del traced
    gc.collect()
    assert handler.finalize_stream_calls == 1


def test_traced_stream_manager_without_as_does_not_finalize_on_enter():
    """`with traced:` keeps the parent, not the child wrapper returned by a
    stream manager. Hold that child or __del__ finalizes before the body.
    """
    handler = _SyncRecordingHandler()
    manager = _StreamManager(3)
    traced = make_traced_stream(manager, handler)
    with traced:
        gc.collect()
        assert handler.finalize_stream_calls == 0
    assert handler.finalize_stream_calls == 1
    assert manager.exits == 1


def test_traced_stream_manager_as_target_still_iterates():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_StreamManager(3), handler)
    with traced as stream:
        assert list(stream) == [0, 1, 2]
    assert handler.finalize_stream_calls == 1


def test_traced_stream_records_exception_from_wrapped_exit():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_ExitRaises(3), handler)
    with pytest.raises(RuntimeError, match="close failed"):
        with traced as stream:
            assert next(stream) == 0
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], RuntimeError)
    assert isinstance(handler.finalize_exceptions[0], RuntimeError)


def test_traced_stream_records_block_exception_from_context_manager_body():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(5), handler)
    with pytest.raises(DDBlockException):
        with traced:
            raise DDBlockException()
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], DDBlockException)
    assert isinstance(handler.finalize_exceptions[0], DDBlockException)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="asyncio.TaskGroup requires Python 3.11+")
@pytest.mark.asyncio
async def test_traced_async_stream_records_block_exception_group_from_task_group():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncCtxStream(5), handler)

    async def _abort():
        raise DDBlockException()

    with pytest.raises(BaseExceptionGroup) as raised:  # noqa: F821
        async with traced:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(_abort())
    assert not isinstance(raised.value, Exception)
    assert handler.finalize_stream_calls == 1
    assert handler.handle_exception_calls == [raised.value]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="BaseExceptionGroup requires Python 3.11+")
def test_traced_stream_finalizes_on_deeply_nested_exception_group():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(5), handler)
    group = BaseExceptionGroup("abort", [DDBlockException()])  # noqa: F821
    for _ in range(sys.getrecursionlimit() + 100):
        group = BaseExceptionGroup("nested", [group])  # noqa: F821
    with pytest.raises(BaseExceptionGroup):  # noqa: F821
        with traced:
            raise group
    assert handler.finalize_stream_calls == 1
    assert handler.handle_exception_calls == [group]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="BaseExceptionGroup requires Python 3.11+")
def test_traced_stream_ignores_control_flow_only_exception_group():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_CtxStream(5), handler)
    with pytest.raises(BaseExceptionGroup):  # noqa: F821
        with traced:
            raise BaseExceptionGroup("stop", [KeyboardInterrupt()])  # noqa: F821
    assert handler.finalize_stream_calls == 1
    assert handler.handle_exception_calls == []


def test_traced_stream_records_block_exception_during_iteration():
    handler = _SyncRecordingHandler()

    def _boom():
        yield 0
        raise DDBlockException()

    traced = make_traced_stream(_boom(), handler)
    with pytest.raises(DDBlockException):
        list(traced)
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], DDBlockException)


def test_traced_stream_prefers_body_error_over_wrapped_exit_error():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_ExitRaises(5), handler)
    db_err = RuntimeError("db")
    with pytest.raises(RuntimeError, match="close failed") as exc_info:
        with traced as stream:
            assert next(stream) == 0
            raise ValueError("boom") from db_err
    assert isinstance(exc_info.value.__context__, ValueError)
    assert exc_info.value.__context__.__cause__ is db_err
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], ValueError)
    assert isinstance(handler.finalize_exceptions[0], ValueError)


@pytest.mark.asyncio
async def test_traced_async_stream_manager_without_as_does_not_finalize_on_enter():
    handler = _AsyncRecordingHandler()
    manager = _AsyncStreamManager(3)
    traced = make_traced_stream(manager, handler)
    async with traced:
        gc.collect()
        assert handler.finalize_stream_calls == 0
    assert handler.finalize_stream_calls == 1
    assert manager.exits == 1


@pytest.mark.asyncio
async def test_traced_async_stream_records_exception_from_wrapped_exit():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncExitRaises(3), handler)
    with pytest.raises(RuntimeError, match="close failed"):
        async with traced as stream:
            assert await stream.__anext__() == 0
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], RuntimeError)


@pytest.mark.asyncio
async def test_traced_async_stream_prefers_body_error_over_wrapped_exit_error():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncExitRaises(5), handler)
    db_err = RuntimeError("db")
    with pytest.raises(RuntimeError, match="close failed") as exc_info:
        async with traced as stream:
            assert await stream.__anext__() == 0
            raise ValueError("boom") from db_err
    assert isinstance(exc_info.value.__context__, ValueError)
    assert exc_info.value.__context__.__cause__ is db_err
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], ValueError)


@pytest.mark.asyncio
async def test_traced_async_stream_finalizes_when_wrapped_aexit_cancelled():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_AsyncExitCancelled(3), handler)
    with pytest.raises(asyncio.CancelledError):
        async with traced as stream:
            assert await stream.__anext__() == 0
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)
    assert isinstance(handler.finalize_exceptions[0], asyncio.CancelledError)


def test_traced_stream_finalizes_when_on_stream_created_raises():
    handler = _SyncRecordingHandler()

    def boom(_stream):
        raise RuntimeError("callback failed")

    traced = make_traced_stream(_StreamManager(3), handler, on_stream_created=boom)
    with pytest.raises(RuntimeError, match="callback failed"):
        with traced:
            pass
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.finalize_exceptions[0], RuntimeError)
    assert traced._self_entered_stream is None


@pytest.mark.asyncio
async def test_traced_async_stream_finalizes_when_on_stream_created_raises():
    handler = _AsyncRecordingHandler()

    def boom(_stream):
        raise RuntimeError("callback failed")

    traced = make_traced_stream(_AsyncStreamManager(3), handler, on_stream_created=boom)
    with pytest.raises(RuntimeError, match="callback failed"):
        async with traced:
            pass
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.finalize_exceptions[0], RuntimeError)
    assert traced._self_entered_stream is None


def test_langchain_finalize_skips_aiguard_finally_when_stream_never_started():
    from ddtrace.contrib.internal.langchain.streaming import LangchainStreamHandler

    ctx = Mock()
    handler = LangchainStreamHandler(
        None, Mock(), (), {}, ctx=ctx, aiguard_finally_event="langchain.llm.stream.finally"
    )
    with patch("ddtrace.contrib.internal.langchain.streaming.core.dispatch") as dispatch:
        handler.finalize_stream()
    dispatch.assert_not_called()
    ctx.dispatch_ended_event.assert_called_once_with()

    started = LangchainStreamHandler(
        None, Mock(), (), {}, ctx=Mock(), aiguard_finally_event="langchain.llm.stream.finally"
    )
    started._stream_started = True
    with patch("ddtrace.contrib.internal.langchain.streaming.core.dispatch") as dispatch:
        started.finalize_stream()
    dispatch.assert_called_once_with("langchain.llm.stream.finally", ({},))


def _sync_chunks_then_cancel(n):
    for i in range(n):
        yield i
    raise asyncio.CancelledError()


async def _async_chunks_then_cancel(n):
    for i in range(n):
        yield i
    raise asyncio.CancelledError()


def test_traced_stream_records_cancellation_on_iteration():
    """``asyncio.CancelledError`` derives from ``BaseException``, so it needs
    explicit handling to be recorded as a stream failure rather than a clean end.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks_then_cancel(3), handler)
    with pytest.raises(asyncio.CancelledError):
        list(traced)
    assert handler.finalize_stream_calls == 1
    assert len(handler.handle_exception_calls) == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)
    assert isinstance(handler.finalize_exceptions[0], asyncio.CancelledError)


def test_traced_stream_records_cancellation_thrown_into_iterator():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(5), handler)
    stream = traced.__iter__()
    assert next(stream) == 0
    with pytest.raises(asyncio.CancelledError):
        stream.throw(asyncio.CancelledError())
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)


def test_traced_stream_records_cancellation_on_next():
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks_then_cancel(2), handler)
    assert traced.__next__() == 0
    assert traced.__next__() == 1
    with pytest.raises(asyncio.CancelledError):
        traced.__next__()
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)


@pytest.mark.asyncio
async def test_traced_async_stream_records_cancellation_on_iteration():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks_then_cancel(3), handler)
    with pytest.raises(asyncio.CancelledError):
        async for _ in traced:
            pass
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)
    assert isinstance(handler.finalize_exceptions[0], asyncio.CancelledError)


@pytest.mark.asyncio
async def test_traced_async_stream_records_cancellation_thrown_into_iterator():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks(5), handler)
    stream = traced.__aiter__()
    assert await stream.__anext__() == 0
    with pytest.raises(asyncio.CancelledError):
        await stream.athrow(asyncio.CancelledError())
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)


@pytest.mark.asyncio
async def test_traced_async_stream_records_cancellation_on_anext():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks_then_cancel(2), handler)
    assert await traced.__anext__() == 0
    assert await traced.__anext__() == 1
    with pytest.raises(asyncio.CancelledError):
        await traced.__anext__()
    assert handler.finalize_stream_calls == 1
    assert isinstance(handler.handle_exception_calls[0], asyncio.CancelledError)


def test_traced_stream_early_break_is_not_an_error():
    """``GeneratorExit`` is raised on an ordinary early exit from the consumer's
    loop and must never be attributed to the span as a failure.
    """
    handler = _SyncRecordingHandler()
    traced = make_traced_stream(_sync_chunks(5), handler)
    for chunk in traced:
        if chunk == 1:
            break
    gc.collect()
    assert handler.finalize_stream_calls == 1
    assert handler.handle_exception_calls == []
    assert handler.finalize_exceptions == [None]


@pytest.mark.asyncio
async def test_traced_async_stream_early_break_is_not_an_error():
    handler = _AsyncRecordingHandler()
    traced = make_traced_stream(_async_chunks(5), handler)
    stream = traced.__aiter__()
    async for chunk in stream:
        if chunk == 1:
            break
    await stream.aclose()
    assert handler.finalize_stream_calls == 1
    assert handler.handle_exception_calls == []
    assert handler.finalize_exceptions == [None]


class _SyncPullCountingHandler(_SyncRecordingHandler):
    """Counts pulls through ``wrap_iterator`` so tests can see it is the iteration source."""

    def __init__(self):
        super().__init__()
        self.pulls = 0

    def wrap_iterator(self, iterator):
        def _counting():
            for chunk in iterator:
                self.pulls += 1
                yield chunk

        return _counting()


class _AsyncPullCountingHandler(_AsyncRecordingHandler):
    def __init__(self):
        super().__init__()
        self.pulls = 0

    def wrap_iterator(self, iterator):
        async def _counting():
            async for chunk in iterator:
                self.pulls += 1
                yield chunk

        return _counting()


def test_base_handler_wrap_iterator_default_returns_iterator_unchanged():
    handler = _SyncRecordingHandler()
    chunks = _sync_chunks(1)
    assert handler.wrap_iterator(chunks) is chunks


@pytest.mark.parametrize("consume", ["for", "next"])
def test_traced_stream_pulls_through_wrap_iterator_and_keeps_context_manager(consume):
    """``wrap_iterator`` replaces the iteration source only, so a stream that is also a
    context manager can still be entered through the traced proxy.
    """
    handler = _SyncPullCountingHandler()
    traced = make_traced_stream(_CtxStream(3), handler)
    with traced as stream:
        chunks = list(stream) if consume == "for" else [next(stream) for _ in range(3)]
    assert chunks == [0, 1, 2]
    assert handler.pulls == 3
    assert handler.finalize_stream_calls == 1


def test_traced_stream_manager_pulls_through_wrap_iterator():
    handler = _SyncPullCountingHandler()
    with make_traced_stream(_StreamManager(3), handler) as stream:
        assert list(stream) == [0, 1, 2]
    assert handler.pulls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("consume", ["for", "next"])
async def test_traced_async_stream_pulls_through_wrap_iterator_and_keeps_context_manager(consume):
    handler = _AsyncPullCountingHandler()
    traced = make_traced_stream(_AsyncCtxStream(3), handler)
    async with traced as stream:
        if consume == "for":
            chunks = [chunk async for chunk in stream]
        else:
            chunks = [await stream.__anext__() for _ in range(3)]
    assert chunks == [0, 1, 2]
    assert handler.pulls == 3
    assert handler.finalize_stream_calls == 1


@pytest.mark.asyncio
async def test_traced_async_stream_manager_pulls_through_wrap_iterator():
    handler = _AsyncPullCountingHandler()
    async with make_traced_stream(_AsyncStreamManager(3), handler) as stream:
        assert [chunk async for chunk in stream] == [0, 1, 2]
    assert handler.pulls == 3


@pytest.mark.subprocess()
def test_streaming_does_not_import_asyncio():
    import sys

    import wrapt  # noqa: F401

    # wrapt 2.2+ imports asyncio itself. Drop it so that only our own import is checked.
    for name in [m for m in sys.modules if m.partition(".")[0] == "asyncio"]:
        del sys.modules[name]

    from ddtrace.internal.utils import streaming

    assert not streaming._is_recorded_stream_error(None)
    assert "asyncio" not in sys.modules

    assert streaming._is_recorded_stream_error(ValueError())
    assert streaming._is_recorded_stream_error(sys.modules["asyncio"].CancelledError())


@pytest.mark.subprocess(out="finalized\n", err="")
def test_stream_left_open_at_interpreter_exit():
    import sys

    from ddtrace.internal.utils.streaming import StreamHandler
    from ddtrace.internal.utils.streaming import make_traced_stream

    class Handler(StreamHandler):
        def process_chunk(self, chunk, iterator=None):
            pass

        def finalize_stream(self, exception=None):
            print("finalized", flush=True)

    # wrapt 2.2+ imports asyncio itself. Drop it so that closing the stream has to import it.
    for name in [m for m in sys.modules if m.partition(".")[0] == "asyncio"]:
        del sys.modules[name]

    chunks = iter(make_traced_stream(iter(range(3)), Handler(None, None, (), {})))
    next(chunks)


@pytest.mark.parametrize("import_error", [ImportError, RecursionError])
def test_failed_asyncio_import_does_not_replace_the_stream_error(import_error):
    """The import fails at interpreter exit and close to the recursion limit."""
    real_import = __import__

    def fail_asyncio_import(name, *args, **kwargs):
        if name == "asyncio":
            raise import_error()
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fail_asyncio_import):
        assert streaming._is_recorded_stream_error(ValueError())
        assert not streaming._is_recorded_stream_error(GeneratorExit())
