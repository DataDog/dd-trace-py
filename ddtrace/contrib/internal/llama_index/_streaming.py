from __future__ import annotations

import inspect
import sys
from typing import TYPE_CHECKING
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.internal import core
from ddtrace.internal.core.exception import ContextExceptionEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.streaming import AsyncStreamHandler
from ddtrace.internal.utils.streaming import StreamHandler
from ddtrace.internal.utils.streaming import make_traced_stream


if TYPE_CHECKING:
    from ddtrace.trace import Span

log = get_logger(__name__)


class _BaseLlamaIndexStreamHandler:
    """Shared finalization logic for sync and async LlamaIndex stream handlers.

    This is a mixin combined with StreamHandler or AsyncStreamHandler,
    which provide the attributes below via BaseStreamHandler.__init__.
    """

    options: dict[str, Any]
    primary_span: Span
    request_args: tuple
    request_kwargs: dict[str, Any]
    chunks: list[Any]

    def handle_exception(self, exception: Optional[BaseException]) -> None:
        # Shared callers only pass _RECORDED_STREAM_ERRORS here, always before finalize_stream,
        # so tracing records the error before LLMObs extracts the partial response.
        exc_info = (type(exception), exception, exception.__traceback__) if exception is not None else sys.exc_info()
        core.dispatch_event(ContextExceptionEvent(context=self.options["ctx"], exc_info=exc_info))

    def finalize_stream(self, exception: Optional[BaseException] = None) -> None:
        """Dispatch the deferred ended event with the constructed response.

        Errors are recorded earlier by handle_exception. The TracingSubscriber's
        _on_context_ended will set LLMObs tags (via on_ended) and finish the span.
        """
        ctx = self.options["ctx"]
        try:
            # LlamaIndex streams accumulate — the last chunk has the full content and usage info.
            ctx.event.response = self.chunks[-1] if self.chunks else None
        except Exception:
            log.warning("Error processing streamed LlamaIndex response.", exc_info=True)
        ctx.dispatch_ended_event()


class LlamaIndexStreamHandler(_BaseLlamaIndexStreamHandler, StreamHandler):
    def process_chunk(self, chunk: Any, iterator: Any = None) -> None:
        self.chunks.append(chunk)


class LlamaIndexAsyncStreamHandler(_BaseLlamaIndexStreamHandler, AsyncStreamHandler):
    async def process_chunk(self, chunk: Any, iterator: Any = None) -> None:
        self.chunks.append(chunk)


def handle_streamed_response(
    resp: Any,
    args: tuple,
    kwargs: dict[str, Any],
    ctx: core.ExecutionContext,
) -> Any:
    """Wrap a sync or async LlamaIndex stream for tracing.

    The handlers only need the context to dispatch the deferred ended event, so the
    integration slot BaseStreamHandler keeps for other integrations goes unused.
    """
    handler: Union[LlamaIndexStreamHandler, LlamaIndexAsyncStreamHandler]
    if inspect.isasyncgen(resp):
        handler = LlamaIndexAsyncStreamHandler(None, span_from_context(ctx), args, kwargs, ctx=ctx)
    else:
        handler = LlamaIndexStreamHandler(None, span_from_context(ctx), args, kwargs, ctx=ctx)
    return make_traced_stream(resp, handler)
