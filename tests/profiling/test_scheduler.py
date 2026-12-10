import logging
import threading
import typing as t
from unittest import mock

import pytest

from ddtrace.internal import service
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.settings.profiling import config as profiling_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.profiling import scheduler


def test_interval_is_read_when_built(monkeypatch: pytest.MonkeyPatch) -> None:
    # Remote config changes the upload interval after the scheduler module is imported.
    monkeypatch.setattr(profiling_config, "upload_interval", 12.0)

    assert scheduler.Scheduler().interval == 12.0


def test_serverless_scheduler_interval_none_uses_forced_interval() -> None:
    s = scheduler.ServerlessScheduler(interval=None)

    assert s.interval == scheduler.ServerlessScheduler.FORCED_INTERVAL


def test_exporter_failure(caplog: pytest.LogCaptureFixture) -> None:
    s = scheduler.Scheduler()

    with caplog.at_level(logging.DEBUG, logger="ddtrace.profiling.scheduler"):
        with mock.patch.object(ddup, "upload", side_effect=RuntimeError("LOL")):
            s.flush()

    assert (
        "ddtrace.profiling.scheduler",
        logging.ERROR,
        "[profiling] Failed to upload profile",
    ) in caplog.record_tuples


def test_periodic_survives_export_failure() -> None:
    attempts: list[None] = []
    exported_again = threading.Event()

    def flaky_upload(*args: t.Any, **kwargs: t.Any) -> None:
        attempts.append(None)
        if len(attempts) == 1:
            raise RuntimeError("transient export failure")
        if len(attempts) >= 3:
            exported_again.set()

    s = scheduler.Scheduler(interval=0.05)
    with mock.patch.object(ddup, "upload", flaky_upload):
        s.start()
        try:
            assert exported_again.wait(30), "scheduler stopped exporting after %d attempt(s)" % len(attempts)
        finally:
            s.stop()
            s.join()


def test_thread_name() -> None:
    s = scheduler.Scheduler()
    s.start()
    assert s._worker is not None
    assert s._worker.name == "ddtrace.profiling.scheduler:Scheduler"
    s.stop()


def test_before_flush() -> None:
    x: dict[str, bool] = {}

    def call_me() -> None:
        x["OK"] = True

    s = scheduler.Scheduler(before_flush=call_me)
    s.flush()
    assert x["OK"]


def test_before_flush_failure(caplog: pytest.LogCaptureFixture) -> None:
    def call_me() -> None:
        raise Exception("LOL")

    s = scheduler.Scheduler(before_flush=call_me)
    s.flush()
    assert caplog.record_tuples == [
        (("ddtrace.profiling.scheduler", logging.ERROR, "[profiling] Scheduler before_flush hook failed"))
    ]


@mock.patch("ddtrace.profiling.scheduler.Scheduler.periodic")
@mock.patch("ddtrace.profiling.scheduler.time.time_ns")
def test_serverless_periodic(mock_time_ns: mock.MagicMock, mock_periodic: mock.MagicMock) -> None:
    s = scheduler.ServerlessScheduler()
    # Fake start()
    s._last_export = 0
    mock_time_ns.return_value = int(s.FORCED_INTERVAL * s.FLUSH_AFTER_INTERVALS * 1e9)

    for _ in range(int(s.FLUSH_AFTER_INTERVALS) - 1):
        s.periodic()

    assert s._profiled_intervals == s.FLUSH_AFTER_INTERVALS - 1
    mock_periodic.assert_not_called()

    s.periodic()

    assert s._profiled_intervals == 0
    assert s.interval == 1
    mock_periodic.assert_called_once_with()


def test_flush_reports_frame_stats_to_telemetry() -> None:
    frame_stats: dict[str, t.Any] = {
        "collectors": {
            "alloc": {
                "max_frames": 64,
                "samples": 10,
                "samples_truncated": 4,
                "frames_dropped": 144,
                "max_depth": 100,
                "depth_buckets": {"le_64": 6, "le_128": 4, "le_256": 0, "le_599": 0, "gt_599": 0},
            },
        },
        "memalloc_walk_ns": 5000,
    }

    with mock.patch.object(ddup, "upload"), mock.patch.object(ddup, "take_frame_stats", return_value=frame_stats):
        with mock.patch.object(scheduler, "telemetry_writer") as writer:
            scheduler.Scheduler().flush()

    namespace: TELEMETRY_NAMESPACE = TELEMETRY_NAMESPACE.PROFILER
    tags: tuple[tuple[str, str], ...] = (("collector", "alloc"), ("max_frames", "64"))
    assert writer.add_count_metric.call_args_list == [
        mock.call(namespace, "frames.samples", 10, tags),
        mock.call(namespace, "frames.samples_truncated", 4, tags),
        mock.call(namespace, "frames.stack_depth", 6, tags + (("depth", "le_64"),)),
        mock.call(namespace, "frames.stack_depth", 4, tags + (("depth", "le_128"),)),
    ]
    assert writer.add_distribution_metric.call_args_list == [
        mock.call(namespace, "frames.max_depth", 100, tags),
        mock.call(namespace, "memalloc.walk_ns", 5000, (("max_frames", "64"),)),
    ]


def test_flush_takes_frame_stats_without_reporting_when_telemetry_disabled() -> None:
    """Signal-driven flushes still take (reset) frame stats but must not write telemetry."""
    with (
        mock.patch.object(ddup, "upload", return_value="{}"),
        mock.patch.object(ddup, "take_frame_stats", return_value={"collectors": {}, "memalloc_walk_ns": 0}) as take,
        mock.patch.object(scheduler, "_report_frame_stats") as report,
        mock.patch("ddtrace.profiling.telemetry.emit_profiler_telemetry") as emit,
    ):
        scheduler.Scheduler().flush(emit_telemetry=False)

    take.assert_called_once()
    report.assert_not_called()
    emit.assert_not_called()


@pytest.mark.parametrize("failing_target", ("take_frame_stats", "_report_frame_stats"))
def test_flush_survives_frame_stats_failure(caplog: pytest.LogCaptureFixture, failing_target: str) -> None:
    with (
        caplog.at_level(logging.DEBUG, logger="ddtrace.profiling.scheduler"),
        mock.patch.object(ddup, "upload") as upload,
    ):
        s: scheduler.Scheduler = scheduler.Scheduler()
        if failing_target == "take_frame_stats":
            with mock.patch.object(ddup, "take_frame_stats", side_effect=RuntimeError("boom")):
                s.flush()
                s.flush()
        else:
            with (
                mock.patch.object(ddup, "take_frame_stats", return_value={"collectors": {}, "memalloc_walk_ns": 0}),
                mock.patch.object(scheduler, "_report_frame_stats", side_effect=RuntimeError("boom")),
            ):
                s.flush()
                s.flush()

        with (
            mock.patch.object(ddup, "take_frame_stats", return_value={"collectors": {}, "memalloc_walk_ns": 0}),
            mock.patch.object(scheduler, "_report_frame_stats") as report,
        ):
            s.flush()

    assert upload.call_count == 3
    assert report.call_count == 1
    debug_records: list[tuple[str, int, str]] = [
        record
        for record in caplog.record_tuples
        if record == ("ddtrace.profiling.scheduler", logging.DEBUG, "[profiling] Failed to report frame stats")
    ]
    assert len(debug_records) == 2


def test_rollback_start_stops_started_worker() -> None:
    s = scheduler.Scheduler()
    s.start()
    worker = s._worker
    assert worker is not None

    s._rollback_start()
    s.join()

    assert s.status == service.ServiceStatus.STOPPED
    assert s._worker is worker


def test_rollback_start_without_worker() -> None:
    s = scheduler.Scheduler()

    s._rollback_start()
    s.join()

    assert s.status == service.ServiceStatus.STOPPED


def test_flush_passes_upload_stats_to_telemetry() -> None:
    """upload() returns the stats JSON which flush passes to emit_profiler_telemetry."""

    def fake_upload(*a, **kw):
        return '{"sample_count": 1}'

    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", fake_upload),
        mock.patch("ddtrace.profiling.telemetry.emit_profiler_telemetry") as mock_emit,
    ):
        s.flush()

    mock_emit.assert_called_once()
    assert mock_emit.call_args.kwargs["stats_json"] == '{"sample_count": 1}'


def test_flush_emits_telemetry_even_on_upload_failure() -> None:
    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", side_effect=RuntimeError("boom")),
        mock.patch("ddtrace.profiling.telemetry.emit_profiler_telemetry") as mock_emit,
    ):
        s.flush()

    mock_emit.assert_called_once()
    # Flush wall time should be positive.
    assert mock_emit.call_args.kwargs["flush_wall_time_ns"] > 0


def test_flush_survives_telemetry_failure() -> None:
    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", return_value="{}"),
        mock.patch(
            "ddtrace.profiling.telemetry.emit_profiler_telemetry",
            side_effect=RuntimeError("telemetry broke"),
        ),
    ):
        # Must not raise — telemetry failures are swallowed.
        s.flush()
