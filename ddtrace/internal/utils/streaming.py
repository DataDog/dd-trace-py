"""
This file contains shared utilities for tracing streams. Integrations should implement a
StreamHandler and / or AsyncStreamHandler subclass to be passed into the make_traced_stream
factory function along with the stream to wrap.
"""

from abc import ABC
from abc import abstractmethod
import builtins
import sys
from typing import Optional
from typing import Union

import wrapt

from ddtrace.internal._exceptions import DDBlockException
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


# Record these on the LLM span. CancelledError and DDBlockException
# (AI Guard abort) are BaseException, so an Exception-only check misses them.
# Do not use BaseException here: KeyboardInterrupt/SystemExit/GeneratorExit
# should not be tagged as stream errors.
def _recorded_stream_errors() -> tuple[type[BaseException], ...]:
    # Importing asyncio slows down startup, so only do it once there is an error to check.
    try:
        from asyncio import CancelledError
    except (ImportError, RecursionError):
        # Do not replace the exception being handled. Importing fails when an open stream is closed
        # at interpreter exit, and when the exception was raised close to the recursion limit.
        return (Exception, DDBlockException)

    return (Exception, CancelledError, DDBlockException)


# Python 3.11+. asyncio.TaskGroup wraps BaseException members such as
# DDBlockException in a BaseExceptionGroup, which is not an Exception.
_BaseExceptionGroup = getattr(builtins, "BaseExceptionGroup", None)


def _is_recorded_stream_error(exception: Optional[BaseException]) -> bool:
    if exception is None:
        return False
    recorded_errors = _recorded_stream_errors()
    if isinstance(exception, recorded_errors):
        return True
    # A group is a stream error if any member is; a group of only control-flow
    # exceptions (GeneratorExit, KeyboardInterrupt, SystemExit) is not. Walk the
    # tree iteratively: subgroup() recurses and can raise RecursionError on deeply
    # nested groups, which would skip close_stream and leave the span open.
    if _BaseExceptionGroup is not None and isinstance(exception, _BaseExceptionGroup):
        pending = list(exception.exceptions)
        while pending:
            member = pending.pop()
            if isinstance(member, recorded_errors):
                return True
            if isinstance(member, _BaseExceptionGroup):
                pending.extend(member.exceptions)
    return False


def _safe_close_from_context_exit(handler, exception, message):
    try:
        handler._close_from_context_exit(exception)
    except Exception:
        log.debug(message, exc_info=True)


def _bind_entered_stream(parent, traced_stream):
    # on_stream_created must run before we retain the child. If it raises,
    # Python never calls __exit__/__aexit__, so finalize here. Do not retain
    # on failure: that would pin the child and block its __del__.
    try:
        callback = parent._self_on_stream_created
        if callback is not None:
            callback(traced_stream)
    except _recorded_stream_errors() as e:
        _safe_close_from_context_exit(
            parent._self_handler,
            e,
            "Failed to finalize traced stream after on_stream_created",
        )
        raise
    parent._self_entered_stream = traced_stream
    return traced_stream


class BaseStreamHandler(ABC):
    def __init__(self, integration, span, args, kwargs, **options):
        self.integration = integration
        self.primary_span = span
        self.request_args = args
        self.request_kwargs = kwargs
        self.options = options

        self.spans = [(span, kwargs)]
        self.chunks = self.initialize_chunk_storage()
        # NOTE: iteration (`__iter__`/`__next__`), context-manager `__exit__`,
        # and GC (`__del__`) all try to finish the span. Only the first call may run.
        self._finalized = False
        self._stream_started = False

    def initialize_chunk_storage(self):
        return []

    def add_span(self, span, kwargs):
        """
        Add a span to the list of spans to be finished when the stream ends. This is useful for integrations that
        need to create multiple spans for a single stream like LiteLLM.
        """
        self.spans.append((span, kwargs))

    def handle_exception(self, exception):
        if not self.primary_span:
            return
        # Use the passed exception, not sys.exc_info(). During __exit__,
        # sys.exc_info() can be a wrapped-cleanup error while exception is
        # the original body error we want on the span.
        if exception is not None:
            self.primary_span.set_exc_info(type(exception), exception, exception.__traceback__)
        else:
            self.primary_span.set_exc_info(*sys.exc_info())

    def start_stream(self):
        """Hook called once on iteration entry, before any chunk is pulled.

        Default is a no-op. Override to attach setup that must run lazily
        (only when the caller starts iterating, not at wrapper construction).
        Pairs with :meth:`finalize_stream`.
        """
        pass

    def wrap_iterator(self, iterator):
        """Return the object TracedStream pulls chunks from.

        Default returns it unchanged. Override to run code around each pull while
        the traced stream keeps proxying the original object, so callers can still
        use its other attributes and its context-manager protocol.
        """
        return iterator

    def should_yield_chunk(self, chunk) -> bool:
        """Whether a processed chunk should be surfaced to the caller.

        Default is to yield every chunk. Override to transparently swallow
        chunks the handler consumes for instrumentation but that the caller
        never asked to see (e.g. streaming events the integration enabled on
        the caller's behalf). ``process_chunk`` still runs for every chunk;
        only the yield is suppressed.
        """
        return True

    @abstractmethod
    def finalize_stream(self, exception=None):
        """
        Finalize the stream and complete all spans.

        This method is called when the stream ends (successfully or with error).
        Implementations should:
        1. Process accumulated chunks into final response
        2. Set appropriate span tags
        3. Finish all spans
        """
        raise NotImplementedError("finalize_stream must be implemented by the subclass")

    def close_stream(self, exception=None):
        """Call finalize_stream at most once.

        TracedStream finishes from __iter__/__next__, from __exit__, and from
        __del__ when a caller pulls chunks with next() and then drops the stream.
        Without this guard, span tags and span.finish() would fire twice.
        """
        if getattr(self, "_finalized", False):
            return
        self._finalized = True
        self.finalize_stream(exception)

    def _close_from_context_exit(self, exception=None):
        # A raise inside `with stream:` never hits __iter__/__next__'s except
        # block. Record it on the span before finishing, but only if iteration
        # has not already finalized: an error after a completed stream belongs
        # to the caller, not the LLM span.
        # CancelledError and DDBlockException are BaseException, so an
        # Exception-only check would finish an abort/cancel as success.
        if _is_recorded_stream_error(exception) and not getattr(self, "_finalized", False):
            self.handle_exception(exception)
        self.close_stream(exception)


class StreamHandler(BaseStreamHandler):
    """
    Instances of StreamHandler and AsyncStreamHandler contain the logic for initializing chunk storage, processing
    chunks, handling exceptions, and finalizing a stream. The only methods that need to be implemented are
    process_chunk (a callback function that is called for each chunk in the stream) and finalize_stream (a
    callback function that is called when the stream ends). All other methods are optional and can be
    overridden if needed (for example, extra exception processing logic in handle_exception).

    Note that it is possible to pass in extra arguments via the options argument in case you need to access other
    information within the stream handler that is not covered by the existing arguments.
    """

    @abstractmethod
    def process_chunk(self, chunk, iterator=None):
        """
        Process a single chunk from the stream.

        This method is called for each chunk as it's received.
        Implementations should extract and store relevant data.

        Args:
            chunk: The chunk object from the stream
            iterator: The sync iterator object from the stream
        """
        raise NotImplementedError("process_chunk must be implemented by the subclass")


class AsyncStreamHandler(BaseStreamHandler):
    """
    Async version of StreamHandler.
    """

    @abstractmethod
    async def process_chunk(self, chunk, iterator=None):
        """
        Process a single chunk from the stream.

        This method is called for each chunk as it's received.
        Implementations should extract and store relevant data.

        Args:
            chunk: The chunk object from the stream
            iterator: The async iterator object from the stream
        """
        raise NotImplementedError("process_chunk must be implemented by the subclass")


class TracedStream(wrapt.ObjectProxy):
    """
    The TracedStream and AsyncTracedStream classes are wrappers around the underlying stream object that deal with
    iterating over the stream and calling the stream handler to process chunks, handle exceptions, and finalize the
    stream. Because each library's streamed response is different, these traced stream classes are meant to be generic
    enough to work with iterables, iterators, generators, and context managers.
    """

    def __init__(self, wrapped, handler: StreamHandler, on_stream_created=None):
        """
        Wrap a stream object to trace the stream.

        Args:
            wrapped: The stream object to wrap
            handler: The StreamHandler instance to use for processing chunks
            on_stream_created: In the case that the stream is created by a stream manager, this
                callback function will be called when the underlying stream is created in case
                modifications to the stream object are needed
        """
        super().__init__(wrapped)
        self._self_handler = handler
        self._self_on_stream_created = on_stream_created
        self._self_stream_iter = handler.wrap_iterator(self.__wrapped__)
        # Tracks whether `handler.start_stream()` has fired.
        # Guards against double-firing when both ``__iter__`` and ``__next__``
        # are used on the same stream. It also ensures the hook does not run
        # on a stream that is constructed but never consumed.
        self._self_started = False
        # When __enter__ wraps a stream manager, it returns a child TracedStream.
        # The `with` statement only keeps the parent alive, so hold the child
        # here or __del__ would finalize the shared handler before the body runs.
        self._self_entered_stream: Optional[TracedStream] = None

    def _ensure_started(self):
        if not self._self_started:
            self._self_started = True
            self._self_handler._stream_started = True
            self._self_handler.start_stream()

    def __iter__(self):
        self._ensure_started()
        exc = None
        try:
            for chunk in self._self_stream_iter:
                self._self_handler.process_chunk(chunk, self._self_stream_iter)
                if self._self_handler.should_yield_chunk(chunk):
                    yield chunk
        except _recorded_stream_errors() as e:
            exc = e
            self._self_handler.handle_exception(e)
            raise
        finally:
            self._self_handler.close_stream(exc)

    def __next__(self):
        self._ensure_started()
        while True:
            try:
                chunk = self._self_stream_iter.__next__()
                self._self_handler.process_chunk(chunk, self._self_stream_iter)
            except StopIteration:
                self._self_handler.close_stream()
                raise
            except _recorded_stream_errors() as e:
                self._self_handler.handle_exception(e)
                self._self_handler.close_stream(e)
                raise
            if self._self_handler.should_yield_chunk(chunk):
                return chunk

    def __del__(self):
        # next() without exhausting never hits StopIteration, so
        # the LLM span would stay open until process exit and later work on
        # this worker would nest under it. Finalize here as a last resort.
        try:
            self._self_handler.close_stream()
        except Exception:  # nosec B110 - destructors must not raise
            pass

    def __enter__(self):
        """
        Enter the context of the stream.

        If the stream is wrapped by a stream manager, the stream manager will be entered and the
        underlying stream will be wrapped in a TracedStream object. We retain a reference to the
        underlying stream object to be consumed.

        If the stream is not wrapped by a stream manager, the stream will be returned as is.
        """
        result = self.__wrapped__.__enter__()
        if result is self.__wrapped__:
            return self
        # update iterator in case we are wrapping a stream manager
        self._self_stream_iter = self._self_handler.wrap_iterator(result)
        traced_stream = TracedStream(result, self._self_handler, self._self_on_stream_created)
        return _bind_entered_stream(self, traced_stream)

    def __exit__(self, exc_type, exc_val, exc_tb):
        # NOTE: callers that open the stream as a context manager and
        # do not iterate it to completion never hit `__iter__`/`__next__`
        # StopIteration, so the span would stay open and later requests on
        # this worker would nest under it. Close the wrapped stream first so a
        # cleanup failure is recorded before finalize; close_stream is a
        # no-op if iteration already finalized. Catch BaseException so
        # asyncio.CancelledError from wrapped cleanup still finalizes
        # instead of leaving the span open until __del__.
        close_exc = exc_val
        suppress = False
        try:
            suppress = self.__wrapped__.__exit__(exc_type, exc_val, exc_tb)
        except BaseException as e:
            if exc_val is None:
                close_exc = e
            raise
        finally:
            _safe_close_from_context_exit(
                self._self_handler,
                close_exc,
                "Failed to finalize traced stream on context-manager exit",
            )
            self._self_entered_stream = None
        return suppress

    @property
    def handler(self):
        return self._self_handler


class TracedAsyncStream(wrapt.ObjectProxy):
    """
    Async version of TracedStream.
    """

    def __init__(self, wrapped, handler: AsyncStreamHandler, on_stream_created=None):
        """
        Wrap an async stream object to trace the stream.

        Args:
            wrapped: The stream object to wrap
            handler: The AsyncStreamHandler instance to use for processing chunks
            on_stream_created: In the case that the stream is created by a stream manager, this
                callback function will be called when the underlying stream is created in case
                modifications to the stream object are needed
        """
        super().__init__(wrapped)
        self._self_handler = handler
        self._self_on_stream_created = on_stream_created
        self._self_async_stream_iter = handler.wrap_iterator(self.__wrapped__)
        # see ``TracedStream._self_started`` for rationale.
        self._self_started = False
        self._self_entered_stream: Optional[TracedAsyncStream] = None

    def _ensure_started(self):
        if not self._self_started:
            self._self_started = True
            self._self_handler._stream_started = True
            self._self_handler.start_stream()

    async def __aiter__(self):
        self._ensure_started()
        exc = None
        try:
            async for chunk in self._self_async_stream_iter:
                await self._self_handler.process_chunk(chunk, self._self_async_stream_iter)
                if self._self_handler.should_yield_chunk(chunk):
                    yield chunk
        except _recorded_stream_errors() as e:
            exc = e
            self._self_handler.handle_exception(e)
            raise
        finally:
            self._self_handler.close_stream(exc)

    async def __anext__(self):
        self._ensure_started()
        while True:
            try:
                chunk = await self._self_async_stream_iter.__anext__()
                await self._self_handler.process_chunk(chunk, self._self_async_stream_iter)
            except StopAsyncIteration:
                self._self_handler.close_stream()
                raise
            except _recorded_stream_errors() as e:
                self._self_handler.handle_exception(e)
                self._self_handler.close_stream(e)
                raise
            if self._self_handler.should_yield_chunk(chunk):
                return chunk

    def __del__(self):
        # see TracedStream.__del__ — same last-resort finalize for
        # dropped __anext__ iteration.
        try:
            self._self_handler.close_stream()
        except Exception:  # nosec B110 - destructors must not raise
            pass

    async def __aenter__(self):
        """
        Enter the context of the stream.

        If the stream is wrapped by a stream manager, the stream manager will be entered and the
        underlying stream will be wrapped in a TracedAsyncStream object. We retain a reference to the
        underlying stream object to be consumed.

        If the stream is not wrapped by a stream manager, the stream will be returned as is.
        """
        result = await self.__wrapped__.__aenter__()
        if result is self.__wrapped__:
            return self
        # update iterator in case we are wrapping a stream manager
        self._self_async_stream_iter = self._self_handler.wrap_iterator(result)
        traced_stream = TracedAsyncStream(result, self._self_handler, self._self_on_stream_created)
        return _bind_entered_stream(self, traced_stream)

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        close_exc = exc_val
        suppress = False
        try:
            suppress = await self.__wrapped__.__aexit__(exc_type, exc_val, exc_tb)
        except BaseException as e:
            if exc_val is None:
                close_exc = e
            raise
        finally:
            _safe_close_from_context_exit(
                self._self_handler,
                close_exc,
                "Failed to finalize traced async stream on context-manager exit",
            )
            self._self_entered_stream = None
        return suppress

    @property
    def handler(self):
        return self._self_handler


def make_traced_stream(wrapped, handler: Union[StreamHandler, AsyncStreamHandler], on_stream_created=None):
    """
    Create a TracedStream or TracedAsyncStream object from a stream object and a stream handler.
    """
    if isinstance(handler, AsyncStreamHandler):
        return TracedAsyncStream(wrapped, handler, on_stream_created)
    return TracedStream(wrapped, handler, on_stream_created)
