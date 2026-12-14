import os
from unittest import mock

import pytest

import ddtrace._monkey as _monkey
from ddtrace._trace.sampler import DatadogSampler
from ddtrace._trace.sampling_rule import SamplingRule
from ddtrace._trace.tracer import Tracer
from ddtrace.internal import forksafe
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.hotpath import DEFAULT_HOTPATH_STRIDE
from ddtrace.internal.telemetry.hotpath import HotPathTimer
from ddtrace.internal.telemetry.hotpath import collect_gauge_providers
from ddtrace.internal.telemetry.hotpath import register_gauge_provider
from ddtrace.internal.telemetry.hotpath import span_finish_timer
from ddtrace.internal.telemetry.hotpath import unregister_gauge_provider
from ddtrace.internal.telemetry.writer import TelemetryWriter
from ddtrace.internal.writer import TraceWriter


class _NoopTraceWriter(TraceWriter):
    def recreate(self, appsec_enabled=None):
        return self

    def stop(self, timeout=None):
        pass

    def write(self, spans=None):
        pass

    def flush_queue(self):
        pass


@pytest.fixture(autouse=True)
def _restore_span_finish_timer():
    prev_stride = span_finish_timer.stride
    span_finish_timer.set_stride(DEFAULT_HOTPATH_STRIDE)
    yield
    span_finish_timer.set_stride(prev_stride)


def test_hotpath_timer_stride_validation():
    timer = HotPathTimer(stride=1024)
    assert timer.stride == 1024
    assert timer.enabled is True

    timer.set_stride(0)
    assert timer.stride == 0
    assert timer.enabled is False

    timer.set_stride(1)
    assert timer.stride == 1
    assert timer.enabled is True

    for invalid in (-1, 3, 100, 1000):
        with pytest.raises(ValueError):
            timer.set_stride(invalid)


@pytest.mark.parametrize(
    "stride,num_spans,expected_samples",
    [
        (1024, 4096, 4),
        (256, 1024, 4),
        (1, 50, 50),
        (0, 2048, 0),
    ],
)
def test_stride_sampling_rate_and_drain(stride, num_spans, expected_samples):
    span_finish_timer.set_stride(stride)

    tracer = Tracer()
    tracer._span_aggregator._replace_writer(_NoopTraceWriter())

    for _ in range(num_spans):
        with tracer.trace("hotpath.op", service="test-svc"):
            pass

    snap = span_finish_timer.drain()
    assert snap.spans_finished == num_spans
    assert snap.sample_count == expected_samples

    if expected_samples > 0:
        assert snap.total_sampled_ns > 0
        assert snap.mean_span_us is not None and snap.mean_span_us > 0.0
        assert snap.estimated_cpu_pct is not None and snap.estimated_cpu_pct > 0.0
    else:
        assert snap.total_sampled_ns == 0
        assert snap.mean_span_us is None
        assert snap.estimated_cpu_pct is None

    # Second drain with no activity resets cleanly and emits no samples.
    idle_snap = span_finish_timer.drain()
    assert idle_snap.spans_finished == 0
    assert idle_snap.sample_count == 0
    assert idle_snap.total_sampled_ns == 0
    assert idle_snap.mean_span_us is None
    assert idle_snap.estimated_cpu_pct is None


def test_hotpath_timer_registered_with_forksafe_and_resets():
    assert span_finish_timer.reset in forksafe._registry

    span_finish_timer.set_stride(1)
    tracer = Tracer()
    tracer._span_aggregator._replace_writer(_NoopTraceWriter())
    for _ in range(10):
        with tracer.trace("pre.fork"):
            pass

    assert span_finish_timer._counter == 10
    assert span_finish_timer._sample_count == 10

    # Simulate after-in-child fork hook execution.
    span_finish_timer.reset()
    snap = span_finish_timer.drain()
    assert snap.spans_finished == 0
    assert snap.sample_count == 0
    assert snap.total_sampled_ns == 0
    assert snap.mean_span_us is None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork not available")
def test_hotpath_timer_resets_across_real_fork():
    span_finish_timer.set_stride(1)
    tracer = Tracer()
    tracer._span_aggregator._replace_writer(_NoopTraceWriter())
    for _ in range(5):
        with tracer.trace("parent.span"):
            pass
    assert span_finish_timer._sample_count == 5

    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(r_fd)
            snap = span_finish_timer.drain()
            os.write(w_fd, f"{snap.spans_finished},{snap.sample_count},{snap.total_sampled_ns}".encode())
            os.close(w_fd)
        finally:
            os._exit(0)
    else:
        os.close(w_fd)
        _, status = os.waitpid(pid, 0)
        payload = os.read(r_fd, 128).decode()
        os.close(r_fd)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        assert payload == "0,0,0"


def test_workload_driver_gauges_and_hotpath_metrics_on_periodic_flush():
    span_finish_timer.set_stride(16)

    tracer = Tracer()
    tracer._span_aggregator._replace_writer(_NoopTraceWriter())
    rules = [SamplingRule(sample_rate=1.0, service=f"svc-{i}", name=f"op-{i}") for i in range(7)]
    tracer._sampler = DatadogSampler(rules=rules)

    # Simulate patched integrations and tracked modules.
    orig_patched = set(_monkey._PATCHED_MODULES)
    _monkey._PATCHED_MODULES.update({"fake_int_a", "fake_int_b", "fake_int_c"})
    expected_patched = len(_monkey._PATCHED_MODULES)

    writer = TelemetryWriter.__new__(TelemetryWriter)
    writer._enabled = True
    writer._is_microvm = False
    writer._worker = mock.MagicMock()
    writer.started = True
    from ddtrace.internal.telemetry.dependency_tracker import DependencyTracker

    tracker = DependencyTracker()
    tracker._modules_already_imported.update({"mod_a", "mod_b", "mod_c", "mod_d"})
    writer._dependency_tracker = tracker

    recorded_gauges: dict[str, float] = {}

    def _capture_gauge(namespace, name, value, tags=None):
        assert namespace == TELEMETRY_NAMESPACE.TRACERS
        recorded_gauges[name] = value

    writer.add_gauge_metric = _capture_gauge
    writer.app_started = lambda: None
    writer._report_dependencies = lambda: None

    try:
        # Finish 64 spans -> 64 / 16 = 4 samples.
        for _ in range(64):
            with tracer.trace("work.op", service="svc-0"):
                pass

        writer.periodic(force_flush=False)

        assert recorded_gauges["tracer.sampler.rule_count"] == 7.0
        assert recorded_gauges["tracer.integrations.patched_count"] == float(expected_patched)
        assert recorded_gauges["telemetry.dependency_tracker.module_count"] == 4.0
        assert "tracer.hotpath.span_finish_us" in recorded_gauges
        assert recorded_gauges["tracer.hotpath.span_finish_us"] > 0.0
        assert "tracer.hotpath.estimated_cpu_pct" in recorded_gauges
        assert recorded_gauges["tracer.hotpath.estimated_cpu_pct"] > 0.0

        # Updating sampling rules dynamically is immediately reflected on the next flush.
        tracer._sampler = DatadogSampler(rules=[])
        recorded_gauges.clear()
        writer.periodic(force_flush=False)

        assert recorded_gauges["tracer.sampler.rule_count"] == 0.0
        assert recorded_gauges["tracer.integrations.patched_count"] == float(expected_patched)
        assert recorded_gauges["telemetry.dependency_tracker.module_count"] == 4.0
        # No spans finished in the second window -> hotpath timing gauges omitted.
        assert "tracer.hotpath.span_finish_us" not in recorded_gauges
        assert "tracer.hotpath.estimated_cpu_pct" not in recorded_gauges
    finally:
        _monkey._PATCHED_MODULES.clear()
        _monkey._PATCHED_MODULES.update(orig_patched)


def test_gauge_provider_registration_and_error_isolation():
    register_gauge_provider("test.good_gauge", lambda: 42.5)
    register_gauge_provider("test.none_gauge", lambda: None)
    register_gauge_provider("test.bad_gauge", lambda: 1 / 0)
    try:
        collected = {name: val for _, name, val in collect_gauge_providers()}
        assert collected["test.good_gauge"] == 42.5
        assert "test.none_gauge" not in collected
        assert "test.bad_gauge" not in collected
    finally:
        unregister_gauge_provider("test.good_gauge")
        unregister_gauge_provider("test.none_gauge")
        unregister_gauge_provider("test.bad_gauge")
