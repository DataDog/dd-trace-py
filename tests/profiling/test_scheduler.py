import logging
import threading
import typing as t
from unittest import mock

import pytest

from ddtrace.internal import service
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.settings.profiling import config as profiling_config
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


def test_flush_collects_stats_before_upload() -> None:
    """Stats must be read before upload, since upload swaps and resets them."""
    call_order: list[str] = []

    def fake_collect():
        call_order.append("collect")
        return '{"sample_count": 1}'

    def fake_upload(*a, **kw):
        call_order.append("upload")

    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "collect_stats_json", fake_collect),
        mock.patch.object(ddup, "upload", fake_upload),
        mock.patch("ddtrace.profiling.telemetry.emit_profiler_telemetry") as mock_emit,
    ):
        s.flush()

    assert call_order == ["collect", "upload"]
    mock_emit.assert_called_once()
    # stats_json kwarg is the stats JSON collected before upload.
    assert mock_emit.call_args.kwargs["stats_json"] == '{"sample_count": 1}'


def test_flush_emits_telemetry_even_on_upload_failure() -> None:
    s = scheduler.Scheduler()
    with (
        mock.patch.object(ddup, "collect_stats_json", return_value='{"sample_count": 0}'),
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
        mock.patch.object(ddup, "collect_stats_json", return_value="{}"),
        mock.patch.object(ddup, "upload"),
        mock.patch(
            "ddtrace.profiling.telemetry.emit_profiler_telemetry",
            side_effect=RuntimeError("telemetry broke"),
        ),
    ):
        # Must not raise — telemetry failures are swallowed.
        s.flush()
