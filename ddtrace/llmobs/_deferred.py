from typing import Any
from typing import Callable

from ddtrace.internal.logger import get_logger
from ddtrace.internal.periodic import PeriodicService
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.threads import RLock
from ddtrace.llmobs import _telemetry as telemetry


logger = get_logger(__name__)


class DeferredSpanRunner(PeriodicService):
    """Finishes LLMObs span events away from the thread that finished the span.

    ``LLMObs._on_span_finish`` reads everything it needs from the span and enqueues the rest of the
    work here (the user span processor, writing its result into the event, enqueueing the event to
    the writer). Each ``periodic`` call finishes what is buffered, one item at a time in the order
    the spans finished, and never two calls at once: a span processor may rely on seeing a trace's
    spans in that order. A call made from inside a run on the same thread (a span processor that
    calls ``LLMObs.flush()``) returns at once, and what was enqueued meanwhile waits for the next run,
    after what this one still holds.
    """

    BUFFER_LIMIT = 1000

    def __init__(self, interval: float, finish: Callable[[Any], None]) -> None:
        # LLMObs gives a forked child a new runner (``_child_after_fork``): restarting this one there as
        # well would finish the spans the parent was holding a second time.
        super().__init__(interval=interval, autorestart=False)
        self._finish = finish
        self._lock = RLock()
        self._run_lock = RLock()
        self._running = False
        self._buffer: list[Any] = []

    def enqueue(self, item: Any) -> None:
        if self.status == ServiceStatus.STOPPED:
            return
        with self._lock:
            if len(self._buffer) >= self.BUFFER_LIMIT:
                logger.warning(
                    "%r buffer full (limit is %d), dropping span event", self.__class__.__name__, self.BUFFER_LIMIT
                )
                telemetry.record_dropped_payload(1, event_type="span", error="buffer_full")
                return
            self._buffer.append(item)

    def periodic(self) -> None:
        with self._run_lock:
            if self._running:  # only this thread can be inside the run lock: a call from inside a run
                return
            self._running = True
            try:
                with self._lock:
                    items, self._buffer = self._buffer, []
                for item in items:
                    try:
                        self._finish(item)
                    except Exception:
                        logger.error("failed to finish a deferred LLMObs span event", exc_info=True)
            finally:
                self._running = False

    def _stop_service(self, *args: Any, **kwargs: Any) -> None:
        super()._stop_service(*args, **kwargs)
        # Finish what is left on the stopping thread; the run lock waits for a run in progress.
        self.periodic()

    def recreate(self) -> "DeferredSpanRunner":
        return self.__class__(interval=self._interval, finish=self._finish)
