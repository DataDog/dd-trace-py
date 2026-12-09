import errno
import subprocess
import sys
from threading import Event
from threading import Thread as StdThread
from time import sleep
from unittest import mock

import pytest

from ddtrace.internal import threads


def test_thread_runs_target_exactly_once():
    calls = []

    t = threads.Thread(target=lambda: calls.append(1), name="test-thread-once")
    t.start()
    t.join()

    assert calls == [1]

    # No periodic re-invocation after the one-shot run completes.
    sleep(0.05)
    assert calls == [1]


def test_thread_autorestart_is_false():
    assert threads.Thread.__autorestart__ is False
    assert threads.PeriodicThread.__autorestart__ is True


def test_thread_stops_after_target_raises():
    calls = []

    def target():
        calls.append(1)
        raise ValueError("boom")

    t = threads.Thread(target=target, name="test-thread-raises")
    t.start()
    t.join()

    assert calls == [1]

    # The exception path still terminates the thread for good; no retry.
    sleep(0.05)
    assert calls == [1]


def test_thread_before_fork_joins_and_child_does_not_restart():
    started = Event()
    release = Event()
    calls = []

    def target():
        started.set()
        release.wait(timeout=5)
        calls.append(1)

    t = threads.Thread(target=target, name="test-thread-before-fork-child")
    t.start()
    assert started.wait(timeout=5), "thread did not start in time"

    releaser = StdThread(target=lambda: (sleep(0.05), release.set()))
    releaser.start()
    try:
        # _before_fork() must block until the one-shot target has completed.
        threads._before_fork()
        assert calls == [1]

        # The child must not restart a one-shot thread.
        threads._after_fork_child()
        sleep(0.05)
        assert calls == [1]
    finally:
        releaser.join(timeout=5)
        threads._threads_to_restart_after_fork.clear()
        threads._forking = False


def test_thread_before_fork_joins_and_parent_does_not_restart():
    started = Event()
    release = Event()
    calls = []

    def target():
        started.set()
        release.wait(timeout=5)
        calls.append(1)

    t = threads.Thread(target=target, name="test-thread-before-fork-parent")
    t.start()
    assert started.wait(timeout=5), "thread did not start in time"

    releaser = StdThread(target=lambda: (sleep(0.05), release.set()))
    releaser.start()
    try:
        threads._before_fork()
        assert calls == [1]

        # The parent schedules a ThreadRestartTimer since there is a pending
        # restart entry, but Thread instances must be explicitly skipped.
        threads._after_fork_parent()

        # Wait comfortably past the timer's 100ms interval.
        sleep(0.3)
        assert calls == [1]
    finally:
        releaser.join(timeout=5)
        threads.ThreadRestartTimer.clear()
        threads._threads_to_restart_after_fork.clear()
        threads._forking = False


@pytest.mark.subprocess()
def test_thread_stopped_right_after_start_still_runs_target():
    # A stop landing between start() and the first call used to skip the target,
    # and the parent's restart logic, which assumes one-shot threads have run,
    # never ran it. The worker could only lose that race if the OS descheduled it
    # after it released the GIL, so pin the process to one CPU and keep it busy
    # with threads that burn CPU without the GIL.
    import hashlib
    import os
    from threading import Event
    from threading import Thread as StdThread

    from ddtrace.internal import threads

    if hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, {next(iter(os.sched_getaffinity(0)))})

    done = Event()
    data = b"x" * (1 << 20)

    def burn():
        while not done.is_set():
            hashlib.sha256(data).digest()

    burners = [StdThread(target=burn, daemon=True) for _ in range(4)]
    for b in burners:
        b.start()

    missed = 0
    try:
        for _ in range(2000):
            calls = []
            t = threads.Thread(target=lambda: calls.append(1), name="test-thread-stop-after-start")
            t.start()
            t._before_fork()
            t.join()
            missed += not calls
    finally:
        done.set()
        for b in burners:
            b.join()

    assert missed == 0, missed


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="relies on glibc thread-local destructor order")
@pytest.mark.subprocess(timeout=30)
def test_before_fork_waits_for_threads_to_exit_at_os_level():
    """Regression: the fork hooks must wait until stopped threads have exited at the OS level.

    join() returns once a thread is done with Python, while its OS thread can still be running
    thread-local destructors. Some take process-wide locks (OpenSSL 3 does), which a fork in
    that window leaves locked forever in the child. Each thread here keeps two thread-local
    values whose destructors glibc runs in key order at OS exit: usleep(500 ms), then close()
    of a pipe's write end. The read end is at EOF once the OS thread is done.
    """
    import ctypes
    import os
    import threading

    from ddtrace.internal import threads

    libc = ctypes.CDLL(None, use_errno=True)
    sleep_key = ctypes.c_uint()
    close_key = ctypes.c_uint()
    assert libc.pthread_key_create(ctypes.byref(sleep_key), ctypes.cast(libc.usleep, ctypes.c_void_p)) == 0
    assert libc.pthread_key_create(ctypes.byref(close_key), ctypes.cast(libc.close, ctypes.c_void_p)) == 0

    def slow_exit_target(write_fd, ran):
        def target():
            if not ran.is_set():
                libc.pthread_setspecific(sleep_key.value, ctypes.c_void_p(500_000))
                libc.pthread_setspecific(close_key.value, ctypes.c_void_p(write_fd))
                ran.set()

        return target

    def exited(read_fd):
        try:
            return os.read(read_fd, 1) == b""
        except BlockingIOError:
            return False

    def slow_exit_pipe():
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        return read_fd, write_fd, threading.Event()

    # A thread that is running at the fork, and one that stopped on its own before it.
    periodic_read, periodic_write, periodic_ran = slow_exit_pipe()
    one_shot_read, one_shot_write, one_shot_ran = slow_exit_pipe()
    periodic = threads.PeriodicThread(
        0.01, slow_exit_target(periodic_write, periodic_ran), name="test-slow-exit-periodic", no_wait_at_start=True
    )
    one_shot = threads.Thread(target=slow_exit_target(one_shot_write, one_shot_ran), name="test-slow-exit-one-shot")
    periodic.start()
    one_shot.start()
    one_shot.join()
    assert periodic_ran.wait(timeout=5) and one_shot_ran.is_set()
    assert not exited(one_shot_read), "the one-shot thread exited before the fork hooks ran"

    try:
        threads._before_fork()
        assert exited(periodic_read), "the periodic thread was still exiting after the before-fork hook"
        assert exited(one_shot_read), "the one-shot thread was still exiting after the before-fork hook"
    finally:
        threads._after_fork_parent()
        periodic.shut_down()
        periodic.join()


def test_thread_queued_start_during_fork_does_not_run_in_child():
    calls = []

    t = threads.Thread(target=lambda: calls.append(1), name="test-thread-queued-child")

    original_forking = threads._forking
    threads._forking = True
    try:
        t.start()
        assert calls == []

        threads._forking = False
        threads._after_fork_child()
        sleep(0.05)
        assert calls == []
    finally:
        threads._forking = original_forking
        threads._threads_to_start_after_fork.clear()


def test_thread_queued_start_during_fork_runs_once_in_parent():
    calls = []

    t = threads.Thread(target=lambda: calls.append(1), name="test-thread-queued-parent")

    original_forking = threads._forking
    threads._forking = True
    try:
        t.start()
        assert calls == []

        threads._forking = False
        threads._after_fork_parent()

        for _ in range(50):
            if calls:
                break
            sleep(0.05)

        assert calls == [1]
        sleep(0.05)
        assert calls == [1]
    finally:
        threads._forking = original_forking
        threads.ThreadRestartTimer.clear()
        threads._threads_to_start_after_fork.clear()


def test_periodic_thread_cancel_if_not_started():
    t = threads.PeriodicThread(60.0, lambda: None, name="test-periodic-cancel")
    assert t.cancel_if_not_started() is True

    t.start()
    try:
        assert t.cancel_if_not_started() is False
    finally:
        t.stop()
        t.join()


def test_periodic_thread_cancel_if_not_started_drops_start_queued_during_fork():
    calls = []

    t = threads.PeriodicThread(0.01, lambda: calls.append(1), name="test-periodic-cancel-queued")

    original_forking = threads._forking
    threads._forking = True
    try:
        t.start()
        assert t.cancel_if_not_started() is True
        assert all(start.__self__ is not t for start in threads._threads_to_start_after_fork)

        threads._forking = False
        threads._after_fork_parent()
        sleep(0.3)

        assert calls == []
        assert t.is_started() is False
    finally:
        threads._forking = original_forking
        threads.ThreadRestartTimer.clear()
        threads._threads_to_start_after_fork.clear()


@pytest.mark.subprocess(env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true"))
def test_thread_identity_follows_the_application_threading_module():
    """Thread identities come from the copy of threading the application imports.

    With module cloning, only that copy knows the threads the application
    starts, e.g. their names. Before the application imports it, the identities
    come from the copy ddtrace was loaded with, without importing threading.
    """
    import sys

    import ddtrace.auto  # noqa:F401
    from ddtrace.internal import threads

    assert threads.is_main_thread()
    assert "threading" not in sys.modules

    import threading

    names = []
    worker = threading.Thread(target=lambda: names.append(threads.current_thread().name), name="app-worker")
    worker.start()
    worker.join()

    assert names == ["app-worker"]
    assert threads.current_thread() is threading.current_thread()
    assert threads.is_main_thread()


@pytest.mark.subprocess(env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true"))
def test_main_thread_is_the_one_that_loaded_ddtrace():
    """The application's copy of threading, if first imported off the main
    thread, takes that thread as the main one on Python < 3.13. That must not
    stop ddtrace from recognising the actual main thread, e.g. to install signal
    handlers.
    """
    import _thread
    import sys

    import ddtrace.auto  # noqa:F401
    from ddtrace.internal import threads

    assert "threading" not in sys.modules

    imported = _thread.allocate_lock()
    imported.acquire()
    is_main = []

    def import_threading():
        import threading  # noqa:F401

        is_main.append(threads.is_main_thread())
        imported.release()

    _thread.start_new_thread(import_threading, ())
    imported.acquire()

    assert is_main == [False]
    assert threads.is_main_thread()


@pytest.mark.subprocess(env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true"))
def test_local_and_event_follow_gevent_patching():
    """Thread-local storage and events come from the application's copy of
    threading as patched by gevent, so they are greenlet-local and cooperative.
    The originals still refer to OS threads.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import gevent
    import gevent.event
    import gevent.local

    from ddtrace.internal import threads

    assert isinstance(threads.local(), gevent.local.local)
    assert not isinstance(threads.original_local(), gevent.local.local)

    storage = threads.local()

    def set_and_get(value):
        storage.value = value
        gevent.sleep(0)
        return storage.value

    greenlets = [gevent.spawn(set_and_get, i) for i in range(2)]
    gevent.joinall(greenlets)
    assert [g.value for g in greenlets] == [0, 1]

    # A wait on the event yields to other greenlets instead of blocking the hub.
    event = threads.Event()
    setter = gevent.spawn(event.set)
    assert event.wait(timeout=5)
    setter.join()


def test_restart_failures_are_logged_after_releasing_forking_lock(monkeypatch):
    """A log handler can wait for a lock whose holder waits for _forking_lock, so log restart errors after it."""

    class FailingPeriodicThread:
        name = "failing-restart"

        def _after_fork(self, force):
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

    class FailingQueuedThread:
        name = "failing-start"
        __autorestart__ = True

        def start(self):
            raise OSError(errno.ENOMEM, "Cannot allocate memory")

    logged = []
    monkeypatch.setattr(threads.ThreadRestartTimer, "_timestamp", 0)
    threads._threads_to_restart_after_fork.add(FailingPeriodicThread())
    threads._threads_to_start_after_fork.append(FailingQueuedThread().start)
    try:
        with mock.patch.object(
            threads.log,
            "error",
            side_effect=lambda msg, name, error: logged.append((msg, name, threads._forking_lock.locked())),
        ):
            threads.ThreadRestartTimer(force_restart=True)._restart_threads()
    finally:
        threads._threads_to_restart_after_fork.clear()
        threads._threads_to_start_after_fork.clear()

    assert logged == [
        ("failed to restart periodic thread %s after fork: %s", "failing-restart", False),
        ("failed to start periodic thread %s: %s", "failing-start", False),
    ]


# Loads the _threads binary under a bare name (as ddtrace-native will, with another package prefix)
# in a fresh interpreter that never imports ddtrace, then runs a periodic thread from it.
_RELOCATED_THREADS = """
import importlib.util
import sys
import threading

spec = importlib.util.spec_from_file_location("_threads", sys.argv[1])
_threads = importlib.util.module_from_spec(spec)
sys.modules["_threads"] = _threads
spec.loader.exec_module(_threads)

assert _threads.PeriodicThread.__module__ == "_threads", _threads.PeriodicThread.__module__

ran = threading.Event()
def target():
    ran.set()
    return _threads.PERIODIC_STOP

thread = _threads.PeriodicThread(0.01, target, name="relocated")
thread.start()
assert ran.wait(5)
thread.join(5)
assert not _threads.periodic_threads

leaked = sorted(m for m in sys.modules if m.split(".")[0] == "ddtrace")
assert not leaked, leaked
"""


def test_native_threads_work_relocated_without_ddtrace():
    from ddtrace.internal.native import _threads

    result = subprocess.run(
        [sys.executable, "-I", "-c", _RELOCATED_THREADS, _threads.__file__],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_native_periodic_thread_type_is_named_after_its_module():
    from ddtrace.internal.native import _threads

    assert _threads.PeriodicThread.__module__ == "ddtrace.internal.native._threads"
    assert _threads.PeriodicThread.__qualname__ == "PeriodicThread"


@pytest.mark.subprocess(ddtrace_run=True, env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="1"), err=None)
def test_threads_follow_the_application_copy_of_threading():
    # Module cloning gives the application a copy of threading distinct from ddtrace's.
    # ddtrace.internal.threads no longer registers its import hook at import time, to
    # avoid installing the module watchdog in processes that never run the bootstrap;
    # the bootstrap registers it when it enables cloning, so the helpers must keep
    # following the application's copy.
    import threading

    import ddtrace.internal.threads

    assert threading is not ddtrace.internal.threads._threading
    assert ddtrace.internal.threads._app_threading is threading
    assert ddtrace.internal.threads.current_thread() is threading.current_thread()
