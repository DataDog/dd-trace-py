import pytest


@pytest.mark.subprocess(parametrize={"TEARDOWN": ["disable", "app_shutdown"]}, err=None)
def test_microvm_teardown_does_not_deadlock_with_a_failing_post_fork_restart():
    """Teardown stops the dependency collector, which waits for threads._forking_lock, under the telemetry lock.

    A failing thread restart holds _forking_lock, and its error log reaches add_log(). Runs in a subprocess: a
    deadlock leaves a thread holding the process-global _forking_lock.
    """
    import errno
    import os
    import sys
    import threading
    from unittest import mock

    from ddtrace.internal import threads
    from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL
    from tests.telemetry.test_writer import _microvm_refresh_writer

    writer = _microvm_refresh_writer([mock.Mock()])
    restart_holds_fork_lock, inject_error, collector_stopping = threading.Event(), threading.Event(), threading.Event()

    class FailingPeriodicThread:
        name = "failing-restart"

        def _after_fork(self, force):
            restart_holds_fork_lock.set()
            assert inject_error.wait(5)
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

    class Collector:
        def stop(self):
            collector_stopping.set()
            # Like PeriodicService.stop() -> cancel_if_not_started().
            with threads._forking_lock:
                pass

    def forward_error(msg, *args):
        writer.add_log(TELEMETRY_LOG_LEVEL.ERROR, msg % args)

    threads.ThreadRestartTimer._timestamp = 0
    with (
        mock.patch("ddtrace.internal.telemetry.writer._bind_metric_recorders"),
        mock.patch("ddtrace.internal.telemetry.writer._unbind_metric_recorders"),
        mock.patch.object(threads.log, "error", side_effect=forward_error) as log_error,
    ):
        writer.app_started()
        writer._deps_collector = Collector()
        threads._threads_to_restart_after_fork.add(FailingPeriodicThread())

        restart = threading.Thread(target=threads.ThreadRestartTimer(force_restart=True)._restart_threads, daemon=True)
        restart.start()
        assert restart_holds_fork_lock.wait(5)

        teardown = threading.Thread(target=getattr(writer, os.environ["TEARDOWN"]), daemon=True)
        teardown.start()
        assert collector_stopping.wait(5)

        inject_error.set()
        teardown.join(5)
        restart.join(5)
        if teardown.is_alive() or restart.is_alive():
            print("deadlock: teardown alive=%s, restart alive=%s" % (teardown.is_alive(), restart.is_alive()))
            sys.stdout.flush()
            os._exit(1)
        log_error.assert_called_once()

    assert writer._enabled is False
    assert writer._deps_collector is None
