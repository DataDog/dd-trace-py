import gc
import os
from unittest import mock

import pytest

from ddtrace.internal.runtime.constants import CPU_TIME_USER
from ddtrace.internal.runtime.constants import GC_COLLECTIONS_GEN0
from ddtrace.internal.runtime.constants import GC_COLLECTIONS_GEN1
from ddtrace.internal.runtime.constants import GC_COLLECTIONS_GEN2
from ddtrace.internal.runtime.constants import GC_PAUSE_MAX
from ddtrace.internal.runtime.constants import GC_PAUSE_TIME
from ddtrace.internal.runtime.constants import GC_RUNTIME_METRICS
from ddtrace.internal.runtime.metric_collectors import GCRuntimeMetricCollector
from ddtrace.internal.runtime.metric_collectors import NativeProcessMetricCollector


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:test", "DD_RUNTIME_METRICS_RUNTIME_ID_ENABLED": "true"}


def test_native_process_reset_discards_pre_refresh_interval():
    with mock.patch("ddtrace.internal.native.process_metrics", return_value=(0, 0, 0, 0, 1, 0)):
        collector = NativeProcessMetricCollector()
    native = collector.modules["ddtrace.internal.native"]

    # 10s of user CPU time accrue before the refresh and are never flushed.
    with mock.patch.object(native, "process_metrics", return_value=(0, 10_000_000_000, 0, 0, 1, 0)):
        collector.reset()

    with (
        mock.patch.object(native, "process_metrics", return_value=(0, 11_000_000_000, 0, 0, 1, 0)),
        mock.patch(
            "ddtrace.internal.runtime.metric_collectors.time.monotonic",
            return_value=collector._last_wall_time + 1,
        ),
    ):
        metrics = dict(collector.collect_fn(None))

    assert metrics[CPU_TIME_USER] == pytest.approx(1.0)


def test_native_process_reset_on_disabled_collector_does_not_raise():
    with mock.patch("ddtrace.internal.native.process_metrics", side_effect=OSError("boom")):
        collector = NativeProcessMetricCollector()
        assert not collector.enabled
        collector.reset()


def _gc_metrics(collector):
    raw = collector.collect(GC_RUNTIME_METRICS)
    assert raw is not None
    return {name: int(value) for name, value in raw}


def test_gc_reset_discards_pre_refresh_pause_and_collections():
    collector = GCRuntimeMetricCollector()
    try:
        collector.collect(GC_RUNTIME_METRICS)
        gc.collect()
        collector.reset()
        metrics = _gc_metrics(collector)
    finally:
        collector.stop()

    assert metrics[GC_PAUSE_TIME] == 0
    assert metrics[GC_PAUSE_MAX] == 0
    assert metrics[GC_COLLECTIONS_GEN0] == metrics[GC_COLLECTIONS_GEN1] == metrics[GC_COLLECTIONS_GEN2] == 0


def test_gc_collection_during_reset_is_never_a_pause_without_collections():
    collector = GCRuntimeMetricCollector()
    try:
        monitor = collector._monitor
        assert monitor is not None
        collector.collect(GC_RUNTIME_METRICS)
        clear_pause_window = monitor.reset

        def clear_pause_window_then_collect():
            clear_pause_window()
            gc.collect()

        with mock.patch.object(monitor, "reset", side_effect=clear_pause_window_then_collect):
            collector.reset()
        metrics = _gc_metrics(collector)
    finally:
        collector.stop()

    assert metrics[GC_PAUSE_TIME] > 0
    assert metrics[GC_COLLECTIONS_GEN0] + metrics[GC_COLLECTIONS_GEN1] + metrics[GC_COLLECTIONS_GEN2] > 0


def test_gc_reset_on_disabled_collector_does_not_raise():
    with mock.patch(
        "ddtrace.internal.runtime.metric_collectors._read_gc_collections", side_effect=RuntimeError("boom")
    ):
        collector = GCRuntimeMetricCollector()
        assert not collector.enabled
        collector.reset()


@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_run_refresh_resets_collectors_before_the_next_flush():
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    worker = RuntimeWorker()
    try:
        calls = []
        with (
            mock.patch.object(worker._runtime_metrics, "reset", side_effect=lambda: calls.append("reset")),
            mock.patch.object(worker, "_flush_unlocked", side_effect=lambda _metrics: calls.append("flush")),
        ):
            lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
            worker.flush()
            runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
            worker.flush()

        assert calls == ["reset", "flush"]
        assert worker._collectors_runtime_id == runtime.get_runtime_id()
        assert f"runtime-id:{runtime.get_runtime_id()}" in worker._platform_tags
    finally:
        worker._runtime_metrics.stop()
        runtime.remove_runtime_identity_refresh(worker._reset_collectors)


@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_flush_resets_and_skips_after_a_failed_refresh_reset():
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker

    worker = RuntimeWorker()
    try:
        old_runtime_id = runtime.get_runtime_id()
        with (
            mock.patch.object(worker._runtime_metrics, "reset", side_effect=RuntimeError("boom")),
            mock.patch.object(worker, "_flush_unlocked") as flush_unlocked,
        ):
            runtime.refresh_identity()
            worker.flush()
        flush_unlocked.assert_not_called()
        assert worker._collectors_runtime_id == old_runtime_id

        calls = []
        with (
            mock.patch.object(worker._runtime_metrics, "reset", side_effect=lambda: calls.append("reset")),
            mock.patch.object(worker, "_flush_unlocked", side_effect=lambda _metrics: calls.append("flush")),
        ):
            worker.flush()
            worker.flush()

        assert calls == ["reset", "flush"], "the resetting flush sends nothing"
        assert worker._collectors_runtime_id == runtime.get_runtime_id()
    finally:
        worker._runtime_metrics.stop()
        runtime.remove_runtime_identity_refresh(worker._reset_collectors)


@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_first_flush_resets_after_a_refresh_during_construction():
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime import runtime_metrics

    real_runtime_metrics = runtime_metrics.RuntimeMetrics

    def seed_then_refresh():
        collectors = real_runtime_metrics()
        runtime.refresh_identity()
        return collectors

    with mock.patch.object(runtime_metrics, "RuntimeMetrics", side_effect=seed_then_refresh):
        worker = runtime_metrics.RuntimeWorker()
    try:
        calls = []
        with (
            mock.patch.object(worker._runtime_metrics, "reset", side_effect=lambda: calls.append("reset")),
            mock.patch.object(worker, "_flush_unlocked", side_effect=lambda _metrics: calls.append("flush")),
        ):
            worker.flush()

        assert calls == ["reset"]
        assert worker._collectors_runtime_id == runtime.get_runtime_id()
    finally:
        worker._runtime_metrics.stop()
        runtime.remove_runtime_identity_refresh(worker._reset_collectors)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork()")
@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_forked_child_resets_in_its_fork_hook_and_keeps_its_first_flush():
    import os
    import traceback
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker

    worker = RuntimeWorker()
    try:
        parent_runtime_id = runtime.get_runtime_id()
        with mock.patch.object(worker._runtime_metrics, "reset") as reset:
            pid = os.fork()
            if pid == 0:
                try:
                    reset.assert_called_once_with()
                    assert worker._collectors_runtime_id == runtime.get_runtime_id() != parent_runtime_id
                    with mock.patch.object(worker, "_flush_unlocked") as flush_unlocked:
                        worker.flush()
                    reset.assert_called_once_with()
                    flush_unlocked.assert_called_once()
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)

        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        reset.assert_not_called()
        assert worker._collectors_runtime_id == parent_runtime_id
    finally:
        worker._runtime_metrics.stop()
        runtime.remove_runtime_identity_refresh(worker._reset_collectors)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork()")
@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_failed_fork_reset_leaves_the_reset_to_the_childs_first_flush():
    import os
    import traceback
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker

    worker = RuntimeWorker()
    try:
        parent_runtime_id = runtime.get_runtime_id()
        with mock.patch.object(worker._runtime_metrics, "reset", side_effect=RuntimeError("boom")):
            pid = os.fork()
            if pid == 0:
                try:
                    assert worker._collectors_runtime_id == parent_runtime_id
                    calls = []
                    with (
                        mock.patch.object(worker._runtime_metrics, "reset", side_effect=lambda: calls.append("reset")),
                        mock.patch.object(
                            worker, "_flush_unlocked", side_effect=lambda _metrics: calls.append("flush")
                        ),
                    ):
                        worker.flush()
                        worker.flush()
                    assert calls == ["reset", "flush"]
                    assert worker._collectors_runtime_id == runtime.get_runtime_id()
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)

        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
    finally:
        worker._runtime_metrics.stop()
        runtime.remove_runtime_identity_refresh(worker._reset_collectors)


@pytest.mark.subprocess(env={"DD_RUNTIME_METRICS_RUNTIME_ID_ENABLED": "true"}, err=None)
def test_non_microvm_refresh_and_flush_leave_collectors_alone():
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker

    worker = RuntimeWorker()
    try:
        assert not worker._identity_refresh_enabled
        with (
            mock.patch.object(worker._runtime_metrics, "reset") as reset,
            mock.patch.object(worker, "_flush_unlocked") as flush_unlocked,
        ):
            runtime.refresh_identity()
            worker.flush()
        reset.assert_not_called()
        flush_unlocked.assert_called_once_with(worker._runtime_metrics)
    finally:
        worker._runtime_metrics.stop()


@pytest.mark.subprocess(
    env={"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:test", "DD_RUNTIME_METRICS_RUNTIME_ID_ENABLED": "false"},
    err=None,
)
def test_microvm_without_runtime_id_tag_reseeds_collectors_and_keeps_platform_tags():
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker

    worker = RuntimeWorker()
    try:
        assert worker._identity_refresh_enabled
        with (
            mock.patch.object(worker._runtime_metrics, "reset") as reset,
            mock.patch.object(worker, "_flush_unlocked") as flush_unlocked,
            mock.patch.object(worker, "_collect_platform_tags") as collect_platform_tags,
        ):
            runtime.refresh_identity()
            worker.flush()
        reset.assert_called_once_with()
        collect_platform_tags.assert_not_called()
        flush_unlocked.assert_called_once_with(worker._runtime_metrics)
    finally:
        worker._runtime_metrics.stop()


@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_disable_unregisters_the_refresh_and_fork_hooks():
    from unittest import mock

    from ddtrace.internal import forksafe
    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker

    RuntimeWorker.enable()
    worker = RuntimeWorker._instance
    assert worker is not None
    RuntimeWorker.disable()

    with mock.patch.object(worker._runtime_metrics, "reset") as reset:
        runtime.refresh_identity()
    reset.assert_not_called()
    assert worker._on_fork not in forksafe._registry


@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_ready_waits_for_an_in_flight_payload_so_run_cannot_retag_it():
    """The /ready pause joins the worker thread, so the ID cannot rotate under a payload being sent."""
    import threading
    import time

    from ddtrace.internal import runtime
    from ddtrace.internal.runtime.runtime_metrics import RuntimeWorker
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    payloads = []
    first_metric_sent = threading.Event()
    release_send = threading.Event()

    class RecordingDogStatsd:
        constant_tags = []

        def __enter__(self):
            payloads.append([])
            return self

        def __exit__(self, *_args):
            return None

    client = RecordingDogStatsd()

    def send_metric(_key, _value):
        payloads[-1].append(next(tag for tag in client.constant_tags if tag.startswith("runtime-id:")))
        if not first_metric_sent.is_set():
            first_metric_sent.set()
            assert release_send.wait(10)

    worker = RuntimeWorker(interval=0.01)
    worker._dogstatsd_client = client
    worker.send_metric = send_metric
    old_tag = f"runtime-id:{runtime.get_runtime_id()}"
    ready = threading.Thread(
        target=lifecycle.maybe_pause_for_snapshot, args=(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    )
    run = threading.Thread(target=runtime.maybe_refresh_identity, args=(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH))
    worker.start()
    try:
        assert first_metric_sent.wait(5)
        ready.start()
        deadline = time.monotonic() + 5
        while not lifecycle.sends_paused() and time.monotonic() < deadline:
            time.sleep(0.01)
        run.start()
        time.sleep(0.3)
        assert ready.is_alive(), "/ready waits for the payload in flight"
        assert f"runtime-id:{runtime.get_runtime_id()}" == old_tag, "/run cannot rotate the ID under it"

        release_send.set()
        ready.join(5)
        run.join(5)
        assert not ready.is_alive() and not run.is_alive()
        new_tag = f"runtime-id:{runtime.get_runtime_id()}"
        assert new_tag != old_tag

        deadline = time.monotonic() + 5
        while not (len(payloads) > 1 and payloads[-1]) and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        release_send.set()
        worker.stop()
        worker.join(5)

    in_flight, *later = [payload for payload in payloads if payload]
    assert set(in_flight) == {old_tag}
    assert later, "the worker resumes after /run"
    assert all(set(payload) == {new_tag} for payload in later), later
