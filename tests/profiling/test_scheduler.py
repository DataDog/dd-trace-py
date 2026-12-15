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


_NS = TELEMETRY_NAMESPACE.PROFILER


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

    def flaky_upload(*args: t.Any, **kwargs: t.Any) -> tuple[str, t.Optional[str]]:
        attempts.append(None)
        if len(attempts) == 1:
            raise RuntimeError("transient export failure")
        if len(attempts) >= 3:
            exported_again.set()
        return "", None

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
        ("ddtrace.profiling.scheduler", logging.ERROR, "[profiling] Scheduler before_flush hook failed")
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


def test_flush_skips_telemetry_when_disabled() -> None:
    """Signal-driven flushes must not write telemetry (upload still runs)."""
    with (
        mock.patch.object(ddup, "upload", return_value=("{}", None)) as upload,
        mock.patch("ddtrace.profiling.telemetry.emit_profiler_telemetry") as emit,
    ):
        scheduler.Scheduler().flush(emit_telemetry=False)

    upload.assert_called_once()
    emit.assert_not_called()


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
        return '{"sample_count": 1}', None

    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", fake_upload),
        mock.patch("ddtrace.profiling.telemetry.emit_profiler_telemetry") as mock_emit,
    ):
        s.flush()

    mock_emit.assert_called_once()
    assert mock_emit.call_args.kwargs["stats_json"] == '{"sample_count": 1}'
    assert mock_emit.call_args.kwargs["upload_failure_reason"] is None


def test_flush_reports_upload_failure_to_telemetry() -> None:
    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", return_value=("{}", "export")),
        mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw,
    ):
        s.flush()

    assert mock.call(_NS, "upload_failed", 1, (("reason", "export"),)) in mock_tw.add_count_metric.call_args_list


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
    # upload() raises before the native upload, so no profile was dropped.
    assert mock_emit.call_args.kwargs["upload_failure_reason"] is None


def test_flush_survives_telemetry_failure() -> None:
    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", return_value=("{}", None)),
        mock.patch(
            "ddtrace.profiling.telemetry.emit_profiler_telemetry",
            side_effect=RuntimeError("telemetry broke"),
        ),
    ):
        # Must not raise — telemetry failures are swallowed.
        s.flush()


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_flush_without_telemetry_does_not_report_failed_upload() -> None:
    from typing import Any
    from typing import Optional
    from unittest import mock

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
    from ddtrace.profiling import scheduler

    failure_reasons = []
    real_upload = ddup.upload

    def recording_upload(*args: Any, **kwargs: Any) -> tuple[str, Optional[str]]:
        stats_json, failure_reason = real_upload(*args, **kwargs)
        failure_reasons.append(failure_reason)
        return stats_json, failure_reason

    ddup.config(service="test", tags={"key": "bad:"})  # libdatadog rejects a trailing ":"
    ddup.start()
    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "upload", recording_upload),
        mock.patch.object(telemetry_writer, "add_count_metric") as add_count_metric,
        mock.patch.object(telemetry_writer, "add_gauge_metric") as add_gauge_metric,
        mock.patch.object(telemetry_writer, "add_distribution_metric") as add_distribution_metric,
    ):
        # Signal-driven flushes skip telemetry, which could deadlock on the telemetry writer's lock.
        s.flush(emit_telemetry=False)
        assert failure_reasons == ["build"]
        assert add_count_metric.mock_calls == add_gauge_metric.mock_calls == add_distribution_metric.mock_calls == []

        s.flush()
    assert failure_reasons == ["build", "build"]
    upload_failed = mock.call(TELEMETRY_NAMESPACE.PROFILER, "upload_failed", 1, (("reason", "build"),))
    assert add_count_metric.call_args_list.count(upload_failed) == 1, add_count_metric.call_args_list
