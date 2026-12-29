from typing import Any
from typing import Optional

from ddtrace.contrib.internal.stream_handler import AsyncStreamHandler
from ddtrace.contrib.internal.stream_handler import StreamHandler


class BaseVertexAIStreamHandler:
    """Mixed into StreamHandler/AsyncStreamHandler, which provide chunks and options."""

    chunks: list[Any]
    options: dict[str, Any]

    def _process_chunk(self, chunk: Any) -> None:
        # only keep track of the first chunk for chat messages since
        # it is modified during the streaming process
        if not self.options.get("is_chat", False) or not self.chunks:
            self.chunks.append(chunk)

    def finalize_stream(self, exception: Optional[BaseException] = None) -> None:
        """Dispatch the deferred ended event with the streamed chunks, which finishes the span."""
        ctx = self.options["ctx"]
        ctx.event.response = self.chunks
        # The traced stream records a stream error on the span before finalizing, so dispatching it again would
        # report the same failure twice.
        ctx.dispatch_ended_event()


class VertexAIStreamHandler(BaseVertexAIStreamHandler, StreamHandler):
    def process_chunk(self, chunk: Any, iterator: Any = None) -> None:
        self._process_chunk(chunk)


class VertexAIAsyncStreamHandler(BaseVertexAIStreamHandler, AsyncStreamHandler):
    async def process_chunk(self, chunk: Any, iterator: Any = None) -> None:
        self._process_chunk(chunk)
