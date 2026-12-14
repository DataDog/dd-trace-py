import threading
import time
from unittest import mock

import pytest

from ddtrace.internal import forksafe
from ddtrace.internal import periodic
from ddtrace.internal.native._threads import PERIODIC_STOP
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.writer import TelemetryWriter
from ddtrace.internal.telemetry.writer import _TelemetryDependencyCollector


@pytest.fixture(autouse=True)
def reset_background_accounting():
    """Ensure clean background accounting state before and after every test."""
    periodic._reset_after_fork()
    yield
    periodic._reset_after_fork()


def _burn_cpu_ms(target_ms: float) -> int:
    """Burn CPU on the current thread for approximately target_ms milliseconds.

    Returns actual thread CPU nanoseconds consumed.
    """
    t0 = time.thread_time_ns()
    target_ns = int(target_ms * 1_000_000)
    acc = 0
    while (time.thread_time_ns() - t0) < target_ns:
        acc += sum(range(200))
    assert acc >= 0
    return time.thread_time_ns() - t0


def test_periodic_service_captures_cpu_and_wall_time():
    """A PeriodicService doing known CPU + sleep work has its CPU and wall time captured accurately."""
    done = threading.Event()
    measured_cpu_ns: list[int] = []
    measured_wall_ns: list[int] = []

    class CpuWorkService(periodic.PeriodicService):
        def periodic(self):
            w0 = time.monotonic_ns()
            cpu_ns = _burn_cpu_ms(15.0)
            time.sleep(0.015)
            wall_ns = time.monotonic_ns() - w0
            measured_cpu_ns.append(cpu_ns)
            measured_wall_ns.append(wall_ns)
            if len(measured_cpu_ns) >= 2:
                done.set()
                return PERIODIC_STOP
            return None

    svc = CpuWorkService(interval=0.001, no_wait_at_start=True)
    svc.start()
    try:
        assert done.wait(timeout=5.0), "PeriodicService did not complete 2 ticks in time"
    finally:
        svc.stop()
        svc.join(timeout=5.0)

    counters, cpu_pct = periodic.drain_background_accounting()
    assert "other" in counters
    cpu_ns, wall_ns, tick_count = counters["other"]

    expected_cpu = sum(measured_cpu_ns)
    expected_wall = sum(measured_wall_ns)

    assert tick_count == 2
    assert cpu_ns >= expected_cpu
    # Wrapper overhead should be tiny compared to 30ms of work.
    assert cpu_ns < expected_cpu + 10_000_000
    assert wall_ns >= expected_wall
    # Wall time includes sleep, so it must exceed CPU time.
    assert wall_ns > cpu_ns
    assert cpu_pct is not None
    assert 0.0 < cpu_pct <= 100.0

    # Drain must reset counters.
    counters_after, cpu_pct_after = periodic.drain_background_accounting()
    assert counters_after == {}
    assert cpu_pct_after is None


def test_exact_accounting_with_mocked_clocks(monkeypatch):
    """Exact CPU, wall, tick_count, and cpu_pct math with deterministic clocks."""
    cpu_ticks = iter([1_000_000, 3_500_000, 5_000_000, 7_500_000])
    wall_ticks = iter([10_000_000, 22_000_000, 30_000_000, 48_000_000])
    proc_ticks = iter([100_000_000, 120_000_000])

    monkeypatch.setattr(periodic, "_get_thread_time_ns", lambda: next(cpu_ticks))
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(wall_ticks))
    monkeypatch.setattr(time, "process_time_ns", lambda: next(proc_ticks))

    periodic._reset_after_fork()  # consumes 100_000_000

    class StatsService(periodic.PeriodicService):
        _telemetry_component = "stats_writer"

        def periodic(self):
            return "ok"

    svc = StatsService(interval=1.0)
    assert svc._run_periodic() == "ok"
    assert svc._run_periodic() == "ok"

    counters, cpu_pct = periodic.drain_background_accounting()  # consumes 120_000_000 (delta = 20ms)
    assert counters == {"stats_writer": (5_000_000, 30_000_000, 2)}
    # 5ms background CPU / 20ms process CPU = 25.0%
    assert cpu_pct == pytest.approx(25.0)


def test_bounded_component_tag_mapping():
    """All PeriodicService subclasses map to a bounded set of low-cardinality component tags."""
    from ddtrace.internal.writer.writer import HTTPWriter
    from ddtrace.internal.writer.writer import NativeWriter

    assert periodic.resolve_component_tag(HTTPWriter) == "trace_writer"
    assert periodic.resolve_component_tag(NativeWriter) == "trace_writer"
    assert periodic.resolve_component_tag(_TelemetryDependencyCollector) == "telemetry_writer"
    assert periodic.resolve_component_tag(periodic.Debouncer) == "other"

    # Module-prefix resolution for various SDK components.
    fake_rc = type(
        "RemoteConfigPoller", (periodic.PeriodicService,), {"__module__": "ddtrace.internal.remoteconfig.worker"}
    )
    fake_prof = type("Scheduler", (periodic.PeriodicService,), {"__module__": "ddtrace.profiling.scheduler"})
    fake_rt = type(
        "RuntimeWorker", (periodic.PeriodicService,), {"__module__": "ddtrace.internal.runtime.runtime_metrics"}
    )
    fake_dsm = type(
        "DataStreamsProcessor", (periodic.PeriodicService,), {"__module__": "ddtrace.internal.datastreams.processor"}
    )
    fake_llm = type("LLMObsWriter", (periodic.PeriodicService,), {"__module__": "ddtrace.llmobs._writer"})

    assert periodic.resolve_component_tag(fake_rc) == "remote_config"
    assert periodic.resolve_component_tag(fake_prof) == "profiler_scheduler"
    assert periodic.resolve_component_tag(fake_rt) == "runtime_metrics"
    assert periodic.resolve_component_tag(fake_dsm) == "datastreams"
    assert periodic.resolve_component_tag(fake_llm) == "llmobs_writer"

    # Explicit valid component override is honored.
    explicit_valid = type("CustomStats", (periodic.PeriodicService,), {"_telemetry_component": "stats_writer"})
    assert periodic.resolve_component_tag(explicit_valid) == "stats_writer"

    # Arbitrary or high-cardinality overrides are rejected and mapped to "other".
    for i in range(10):
        unbounded = type(
            f"DynamicService_{i}",
            (periodic.PeriodicService,),
            {"__module__": f"user_app.dynamic_{i}", "_telemetry_component": f"unbounded_tag_{i}"},
        )
        tag = periodic.resolve_component_tag(unbounded)
        assert tag == "other"
        assert tag in periodic.KNOWN_COMPONENTS


def test_fork_safety_reset_after_fork(monkeypatch):
    """_reset_after_fork clears inherited parent counters and resets process_time_ns baseline."""
    assert periodic._reset_after_fork in forksafe._registry

    periodic._record_background_tick("trace_writer", 4_000_000, 10_000_000)
    periodic._record_background_tick("remote_config", 2_000_000, 8_000_000)
    assert len(periodic._bg_counters) == 2

    monkeypatch.setattr(time, "process_time_ns", lambda: 999_000_000)
    periodic._reset_after_fork()

    assert periodic._bg_counters == {}
    assert periodic._last_process_time_ns == 999_000_000

    counters, cpu_pct = periodic.drain_background_accounting()
    assert counters == {}
    assert cpu_pct is None


def test_unhooked_fork_pid_change_resets_state(monkeypatch):
    """Even if a fork bypassed forksafe hooks, a PID change discards stale parent counters."""
    periodic._record_background_tick("trace_writer", 5_000_000, 12_000_000)
    # Simulate running in a child PID without _reset_after_fork having been called.
    monkeypatch.setattr(periodic, "_accounting_pid", -1)

    counters, cpu_pct = periodic.drain_background_accounting()
    assert counters == {}
    assert cpu_pct is None


def test_zero_division_and_negative_delta_guards(monkeypatch):
    """Zero or negative process_time_ns deltas do not raise and yield cpu_pct=None."""
    # Zero delta guard.
    monkeypatch.setattr(time, "process_time_ns", lambda: 500_000_000)
    periodic._reset_after_fork()
    periodic._record_background_tick("trace_writer", 1_000_000, 2_000_000)

    counters, cpu_pct = periodic.drain_background_accounting()
    assert counters == {"trace_writer": (1_000_000, 2_000_000, 1)}
    assert cpu_pct is None

    # Negative delta guard (clock regression / fork edge case).
    proc_values = iter([500_000_000, 400_000_000])
    monkeypatch.setattr(time, "process_time_ns", lambda: next(proc_values))
    periodic._reset_after_fork()
    periodic._record_background_tick("trace_writer", 1_000_000, 2_000_000)

    counters, cpu_pct = periodic.drain_background_accounting()
    assert counters == {"trace_writer": (1_000_000, 2_000_000, 1)}
    assert cpu_pct is None

    # Negative tick deltas are clamped to 0.
    periodic._record_background_tick("other", -500, -1000)
    assert periodic._bg_counters["other"] == [0, 0, 1]


def test_cpu_pct_clamped_to_100(monkeypatch):
    """If background thread CPU slightly exceeds process CPU delta due to clock skew, clamp to 100.0."""
    proc_values = iter([100_000_000, 101_000_000])  # delta = 1ms
    monkeypatch.setattr(time, "process_time_ns", lambda: next(proc_values))
    periodic._reset_after_fork()
    periodic._record_background_tick("trace_writer", 1_500_000, 2_000_000)  # 1.5ms > 1ms

    _, cpu_pct = periodic.drain_background_accounting()
    assert cpu_pct == 100.0


def test_periodic_exception_still_records_accounting(monkeypatch):
    """An exception inside periodic() still records CPU/wall time and propagates."""
    cpu_ticks = iter([1_000_000, 2_500_000])
    wall_ticks = iter([10_000_000, 15_000_000])
    monkeypatch.setattr(periodic, "_get_thread_time_ns", lambda: next(cpu_ticks))
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(wall_ticks))

    class FailingService(periodic.PeriodicService):
        def periodic(self):
            raise ValueError("boom")

    svc = FailingService(interval=1.0)
    with pytest.raises(ValueError, match="boom"):
        svc._run_periodic()

    counters, _ = periodic.drain_background_accounting()
    assert counters == {"other": (1_500_000, 5_000_000, 1)}


def test_telemetry_writer_emits_background_metrics(monkeypatch):
    """TelemetryWriter._report_background_accounting emits the expected count, distribution, and gauge metrics."""
    proc_values = iter([100_000_000, 110_000_000])  # delta = 10ms
    monkeypatch.setattr(time, "process_time_ns", lambda: next(proc_values))
    periodic._reset_after_fork()

    periodic._record_background_tick("trace_writer", 1_500_000, 4_000_000)  # 1500 us, 4.0 ms
    periodic._record_background_tick("remote_config", 500_000, 2_500_000)  # 500 us, 2.5 ms

    writer = object.__new__(TelemetryWriter)
    writer.add_count_metric = mock.MagicMock()
    writer.add_distribution_metric = mock.MagicMock()
    writer.add_gauge_metric = mock.MagicMock()

    writer._report_background_accounting()

    writer.add_count_metric.assert_any_call(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.cpu_time_us",
        1500,
        tags=(("component", "trace_writer"),),
    )
    writer.add_count_metric.assert_any_call(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.cpu_time_us",
        500,
        tags=(("component", "remote_config"),),
    )
    assert writer.add_count_metric.call_count == 2

    writer.add_distribution_metric.assert_any_call(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.wall_time_ms",
        pytest.approx(4.0),
        tags=(("component", "trace_writer"),),
    )
    writer.add_distribution_metric.assert_any_call(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.wall_time_ms",
        pytest.approx(2.5),
        tags=(("component", "remote_config"),),
    )
    assert writer.add_distribution_metric.call_count == 2

    # Total bg CPU = 2ms / 10ms process CPU = 20.0%
    writer.add_gauge_metric.assert_called_once_with(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.cpu_pct",
        pytest.approx(20.0),
        tags=(("component", "total"),),
    )


def test_telemetry_writer_skips_cpu_pct_on_zero_delta(monkeypatch):
    """When delta_process_ns <= 0, TelemetryWriter still emits per-component counts/distributions but skips cpu_pct."""
    monkeypatch.setattr(time, "process_time_ns", lambda: 100_000_000)
    periodic._reset_after_fork()
    periodic._record_background_tick("trace_writer", 2_000_000, 5_000_000)

    writer = object.__new__(TelemetryWriter)
    writer.add_count_metric = mock.MagicMock()
    writer.add_distribution_metric = mock.MagicMock()
    writer.add_gauge_metric = mock.MagicMock()

    writer._report_background_accounting()

    assert writer.add_count_metric.call_count == 1
    assert writer.add_distribution_metric.call_count == 1
    writer.add_gauge_metric.assert_not_called()


def test_telemetry_writer_periodic_invokes_background_accounting(monkeypatch):
    """TelemetryWriter.periodic() drains and emits background accounting metrics once per flush cycle."""
    proc_values = iter([200_000_000, 220_000_000])  # delta = 20ms
    monkeypatch.setattr(time, "process_time_ns", lambda: next(proc_values))
    periodic._reset_after_fork()
    periodic._record_background_tick("trace_writer", 4_000_000, 8_000_000)

    writer = object.__new__(TelemetryWriter)
    writer._is_microvm = False
    writer._worker = mock.MagicMock()
    writer.started = True
    writer._enabled = True
    writer.app_started = mock.MagicMock()
    writer._report_dependencies = mock.MagicMock()
    writer.add_count_metric = mock.MagicMock()
    writer.add_distribution_metric = mock.MagicMock()
    writer.add_gauge_metric = mock.MagicMock()

    writer.periodic(force_flush=False)

    writer.add_count_metric.assert_called_once_with(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.cpu_time_us",
        4000,
        tags=(("component", "trace_writer"),),
    )
    writer.add_distribution_metric.assert_called_once_with(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.wall_time_ms",
        pytest.approx(8.0),
        tags=(("component", "trace_writer"),),
    )
    writer.add_gauge_metric.assert_called_once_with(
        TELEMETRY_NAMESPACE.TRACERS,
        "background.cpu_pct",
        pytest.approx(20.0),
        tags=(("component", "total"),),
    )
