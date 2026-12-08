"""Stride-sampled hot-path timing and periodic workload-driver gauge registry.

Designed to measure tracer hot-path overhead with minimal per-span cost and emit
aggregated signals once per ``TelemetryWriter.periodic()`` cycle.
"""

import time
from typing import Callable
from typing import NamedTuple
from typing import Optional

from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE


log = get_logger(__name__)

DEFAULT_HOTPATH_STRIDE = 1024


class HotPathSnapshot(NamedTuple):
    """Aggregated hot-path timing snapshot for one telemetry flush window."""

    spans_finished: int
    sample_count: int
    total_sampled_ns: int
    delta_cpu_ns: int
    mean_span_us: Optional[float]
    estimated_cpu_pct: Optional[float]


class HotPathTimer:
    """Stride-sampled wall-clock timer for hot-path operations.

    Samples 1 in N calls using a power-of-two bitmask ``(counter & (N - 1)) == 0``
    and accumulates ``(sample_count, total_sampled_ns)`` in plain ints without
    taking a lock on the hot path.
    """

    __slots__ = (
        "_stride",
        "_mask",
        "_enabled",
        "_counter",
        "_last_drained_counter",
        "_sample_count",
        "_total_sampled_ns",
        "_last_cpu_ns",
    )

    def __init__(self, stride: int = DEFAULT_HOTPATH_STRIDE) -> None:
        self._stride: int = 0
        self._mask: int = 0
        self._enabled: bool = False
        self._counter: int = 0
        self._last_drained_counter: int = 0
        self._sample_count: int = 0
        self._total_sampled_ns: int = 0
        self._last_cpu_ns: int = time.process_time_ns()
        self.set_stride(stride)

    @property
    def stride(self) -> int:
        return self._stride

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_stride(self, stride: int) -> None:
        """Configure sampling stride (power of two, or 0 to disable) and reset counters."""
        if stride < 0:
            raise ValueError(f"stride must be >= 0, got {stride}")
        if stride == 0:
            self._stride = 0
            self._mask = 0
            self._enabled = False
        else:
            if stride & (stride - 1):
                raise ValueError(f"stride must be a power of two, got {stride}")
            self._stride = stride
            self._mask = stride - 1
            self._enabled = True
        self.reset()

    def reset(self) -> None:
        """Reset all counters and CPU baseline (safe to call on drain or after fork)."""
        self._counter = 0
        self._last_drained_counter = 0
        self._sample_count = 0
        self._total_sampled_ns = 0
        self._last_cpu_ns = time.process_time_ns()

    def drain(self) -> HotPathSnapshot:
        """Drain accumulated samples for the current window and compute summary metrics."""
        current_counter = self._counter
        spans_finished = current_counter - self._last_drained_counter
        self._last_drained_counter = current_counter

        sample_count = self._sample_count
        self._sample_count = 0

        total_sampled_ns = self._total_sampled_ns
        self._total_sampled_ns = 0

        now_cpu_ns = time.process_time_ns()
        delta_cpu_ns = now_cpu_ns - self._last_cpu_ns
        self._last_cpu_ns = now_cpu_ns

        mean_span_us: Optional[float] = None
        estimated_cpu_pct: Optional[float] = None
        if sample_count > 0:
            mean_span_us = (total_sampled_ns / sample_count) / 1000.0
            delta_cpu_us = delta_cpu_ns / 1000.0
            if delta_cpu_us > 0.0:
                estimated_cpu_pct = (mean_span_us * spans_finished) / delta_cpu_us * 100.0

        return HotPathSnapshot(
            spans_finished=spans_finished,
            sample_count=sample_count,
            total_sampled_ns=total_sampled_ns,
            delta_cpu_ns=delta_cpu_ns,
            mean_span_us=mean_span_us,
            estimated_cpu_pct=estimated_cpu_pct,
        )


# Process-wide hot-path timer for SpanAggregator.on_span_finish.
span_finish_timer = HotPathTimer(DEFAULT_HOTPATH_STRIDE)
forksafe.register(span_finish_timer.reset)


_GaugeProvider = Callable[[], Optional[float]]
_gauge_providers: dict[tuple[TELEMETRY_NAMESPACE, str], _GaugeProvider] = {}
_gauge_providers_lock = forksafe.Lock()


def register_gauge_provider(
    name: str,
    provider: _GaugeProvider,
    namespace: TELEMETRY_NAMESPACE = TELEMETRY_NAMESPACE.TRACERS,
) -> None:
    """Register a zero-hot-path-cost gauge callback read once per telemetry flush."""
    with _gauge_providers_lock:
        _gauge_providers[(namespace, name)] = provider


def unregister_gauge_provider(
    name: str,
    namespace: TELEMETRY_NAMESPACE = TELEMETRY_NAMESPACE.TRACERS,
) -> None:
    """Remove a previously registered gauge callback."""
    with _gauge_providers_lock:
        _gauge_providers.pop((namespace, name), None)


def collect_gauge_providers() -> list[tuple[TELEMETRY_NAMESPACE, str, float]]:
    """Evaluate all registered gauge callbacks and return ``(namespace, name, value)`` tuples."""
    with _gauge_providers_lock:
        items = list(_gauge_providers.items())
    results: list[tuple[TELEMETRY_NAMESPACE, str, float]] = []
    for (namespace, name), provider in items:
        try:
            value = provider()
        except Exception:
            log.debug("Telemetry gauge provider %s failed", name, exc_info=True)
            continue
        if value is not None:
            results.append((namespace, name, float(value)))
    return results
