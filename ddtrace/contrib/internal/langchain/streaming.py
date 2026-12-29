from collections.abc import Callable
import inspect
import sys
from typing import Any
from typing import Optional

from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib.internal.langchain.constants import STREAM_PULL_AFTER_EVENT
from ddtrace.contrib.internal.langchain.constants import STREAM_PULL_BEFORE_EVENT
from ddtrace.contrib.internal.langchain.request import send_request
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.streaming import AsyncStreamHandler
from ddtrace.internal.utils.streaming import StreamHandler
from ddtrace.internal.utils.streaming import make_traced_stream
from ddtrace.trace import Span
from ddtrace.trace import tracer


log = get_logger(__name__)


class BaseLangchainStreamHandler:
    def _process_chunk(self, chunk):
        self.chunks.append(chunk)
        chunk_callback = self.options.get("chunk_callback", None)
        if chunk_callback:
            chunk_callback(chunk)

    def _event_state(self):
        # Per-stream state a listener keeps between .stream.started and .stream.finally; the two can run in
        # different asyncio tasks, so it travels with the stream rather than with the current context.
        state = getattr(self, "_stream_event_state", None)
        if state is None:
            state = self._stream_event_state = {}
        return state

    def start_stream(self):
        # dispatched lazily from ``TracedStream.__iter__`` /
        # ``TracedAsyncStream.__aiter__`` (via ``BaseStreamHandler.start_stream``),
        # so it only runs when the caller actually starts iterating. Claiming
        # the AI Guard context here, instead of in the .before
        # listener, means a stream that is created but never consumed cannot
        # leak a claim into the next call in the same task. Paired with
        # the ``.stream.finally`` event below.
        self._stream_started = True
        started_event = self.options.get("aiguard_started_event")
        if started_event:
            core.dispatch(started_event, (self._event_state(),))

    def finalize_stream(self, exception=None):
        """Set the joined response on the event, then dispatch the deferred ended event.

        The tracing subscriber sets the LLMObs tags (via the SPAN_FINISHING subscribers) and
        finishes the span.
        """
        ctx = self.options["ctx"]
        on_stream_finished = self.options.get("on_stream_finished", None)
        if on_stream_finished:
            try:
                ctx.event.response = on_stream_finished(self.chunks)
            except Exception:
                log.warning("Error processing streamed LangChain response.", exc_info=True)
        # Dispatch the AI Guard finally event before finishing the span so
        # the active-context counter set by start_stream is released on every
        # exit path: success, exception, early break, aclose, or
        # context-manager exit. close_stream calls finalize_stream at most
        # once from TracedStream iteration cleanup, context-manager exit, and
        # GC. Only pair finally with a start that actually ran: otherwise a
        # never-iterated stream would decrement an enclosing AI Guard context.
        # Use core.dispatch (non-raising) because cleanup must not throw.
        finally_event = self.options.get("aiguard_finally_event")
        if finally_event and getattr(self, "_stream_started", False):
            core.dispatch(finally_event, (self._event_state(),))
        if exception:
            ctx.dispatch_ended_event(type(exception), exception, exception.__traceback__)
        else:
            ctx.dispatch_ended_event()


class LangchainStreamHandler(BaseLangchainStreamHandler, StreamHandler):
    def wrap_iterator(self, iterator):
        if self.primary_span is None:
            return iterator
        return _pull_with_span_active(iterator, self.primary_span)

    def process_chunk(self, chunk, iterator=None):
        self._process_chunk(chunk)


class LangchainAsyncStreamHandler(BaseLangchainStreamHandler, AsyncStreamHandler):
    def wrap_iterator(self, iterator):
        if self.primary_span is None:
            return iterator
        return _pull_async_with_span_active(iterator, self.primary_span)

    async def process_chunk(self, chunk, iterator=None):
        self._process_chunk(chunk)


def shared_stream(
    event: LlmRequestEvent,
    func: Callable[..., Any],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    interface_type: str,
    on_stream_finished: Callable[[list[Any]], Any],
    aiguard_before_event: Optional[str] = None,
    aiguard_started_event: Optional[str] = None,
    aiguard_finally_event: Optional[str] = None,
    send_operation: Optional[str] = None,
) -> Any:
    # dispatch_end_event=False defers the ended event until the stream handler calls
    # ctx.dispatch_ended_event() in finalize_stream(). Errors before the wrapped stream is returned
    # must dispatch it manually so the span finishes with the error info.
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        try:
            # dispatch AI Guard hook after span is created so blocked requests still emit LLMObs span
            if aiguard_before_event:
                core.dispatch(aiguard_before_event, (instance, args, kwargs), allow_raise=True)
            if send_operation is None:
                resp = func(*args, **kwargs)
            else:
                # astream builds its async generator without awaiting, so it is sent like a sync stream
                is_async = inspect.isasyncgenfunction(func)
                resp = send_request(ctx, func, instance, send_operation, args, kwargs, is_async=is_async, stream=True)
            chunk_callback = _get_chunk_callback(interface_type, args, kwargs)
            handler_kwargs = dict(
                ctx=ctx,
                on_stream_finished=on_stream_finished,
                chunk_callback=chunk_callback,
                aiguard_started_event=aiguard_started_event,
                aiguard_finally_event=aiguard_finally_event,
            )
            handler_cls = LangchainAsyncStreamHandler if inspect.isasyncgen(resp) else LangchainStreamHandler
            return make_traced_stream(resp, handler_cls(None, span_from_context(ctx), args, kwargs, **handler_kwargs))
        except BaseException:
            # BaseException covers ``DDBlockException`` (parent of ``AIGuardAbortError``),
            # so an AI Guard abort still finishes the LLM span with the error, keeping
            # the link between the AI Guard span (block decision) and the LLM span.
            # No counter cleanup is needed here: ``.stream.started`` is dispatched
            # lazily by ``start_stream`` on iteration entry, which never runs when
            # ``func(...)`` raises before we return a stream wrapper.
            ctx.dispatch_ended_event(*sys.exc_info())
            raise


def _activate_stream_span(span: Span) -> dict[str, Any]:
    # Exiting context_with_event above does not deactivate the span, but anything that becomes active
    # between pulls (another stream created before this one is consumed, or a nested stream left open by
    # a previous pull) would otherwise parent the spans created while pulling the next chunk.
    state: dict[str, Any] = {"apm": tracer.context_provider.active()}
    tracer.context_provider.activate(span)
    # Chunks can be token-level, so skip the dispatch entirely in APM-only setups.
    if core.has_listeners(STREAM_PULL_BEFORE_EVENT):
        core.dispatch(STREAM_PULL_BEFORE_EVENT, (span, state))
    return state


def _restore_caller_context(span: Span, state: dict[str, Any]) -> None:
    # The consumer's code between chunks must keep its own active context, not the stream's.
    tracer.context_provider.activate(state["apm"])
    if core.has_listeners(STREAM_PULL_AFTER_EVENT):
        core.dispatch(STREAM_PULL_AFTER_EVENT, (span, state))


def _pull_with_span_active(stream: Any, span: Span) -> Any:
    iterator = iter(stream)
    try:
        while True:
            state = _activate_stream_span(span)
            try:
                chunk = next(iterator)
            except StopIteration:
                return
            finally:
                _restore_caller_context(span, state)
            yield chunk
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()


async def _pull_async_with_span_active(stream: Any, span: Span) -> Any:
    iterator = stream.__aiter__()
    try:
        while True:
            state = _activate_stream_span(span)
            try:
                chunk = await iterator.__anext__()
            except StopAsyncIteration:
                return
            finally:
                _restore_caller_context(span, state)
            yield chunk
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            await aclose()


def _get_chunk_callback(interface_type, args, kwargs):
    results = core.dispatch_with_results(  # ast-grep-ignore: core-dispatch-with-results
        "langchain.stream.chunk.callback", (interface_type, args, kwargs)
    )
    callbacks = []
    for result in results.values():
        if result and result.value:
            callbacks.append(result.value)
    return _build_chunk_callback(callbacks)


def _build_chunk_callback(callbacks):
    if not callbacks:
        return _no_op_callback

    def _chunk_callback(chunk):
        for callback in callbacks:
            callback(chunk)
        return chunk

    return _chunk_callback


def _no_op_callback(chunk):
    pass
