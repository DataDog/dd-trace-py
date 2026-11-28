import pytest


MICROVM_TELEMETRY_ENV = {
    "AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12",
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true",
}


@pytest.mark.subprocess(env=MICROVM_TELEMETRY_ENV, err=None)
def test_writer_built_while_telemetry_refreshes_follows_the_rebuilt_worker():
    """An app thread can build a trace writer while /run rebuilds the telemetry worker.

    The refresh can replace the worker after the writer was handed the old one and notify before the
    writer subscribes, so the subscription has to catch up.
    """
    import threading
    from unittest import mock

    from ddtrace.internal import _runtime_id
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.writer import NativeWriter

    assert telemetry_writer.enable()
    old_worker = telemetry_writer._worker
    assert old_worker is not None

    handed_out = threading.Event()
    resume_build = threading.Event()
    hand_out = telemetry_writer._get_shared_worker

    def slow_handout():
        worker = hand_out()
        handed_out.set()
        assert resume_build.wait(5)
        return worker

    pointed_at = []
    follow = NativeWriter._on_telemetry_worker_changed

    def record(self, worker, *args, **kwargs):
        pointed_at.append((self, worker))
        return follow(self, worker, *args, **kwargs)

    writers = []
    with (
        mock.patch.object(telemetry_writer, "_get_shared_worker", side_effect=slow_handout),
        mock.patch.object(NativeWriter, "_on_telemetry_worker_changed", record),
    ):
        build = threading.Thread(target=lambda: writers.append(NativeWriter("http://dne:1234")))
        build.start()
        try:
            assert handed_out.wait(5)
            _runtime_id._refresh_runtime_id()
            telemetry_writer._refresh_runtime_identity(_runtime_id.get_runtime_id())
            new_worker = telemetry_writer._worker
            assert new_worker is not None and new_worker is not old_worker
        finally:
            resume_build.set()
            build.join(5)

    assert writers
    followed = [worker for target, worker in pointed_at if target is writers[0]]
    assert followed and followed[-1] is new_worker, (followed, pointed_at, writers)
    writers[0].shutdown_exporter()


@pytest.mark.subprocess(env=MICROVM_TELEMETRY_ENV, err=None)
def test_run_does_not_wait_for_an_app_thread_send_that_straddles_ready():
    """/ready joins ddtrace threads, not an app thread already inside send(). /run must not wait for it."""
    import threading
    import time
    from unittest import mock

    from ddtrace.internal import runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.writer import NativeWriter
    from ddtrace.trace import Span

    assert telemetry_writer.enable()
    writer = NativeWriter("http://dne:1234")
    writer._clients[0].encoder.put([Span("in-flight")])
    send_started = threading.Event()
    release_send = threading.Event()

    def stuck_send(_payload):
        send_started.set()
        assert release_send.wait(10)
        return "{}"

    real_exporter = writer._exporter
    writer._exporter = mock.Mock(send=mock.Mock(side_effect=stuck_send))
    app_flush = threading.Thread(target=writer.flush_queue)
    run = threading.Thread(target=runtime.maybe_refresh_identity, args=(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH))
    try:
        app_flush.start()
        assert send_started.wait(5)
        lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)

        started = time.monotonic()
        run.start()
        run.join(3)
        assert not run.is_alive(), "/run waited for the send in flight"
        assert time.monotonic() - started < 3
    finally:
        release_send.set()
        app_flush.join(5)
        run.join(5)
        real_exporter.drop()


@pytest.mark.subprocess(env=MICROVM_TELEMETRY_ENV, err=None)
def test_writer_handed_the_old_worker_before_telemetry_refreshes_follows_the_rebuilt_worker():
    """Refresh callbacks run in no fixed order, so the tracer can rebuild its writer first."""
    from unittest import mock

    from ddtrace.internal import _runtime_id
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.writer import NativeWriter

    assert telemetry_writer.enable()
    old_worker = telemetry_writer._worker
    _runtime_id._refresh_runtime_id()

    pointed_at = []
    follow = NativeWriter._on_telemetry_worker_changed

    def record(self, worker, *args, **kwargs):
        pointed_at.append((self, worker))
        return follow(self, worker, *args, **kwargs)

    with mock.patch.object(NativeWriter, "_on_telemetry_worker_changed", record):
        writer = NativeWriter("http://dne:1234")
        assert telemetry_writer._worker is old_worker, "the writer was handed the old worker"
        telemetry_writer._refresh_runtime_identity(_runtime_id.get_runtime_id())

    new_worker = telemetry_writer._worker
    assert new_worker is not None and new_worker is not old_worker
    followed = [worker for target, worker in pointed_at if target is writer]
    assert followed and followed[-1] is new_worker, followed
    writer.shutdown_exporter()
