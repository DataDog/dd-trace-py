import ctypes
import gc
import os
import platform
from threading import Barrier
from threading import Event
from threading import RLock
from threading import Thread
from time import monotonic
from time import sleep
from unittest import mock
import weakref

import pytest

from ddtrace.internal import periodic
from ddtrace.internal import service
from ddtrace.internal import threads


def test_periodic():
    x = {"OK": False}

    thread_started = Event()
    thread_continue = Event()

    def _run_periodic():
        thread_started.set()
        x["OK"] = True
        thread_continue.wait()

    def _on_shutdown():
        x["DOWN"] = True

    t = periodic.PeriodicThread(0.001, _run_periodic, on_shutdown=_on_shutdown)
    t.start()
    thread_started.wait()
    thread_continue.set()
    t.stop()
    t.join()
    assert x["OK"]
    assert x["DOWN"]


def test_periodic_double_start():
    def _run_periodic():
        pass

    t = periodic.PeriodicThread(0.1, _run_periodic)
    t.start()
    with pytest.raises(RuntimeError):
        t.start()
    t.stop()
    t.join()


@pytest.mark.subprocess(timeout=10)
def test_periodic_thread_gilstate_reentry_during_thread_state_cleanup():
    """Thread and context-local destructors may re-enter PyGILState during worker teardown."""
    import contextvars
    import ctypes
    import threading

    from ddtrace.internal.native._threads import PERIODIC_STOP
    from ddtrace.internal.native._threads import PeriodicThread

    ensure = ctypes.pythonapi.PyGILState_Ensure
    ensure.argtypes = []
    ensure.restype = ctypes.c_int
    release = ctypes.pythonapi.PyGILState_Release
    release.argtypes = [ctypes.c_int]
    release.restype = None

    local = threading.local()
    context_value = contextvars.ContextVar("context_value")
    finalized = []

    class ReenterPyGILState:
        def __init__(self, kind):
            self.kind = kind

        def __del__(self):
            finalized.append(self.kind)
            state = ensure()
            release(state)

    def target():
        local.value = ReenterPyGILState("thread-local")
        context_value.set(ReenterPyGILState("context-local"))
        return PERIODIC_STOP

    thread = PeriodicThread(0.001, target, name="SignalUploader", no_wait_at_start=True)
    thread.start()
    thread.join()

    assert sorted(finalized) == ["context-local", "thread-local"]


def test_periodic_join_positional_timeout_is_honored():
    """Regression: PeriodicThread.join(timeout) passed positionally was ignored.

    The native PeriodicThread_join skipped argument parsing whenever kwargs was
    NULL — which is the normal case for positional calls — so the timeout was
    dropped and execution fell through to the Py_None infinite-wait branch.
    PeriodicService.join(timeout=...) forwards positionally to its worker, so
    every user of that wrapper was silently waiting forever instead of
    honoring the timeout. This test pins the positional form (and the kwarg
    form) to actually return within the requested timeout.
    """
    t = periodic.PeriodicThread(60.0, lambda: None)
    t.start()
    try:
        start = monotonic()
        t.join(0.1)  # positional
        elapsed_pos = monotonic() - start
        assert elapsed_pos < 1.0, "positional join(0.1) blocked for %.2fs — timeout was ignored" % elapsed_pos

        start = monotonic()
        t.join(timeout=0.1)  # keyword
        elapsed_kw = monotonic() - start
        assert elapsed_kw < 1.0, "keyword join(timeout=0.1) blocked for %.2fs — timeout was ignored" % elapsed_kw
    finally:
        t.stop()
        t.join()


@pytest.mark.skipif(platform.system() != "Linux", reason="requires Linux pthread id reuse behavior")
@pytest.mark.subprocess
def test_periodic_thread_dealloc_does_not_evict_reused_ident():
    """Regression: stale PeriodicThread dealloc must not evict a new worker.

    PeriodicThread objects are registered in ``periodic_threads`` by native
    thread id. Linux can quickly recycle a thread id after the old worker exits.
    The old Python PeriodicThread may then be deallocated while its stale
    ``ident`` still matches a new live worker. Dealloc must not blindly delete
    ``periodic_threads[ident]`` in that case.
    """
    import gc

    from ddtrace.internal.native._threads import periodic_threads
    from ddtrace.internal.periodic import PeriodicThread

    class Holder:
        """NativeWriter-like owner for a PeriodicThread."""

        def __init__(self, name):
            self.thread = PeriodicThread(60.0, self.work, name=name)
            self.thread.start()

        def work(self):
            pass

    holder = Holder("initial")
    saw_reused_ident = False

    try:
        for i in range(1000):
            old_holder = holder
            old_thread = old_holder.thread
            old_ident = old_thread.ident

            old_thread.stop()
            old_thread.join(timeout=1.0)

            holder = Holder("replacement-%d" % i)
            new_thread = holder.thread
            new_ident = new_thread.ident

            # Simulate NativeWriter-like owner teardown after replacement: drop
            # the old holder -> PeriodicThread edge while old_thread.ident is
            # still populated. On buggy builds, old_thread.tp_dealloc deletes
            # periodic_threads[old_ident] even when it now belongs to new_thread.
            old_holder.thread = None
            del old_thread
            gc.collect()

            if old_ident == new_ident:
                saw_reused_ident = True
                assert periodic_threads.get(new_ident) is new_thread
    finally:
        if holder.thread is not None:
            holder.thread.stop()
            holder.thread.join(timeout=1.0)

    if not saw_reused_ident:
        pytest.skip("thread id was not recycled during the stress loop")


def test_periodic_awake_after_stop_returns_not_hangs():
    """Regression: awake() after a completed stop() used to block forever.

    Once a worker has fully stopped, there is nothing left that can serve a
    new awake request. The native awake() path must therefore short-circuit
    instead of waiting forever for a completion signal that will never come.

    We deliberately make awake() a silent no-op (not a RuntimeError) so that
    a racy stop()/awake() interleaving never surfaces a timing-dependent
    exception to callers.
    """
    t = periodic.PeriodicThread(60.0, lambda: None)
    t.start()
    t.stop()
    t.join()  # fully drained

    # Must return promptly. Before the fix this hung forever.
    t.awake()


def _collect_until_cleared(ref, attempts=5):
    for _ in range(attempts):
        gc.collect()
        if ref() is None:
            return True
        sleep(0.01)
    return ref() is None


def test_periodic_thread_bound_method_cycle_is_collectible_before_start():
    class Owner:
        def __init__(self):
            self.thread = periodic.PeriodicThread(60.0, self.periodic)

        def periodic(self):
            pass

    owner = Owner()
    owner_ref = weakref.ref(owner)

    del owner

    assert _collect_until_cleared(owner_ref), "unstarted PeriodicThread bound-method cycle was not collected"


def test_periodic_thread_bound_method_cycle_is_collectible_after_join():
    class Owner:
        def __init__(self):
            self.thread = periodic.PeriodicThread(60.0, self.periodic)

        def periodic(self):
            pass

        def run_and_stop(self):
            self.thread.start()
            self.thread.stop()
            self.thread.join()

    owner = Owner()
    owner_ref = weakref.ref(owner)
    owner.run_and_stop()

    del owner

    assert _collect_until_cleared(owner_ref), "stopped PeriodicThread bound-method cycle was not collected"


def test_periodic_awake_does_not_deadlock_with_stop_from_callback():
    """Regression: stop() called from inside a periodic callback must not
    deadlock against a concurrent awake() holding the awake mutex.

    Timer._periodic uses the pattern:

        def _periodic(self):
            self.timeout()
            self.stop()

    A naive fix that has stop() acquire _awake_mutex creates this deadlock:

      1. Thread A calls t.awake() — takes _awake_mutex, publishes AWAKE,
         then waits for completion.
      2. The worker consumes AWAKE and runs the callback.
      3. The callback calls t.stop() on the worker thread.
      4. stop() blocks on _awake_mutex if awake() keeps it locked while
         waiting.
      5. The worker cannot finish the callback and cannot reach
         the wake-completion path — both threads wait forever.

    awake() now holds _awake_mutex only to publish the request and never
    waits for the worker, so a worker-thread stop() can take the mutex freely.
    """

    def _target():
        # Stop ourselves from the worker thread — this is exactly the
        # Timer._periodic pattern.
        t.stop()

    t = periodic.PeriodicThread(60.0, _target)
    t.start()

    awake_done = Event()

    def _do_awake():
        try:
            t.awake()
        finally:
            awake_done.set()

    awaker = Thread(target=_do_awake)
    awaker.start()

    # The awake() call should return well within a second. Before the fix this
    # deadlocked indefinitely because the worker-thread stop() tried to take
    # _awake_mutex while awake() was blocked waiting for completion.
    assert awake_done.wait(timeout=5.0), (
        "awake() did not return within 5s — stop()-from-callback deadlocked "
        "against a concurrent awake() holding the awake mutex"
    )

    awaker.join(timeout=1.0)
    t.join(timeout=1.0)


def test_periodic_error():
    x = {"OK": False}

    thread_started = Event()
    thread_continue = Event()

    def _run_periodic():
        thread_started.set()
        thread_continue.wait()
        raise ValueError

    def _on_shutdown():
        x["DOWN"] = True

    t = periodic.PeriodicThread(0.001, _run_periodic, on_shutdown=_on_shutdown)
    t.start()
    thread_started.wait()
    thread_continue.set()
    t.stop()
    t.join()
    assert "DOWN" not in x


def test_periodic_service_start_stop():
    t = periodic.PeriodicService(1)
    t.start()
    with pytest.raises(service.ServiceStatusError):
        t.start()
    t.stop()
    t.join()
    with pytest.raises(service.ServiceStatusError):
        t.stop()
    with pytest.raises(service.ServiceStatusError):
        t.stop()
    t.join()
    t.join()


def test_periodic_join_stop_no_start():
    t = periodic.PeriodicService(1)
    t.join()
    with pytest.raises(service.ServiceStatusError):
        t.stop()
    t.join()
    t = periodic.PeriodicService(1)
    with pytest.raises(service.ServiceStatusError):
        t.stop()
    t.join()
    with pytest.raises(service.ServiceStatusError):
        t.stop()


def test_periodic_thread_is_started():
    t = periodic.PeriodicThread(60.0, lambda: None)
    assert t.is_started() is False
    t.start()
    try:
        assert t.is_started() is True
    finally:
        t.stop()
        t.join()


def test_periodic_service_stop_with_unstarted_worker() -> None:
    s = periodic.PeriodicService(60.0)
    worker = mock.Mock()
    worker.cancel_if_not_started.return_value = True
    s._worker = worker
    s.status = service.ServiceStatus.RUNNING

    s.stop()
    s.join()

    worker.stop.assert_not_called()
    assert s.status == service.ServiceStatus.STOPPED
    # Last: mypy narrows _worker to the mock assigned above and flags anything after this as unreachable.
    assert s._worker is None


def test_periodic_service_stop_cancels_worker_start_deferred_by_fork() -> None:
    s = periodic.PeriodicService(60.0)
    with mock.patch.object(threads, "_forking", True):
        s.start()
    worker = s._worker
    assert worker is not None

    try:
        assert worker.is_started() is False

        s.stop()
        s.join()

        assert s._worker is None
        assert s.status == service.ServiceStatus.STOPPED
        # A start left in the queue would bring the thread up later with nothing able to stop it.
        assert all(start.__self__ is not worker for start in threads._threads_to_start_after_fork)
    finally:
        threads._threads_to_start_after_fork[:] = [
            start for start in threads._threads_to_start_after_fork if start.__self__ is not worker
        ]


def test_awakeable_periodic_service():
    ran = Event()
    queue = []

    class AwakeMe(periodic.AwakeablePeriodicService):
        def periodic(self):
            queue.append(len(queue))
            ran.set()

    interval = 1

    awake_me = AwakeMe(interval)

    awake_me.start()

    # Each awake request is served by a run of the target. awake() does not
    # wait for it, so we wait for each run before making the next request.
    n = 10
    for _ in range(n):
        ran.clear()
        awake_me.awake()
        assert ran.wait(timeout=2)

    assert queue == list(range(n))

    # Sleep long enough to also trigger the periodic function with the timeout
    sleep(1.1 * interval)

    awake_me.stop()
    awake_me.join()

    assert queue == list(range(n + 1))


def test_awake_requests_coalesce():
    """Requests made before the worker wakes up are served by a single run."""
    release = Event()
    entered = Event()
    calls = []

    def target():
        calls.append(1)
        entered.set()
        release.wait(timeout=5)

    t = periodic.PeriodicThread(60.0, target)
    t.start()
    t.awake()
    assert entered.wait(timeout=2)

    # The target is busy: these must all return immediately and coalesce
    # into a single follow-up run.
    for _ in range(10):
        t.awake()

    release.set()
    sleep(0.2)
    t.stop()
    t.join()

    assert len(calls) == 2


def test_awake_does_not_block_while_target_runs():
    release = Event()
    entered = Event()

    def target():
        entered.set()
        release.wait(timeout=5)

    t = periodic.PeriodicThread(60.0, target)
    t.start()
    t.awake()
    assert entered.wait(timeout=2)

    done = Event()
    awaker = Thread(target=lambda: (t.awake(), done.set()))
    awaker.start()
    try:
        assert done.wait(timeout=1), "awake() blocked while the target was running"
    finally:
        release.set()
        awaker.join(timeout=2)
        t.stop()
        t.join()


def test_awake_while_holding_lock_needed_by_target():
    """Regression: awake() from a thread holding a lock that the target needs.

    The DI signal queue calls its on_full callback, which awakes the uploader,
    while holding the queue lock, and the uploader takes that lock to flush. A
    blocking awake() deadlocked both threads.
    """
    lock = RLock()
    flushed = Event()

    def target():
        with lock:
            flushed.set()

    t = periodic.PeriodicThread(60.0, target)
    t.start()
    try:
        with lock:
            t.awake()
        assert flushed.wait(timeout=2)
    finally:
        t.stop()
        t.join()


def test_awake_from_target_does_not_deadlock():
    calls = []
    ran_twice = Event()

    def target():
        calls.append(1)
        if len(calls) == 1:
            t.awake()
        else:
            ran_twice.set()

    t = periodic.PeriodicThread(60.0, target, no_wait_at_start=True)
    t.start()
    try:
        assert ran_twice.wait(timeout=2)
    finally:
        t.stop()
        t.join()


def test_awake_before_start_is_served_on_start():
    ran = Event()

    t = periodic.PeriodicThread(60.0, ran.set)
    t.awake()
    assert not ran.is_set()

    t.start()
    try:
        assert ran.wait(timeout=2)
    finally:
        t.stop()
        t.join()


@pytest.mark.subprocess
def test_forksafe_awakeable_periodic_service():
    import os
    from threading import Event

    from ddtrace.internal import periodic

    queue = [None]
    periodic_ran = Event()

    class AwakeMe(periodic.ForksafeAwakeablePeriodicService):
        def reset(self):
            queue.clear()
            periodic_ran.clear()

        def periodic(self):
            queue.append(len(queue))
            periodic_ran.set()

    awake_me = AwakeMe(1)
    awake_me.start()

    assert queue

    pid = os.fork()
    if pid == 0:
        # child: check that the thread has been restarted and the state has been
        # reset
        assert not queue

        awake_me.awake()
        periodic_ran.wait(timeout=5)  # Wait for periodic() to complete
        assert queue
        os._exit(42)

    awake_me.stop()

    _, status = os.waitpid(pid, 0)
    exit_code = os.WEXITSTATUS(status)
    assert exit_code == 42


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess
def test_periodic_service_does_not_restart_before_child_code_after_fork():
    """Default services still restart in forked children."""
    import os
    from threading import Event

    from ddtrace.internal import periodic

    periodic_ran = Event()
    child_recv, child_send = os.pipe()

    class MyService(periodic.PeriodicService):
        def periodic(self):
            periodic_ran.set()

    svc = MyService(interval=60)
    svc.start()
    assert svc._worker is not None
    svc._worker.awake()
    assert periodic_ran.wait(timeout=2), "service did not run before fork"
    periodic_ran.clear()

    pid = os.fork()
    if pid == 0:
        os.close(child_recv)
        try:
            assert svc._worker is not None
            svc._worker.awake()
            os.write(child_send, b"1" if periodic_ran.wait(timeout=2) else b"0")
        finally:
            os._exit(0)

    os.close(child_send)
    result = os.read(child_recv, 1)
    _, status = os.waitpid(pid, 0)
    svc.stop()
    svc.join()

    assert os.WEXITSTATUS(status) == 0
    assert result == b"1"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess
def test_child_periodic_restart_does_not_block_app_code_after_fork():
    """Child at-fork hook must not wait for a restarted thread to run."""
    import os
    import select

    from ddtrace.internal import periodic

    child_recv, child_send = os.pipe()

    class MyService(periodic.PeriodicService):
        def periodic(self):
            pass

    svc = MyService(interval=60)
    svc.start()

    pid = os.fork()
    if pid == 0:
        os.close(child_recv)
        try:
            os.write(child_send, b"1")
        finally:
            os._exit(0)

    os.close(child_send)
    readable, _, _ = select.select([child_recv], [], [], 1)
    result = os.read(child_recv, 1) if readable else b""
    _, status = os.waitpid(pid, 0)
    svc.stop()
    svc.join()

    assert os.WEXITSTATUS(status) == 0
    assert result == b"1"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess
def test_child_periodic_restart_visible_to_immediate_second_fork():
    import os
    from threading import Event

    from ddtrace.internal import periodic

    child_recv, child_send = os.pipe()
    periodic_ran = Event()

    class MyService(periodic.PeriodicService):
        def periodic(self):
            periodic_ran.set()

    svc = MyService(interval=60)
    svc.start()
    assert svc._worker is not None

    pid = os.fork()
    if pid == 0:
        grandchild_pid = os.fork()
        if grandchild_pid == 0:
            os.close(child_recv)
            try:
                assert svc._worker is not None
                svc._worker.awake()
                os.write(child_send, b"1" if periodic_ran.wait(timeout=2) else b"0")
            finally:
                os._exit(0)

        _, grandchild_status = os.waitpid(grandchild_pid, 0)
        os._exit(os.WEXITSTATUS(grandchild_status))

    os.close(child_send)
    result = os.read(child_recv, 1)
    _, status = os.waitpid(pid, 0)
    svc.stop()
    svc.join()

    assert os.WEXITSTATUS(status) == 0
    assert result == b"1"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess
def test_autorestart_false_service_restarts_in_parent_after_fork():
    """A PeriodicService with autorestart=False must keep running in the parent
    process after a fork. The flag means 'do not restart in the child', not
    'stop permanently after any fork'.

    The practical victim is RemoteConfigPoller (autorestart=False): after the
    first fork in a loop, its worker is stopped by _before_fork() but never
    restarted in the parent because _after_fork() checks __autorestart__ without
    knowing whether it is running in the child or in the parent.
    """
    import os
    from threading import Event
    from time import sleep

    from ddtrace.internal import periodic

    periodic_ran = Event()

    class MyService(periodic.PeriodicService):
        def periodic(self):
            periodic_ran.set()

    svc = MyService(interval=0.05, autorestart=False)
    svc.start()
    assert periodic_ran.wait(timeout=2), "service did not run before fork"
    periodic_ran.clear()

    pid = os.fork()
    if pid == 0:
        os._exit(0)

    # ThreadRestartTimer fires ~100 ms after _before_fork(); wait well past that.
    sleep(0.5)

    # Nudge the worker in case it missed its next scheduled wakeup.
    if svc._worker is not None:
        svc._worker.awake()

    ran = periodic_ran.wait(timeout=2)

    os.waitpid(pid, 0)
    svc.stop()
    svc.join()

    assert ran, (
        "PeriodicService with autorestart=False was not restarted in the parent "
        "after a fork. Fix: _after_fork() must always restart in the parent, "
        "respecting __autorestart__ only in the child."
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess
def test_nested_fork_preserves_periodic_thread_restart_policy():
    """A nested fork must not force-restart workers inherited by the intermediate child."""
    import os
    from threading import Event
    from time import sleep

    from ddtrace.internal import periodic

    inherited_ran = Event()

    class InheritedService(periodic.PeriodicService):
        def periodic(self):
            inherited_ran.set()

    inherited = InheritedService(interval=0.05, autorestart=False)
    inherited.start()
    assert inherited_ran.wait(timeout=2)
    inherited_ran.clear()

    pid = os.fork()
    if pid == 0:
        local_ran = Event()

        class LocalService(periodic.PeriodicService):
            def periodic(self):
                local_ran.set()

        local = LocalService(interval=0.05, autorestart=False)
        local.start()
        assert local_ran.wait(timeout=2)
        local_ran.clear()

        grandchild_pid = os.fork()
        if grandchild_pid == 0:
            os._exit(0)
        _, grandchild_status = os.waitpid(grandchild_pid, 0)
        assert os.waitstatus_to_exitcode(grandchild_status) == 0

        # The nested-fork parent timer must resume workers that were active locally, while
        # leaving the autorestart=False worker inherited from the root process stopped.
        sleep(0.5)
        if local._worker is not None:
            local._worker.awake()
        assert local_ran.wait(timeout=2)
        assert not inherited_ran.is_set()
        local.stop()
        local.join()
        os._exit(0)

    _, status = os.waitpid(pid, 0)
    inherited.stop()
    inherited.join()
    assert os.waitstatus_to_exitcode(status) == 0


def test_periodic_service_no_immediate_run_after_fork():
    periodic_ran = Event()

    class EveryMinute(periodic.PeriodicService):
        def periodic(self):
            periodic_ran.set()

    # Use a long interval so periodic() can only run on an explicit wakeup.
    service = EveryMinute(60)
    service.start()

    try:
        assert service._worker is not None

        # Simulate fork stop/restart around the worker.
        service._worker._before_fork()
        service._worker.join()
        service._worker._after_fork()

        # Prefork stop wakeup must not trigger a synthetic run after restart.
        assert not periodic_ran.wait(timeout=0.5)

        # A real wakeup after restart must still run periodic().
        service._worker.awake()
        assert periodic_ran.wait(timeout=1)
    finally:
        service.stop()
        service.join()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30)
def test_periodic_service_stopped_before_restart_after_fork_stays_stopped():
    """A service stopped before its thread restarts after a fork must not resume periodic().

    An exit handler can stop a service right after a fork, before ThreadRestartTimer restarts its thread. The
    restarted thread used to run periodic() at once and keep running, so the profiler scheduler could flush
    alongside the final flush at exit and hang under gevent.
    """
    import os
    from threading import Event

    from ddtrace.internal import periodic
    from ddtrace.internal import threads
    from ddtrace.internal.native._threads import periodic_threads

    # Widen the window between the fork and the restart so that stop() always lands in it.
    threads.ThreadRestartTimer.__timeout__ = int(1e9)

    periodic_ran = Event()
    shutdown_ran = Event()

    class Service(periodic.PeriodicService):
        def periodic(self):
            periodic_ran.set()

        def on_shutdown(self):
            shutdown_ran.set()

    # A long interval, so that periodic() only runs if the thread resumes after stop().
    svc = Service(60)
    svc.start()
    worker = svc._worker

    def stop_and_check():
        svc.stop()
        svc.join()
        # The restart only runs on_shutdown(), as a regular stop() would, and the thread exits.
        assert shutdown_ran.wait(timeout=5), "on_shutdown() did not run"
        assert not periodic_ran.wait(timeout=0.5), "periodic() ran after stop()"
        assert worker not in periodic_threads.values(), "the thread is still running"

    pid = os.fork()
    if pid == 0:
        try:
            stop_and_check()
        except AssertionError as e:
            print(e)
            os._exit(1)
        os._exit(0)

    stop_and_check()
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0, "check failed in the child"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30)
def test_periodic_service_fork_during_on_shutdown_does_not_restart():
    """A fork while on_shutdown() runs must not restart the thread, nor run on_shutdown() again.

    stop() during periodic() leaves the stop request pending while the thread runs on_shutdown(). A fork then joins
    the thread, and the restart must treat it as finished rather than as stopped while paused for the fork.
    """
    import os
    from threading import Event
    from time import sleep

    from ddtrace.internal import periodic
    from ddtrace.internal.native._threads import periodic_threads

    in_periodic = Event()
    release_periodic = Event()
    in_shutdown = Event()
    release_shutdown = Event()
    counts = {"periodic": 0, "shutdown": 0}

    class Service(periodic.PeriodicService):
        def periodic(self):
            counts["periodic"] += 1
            in_periodic.set()
            release_periodic.wait()

        def on_shutdown(self):
            counts["shutdown"] += 1
            in_shutdown.set()
            # Stay in on_shutdown() until the fork stops the thread.
            release_shutdown.wait(timeout=5)

    svc = Service(0.05)
    svc.start()
    worker = svc._worker
    assert in_periodic.wait(timeout=5)
    svc.stop()
    release_periodic.set()
    assert in_shutdown.wait(timeout=5)

    before_fork = worker._before_fork

    def _before_fork():
        before_fork()
        release_shutdown.set()

    worker._before_fork = _before_fork

    def check():
        assert release_shutdown.is_set(), "the fork did not stop the thread"
        # Wait past ThreadRestartTimer so that a restart, if any, has run.
        sleep(1)
        assert counts == {"periodic": 1, "shutdown": 1}, counts
        assert worker not in periodic_threads.values(), "the thread is still running"

    pid = os.fork()
    if pid == 0:
        try:
            check()
        except AssertionError as e:
            print(e)
            os._exit(1)
        os._exit(0)

    check()
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0, "check failed in the child"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30)
def test_periodic_service_fork_during_restart_for_shutdown_stays_stopped():
    """A second fork while the restarted thread runs on_shutdown() must not resume periodic()."""
    import os
    from threading import Event
    from time import sleep

    from ddtrace.internal import periodic
    from ddtrace.internal import threads
    from ddtrace.internal.native._threads import periodic_threads

    # Widen the window between the fork and the restart so that stop() always lands in it.
    threads.ThreadRestartTimer.__timeout__ = int(1e9)

    in_shutdown = Event()
    release_shutdown = Event()
    counts = {"periodic": 0, "shutdown": 0}

    class Service(periodic.PeriodicService):
        def periodic(self):
            counts["periodic"] += 1

        def on_shutdown(self):
            counts["shutdown"] += 1
            in_shutdown.set()
            # Stay in on_shutdown() until the second fork stops the thread.
            release_shutdown.wait(timeout=5)

    svc = Service(0.05)
    svc.start()
    worker = svc._worker

    def fork_and_exit_child():
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)

    fork_and_exit_child()
    svc.stop()

    before_fork = worker._before_fork

    def _before_fork():
        before_fork()
        release_shutdown.set()

    worker._before_fork = _before_fork

    # The restart after the first fork only runs on_shutdown(). Fork again while it does.
    assert in_shutdown.wait(timeout=5)
    ran = counts["periodic"]
    fork_and_exit_child()
    assert release_shutdown.is_set(), "the second fork did not stop the thread"

    # Wait past ThreadRestartTimer so that a restart, if any, has run.
    sleep(1.5)
    assert counts == {"periodic": ran, "shutdown": 1}, counts
    assert worker not in periodic_threads.values(), "the thread is still running"


def test_periodic_thread_restarts_after_fork_if_target_raised():
    """A thread whose target raised is still restarted after a fork, as ThreadRestartTimer relies on."""
    calls = []
    raised = Event()
    restarted = Event()

    def _run_periodic():
        calls.append(None)
        if len(calls) == 1:
            raised.set()
            raise RuntimeError("boom")
        restarted.set()

    t = periodic.PeriodicThread(60, _run_periodic)
    t.start()
    t.awake()
    assert raised.wait(timeout=1)
    t.join()

    t._after_fork(force=True)
    t.awake()
    assert restarted.wait(timeout=1), "the thread was not restarted"

    t.stop()
    t.join()


def test_periodic_thread_preserves_awake_during_restart_window():
    """Ensure awake() isn't lost while a periodic thread is paused for fork.

    The fork-safe runtime stops periodic threads before fork and restarts them
    afterwards. A stop wakeup from that path should not trigger an immediate
    periodic() run after restart, but a real awake() call made during this
    restart window must still be honored.
    """
    periodic_ran = Event()
    awake_done = Event()

    def _run_periodic():
        periodic_ran.set()

    t = periodic.PeriodicThread(60, _run_periodic)
    t.start()
    t._before_fork()
    t.join()

    awaker = Thread(target=lambda: (t.awake(), awake_done.set()))
    awaker.start()

    # Simulate thread restart after fork in parent.
    t._after_fork()

    assert awake_done.wait(timeout=1), "awake() should complete after restart"
    assert periodic_ran.wait(timeout=1), "periodic() should run for the awake request"

    t.stop()
    t.join()
    awaker.join(timeout=1)


def test_timer_fires_only_once():
    count = 0
    fired = Event()

    class TestTimer(periodic.Timer):
        def timeout(self):
            nonlocal count
            count += 1
            fired.set()

    T = 0.05
    t = TestTimer(T)
    t.start()

    assert fired.wait(timeout=5.0), "Timer did not fire within 5s"
    sleep(T * 5)

    assert count == 1, f"Timer fired {count} times but should have fired exactly once"
    t.join(timeout=1.0)


def test_timer():
    end = 0

    class TestTimer(periodic.Timer):
        def timeout(self):
            nonlocal end
            end = monotonic()

    T = 0.1
    t = TestTimer(T)

    start = monotonic()
    t.start()
    t.join()

    assert end >= start + T


def test_timer_reset():
    end = count = 0

    class TestTimer(periodic.Timer):
        def timeout(self):
            nonlocal end, count

            count += 1
            end = monotonic()

    T = 0.1
    t = TestTimer(T)

    start = monotonic()
    t.start()

    for _ in range(N := 5):
        sleep(T / 2)
        t.reset()

    t.join()

    assert count == 1, "timed out once"
    assert end >= start + (N * T / 2) + T


def _get_native_thread_name():
    """Get the native thread name for the current thread.

    Returns None if the platform doesn't support reading thread names or if reading fails.
    """
    system = platform.system()

    if system == "Linux":
        # Read from /proc/self/task/<tid>/comm
        try:
            tid = ctypes.CDLL(None).syscall(186)  # SYS_gettid
            with open(f"/proc/self/task/{tid}/comm") as f:
                return f.read().strip()
        except Exception:
            return None

    elif system == "Darwin":  # macOS
        try:
            # Use pthread_getname_np
            pthread = ctypes.CDLL("/usr/lib/libpthread.dylib")
            pthread_getname_np = pthread.pthread_getname_np
            pthread_getname_np.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
            pthread_getname_np.restype = ctypes.c_int

            # Get current thread handle
            pthread_self = pthread.pthread_self
            pthread_self.restype = ctypes.c_void_p

            thread_handle = pthread_self()
            name_buffer = ctypes.create_string_buffer(64)

            if pthread_getname_np(thread_handle, name_buffer, 64) == 0:
                return name_buffer.value.decode("utf-8")
        except Exception:
            return None

    elif system == "Windows":
        # Windows thread naming is more complex and requires Windows 10+
        # For now, skip testing on Windows
        return None

    return None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(
    timeout=120,
    # The regression signal is the exit status only: 0 = all forks reaped
    # cleanly, non-zero = a child hung or exited abnormally. Skip the stdout and
    # stderr checks because a full-featured startup can log benign noise, and the
    # reproduction does not depend on traces actually reaching an agent.
    out=None,
    err=None,
    env=dict(
        # Populate the full periodic-thread set (writer, profiler, runtime
        # metrics, remote config, telemetry) so the recycled-ident hazard has
        # live workers to collide with. Remote config and telemetry are on by
        # default and profiling/runtime metrics are not, but enable all of them
        # explicitly so the scenario is deterministic regardless of defaults.
        DD_PROFILING_ENABLED="true",
        DD_RUNTIME_METRICS_ENABLED="true",
        DD_REMOTE_CONFIGURATION_ENABLED="true",
        DD_INSTRUMENTATION_TELEMETRY_ENABLED="true",
    ),
)
def test_writer_recreate_fork_child_does_not_deadlock():
    """Regression: a forked child must not hang joining a periodic thread that an
    identity-blind registry delete dropped after a recycled thread id.

    Root cause (ddtrace/internal/native/_threads.cpp): entries in the module-level
    ``periodic_threads`` dict were deleted by thread ident without checking that
    the entry still belonged to the deleting thread. Thread ids are recyclable,
    so this sequence corrupted the registry and deadlocked a fork child:

      1. The tracer recreates its writer; the old writer worker exits, freeing
         its thread id and removing its ``periodic_threads`` entry.
      2. A new writer worker starts and the OS recycles that same thread id,
         registering ``periodic_threads[ident] = new_worker``.
      3. Cyclic GC later collects the dropped old-writer<->worker reference
         cycle; the old worker's ``tp_dealloc`` runs
         ``PyDict_DelItem(periodic_threads, ident)`` which — because the id was
         recycled — evicts the LIVE new worker's entry.
      4. The live worker is now absent from ``periodic_threads``, so
         ``threads._before_fork`` never stops/joins it and its ``_stopped``
         event is never set.
      5. In the child, ``_child_after_fork`` recreates the writer, which stops
         and joins that worker via ``PeriodicThread.join(None)`` — waiting
         forever on a condition variable nothing will ever set. The child hangs.

    The fix guards every by-ident registry delete with an identity check
    (``PyDict_GetItem(...) == self``), so a stale thread can only remove its own
    entry, never a live worker that recycled the id.

    This drives the real scenario: ``writer.recreate()`` + ``gc.collect()`` +
    ``os.fork()`` in a loop, with each child writing a span and exiting. The
    parent watches each child with a ``waitpid(WNOHANG)`` deadline (no signals),
    SIGKILLs any child that hangs, and also fails if a child exits abnormally
    (e.g. a native fault from the same corruption). A hang or fault therefore
    fails the test rather than hanging the suite, and the subprocess ``timeout``
    is a backstop.

    Note: reproducing the eviction requires the OS to recycle the freed
    writer-worker thread id, which is libc/timing dependent, so this is a
    best-effort probabilistic reproduction. The sanity check below guards
    against the test silently degrading into a no-op if the periodic threads
    fail to start.
    """
    import gc
    import os
    import time

    import ddtrace.auto  # noqa: F401  # start tracer + periodic threads
    from ddtrace.internal.native._threads import periodic_threads
    from ddtrace.trace import tracer

    NFORKS = 25
    # Generous: children exit in milliseconds, so only a genuine hang waits this
    # long. Large enough that a slow child on an oversubscribed CI host is not
    # mistaken for a hang.
    DEADLINE = 30.0

    # Warm up: emit a span so the tracer and its periodic threads are running,
    # then let them all spin up.
    with tracer.trace("warmup"):
        pass
    time.sleep(1.0)

    # Anti-rot guard: the recycled-ident collision only arises with periodic
    # threads actually running. If the feature set failed to start, the test
    # would pass vacuously and silently stop guarding the regression.
    assert len(periodic_threads) >= 3, (
        "expected several periodic threads to be running; got %d — the fork "
        "scenario would not exercise the recycled-ident path" % len(periodic_threads)
    )

    def _one_fork(idx):
        # Churn the writer and force a cyclic GC so a dropped old-worker cycle is
        # collected while a new worker may have recycled the freed thread id.
        agg = tracer._span_aggregator
        agg.writer = agg.writer.recreate()
        with tracer.trace("pre-%d" % idx):
            pass
        gc.collect()

        pid = os.fork()
        if pid == 0:
            # Child: _child_after_fork already ran in the at-fork hooks. If the
            # bug is present the child never reaches here — it deadlocks in
            # _child_after_fork -> writer.recreate -> PeriodicThread.join(None).
            try:
                with tracer.trace("child-%d" % idx):
                    pass
            finally:
                os._exit(0)

        # Parent: signal-free watchdog. Poll for the child; SIGKILL and report a
        # hang if it does not exit within the deadline. Return the child's wait
        # status word, or None if it hung.
        deadline = time.monotonic() + DEADLINE
        while True:
            try:
                wpid, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return 0  # already reaped; treat as a clean exit
            if wpid == pid:
                return status
            if time.monotonic() > deadline:
                try:
                    os.kill(pid, 9)
                    os.waitpid(pid, 0)
                except (ChildProcessError, ProcessLookupError):
                    pass
                return None  # hung
            time.sleep(0.02)

    failed = False
    for i in range(NFORKS):
        status = _one_fork(i)
        # None => the child hung (deadlocked in the at-fork hook). A non-zero
        # status => the child crashed or exited abnormally (e.g. a native fault
        # from the same registry corruption). Either is a regression.
        if status is None or not (os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0):
            failed = True
            break

    # Exit hard so the code reflects only whether a child hung/faulted, skipping
    # the interpreter's atexit join of the periodic threads.
    os._exit(2 if failed else 0)


def test_recycled_ident_dealloc_does_not_evict_live_worker():
    """Deterministic regression test for the same registry corruption exercised
    probabilistically by ``test_writer_recreate_fork_child_does_not_deadlock``
    (see that test's docstring for the full root-cause narrative).

    Reproducing the bug for real requires the OS to recycle a freed thread id
    and GC to run the stale dealloc at just the right moment, which is
    libc/timing dependent. ``ident`` is a writable attribute on PeriodicThread
    though, so recycling can be simulated directly instead:

      1. Start a real worker; it registers ``periodic_threads[ident] = live``.
      2. Create a second, never-started worker and force its ``ident`` to match
         the live worker's -- simulating the OS reissuing that freed id.
      3. Drop the stale worker and force a GC pass so its ``tp_dealloc`` runs.

    Pre-fix, dealloc deleted ``periodic_threads[ident]`` by ident alone,
    evicting the live worker's entry. Post-fix, the delete is guarded by an
    identity check, so the live worker's entry survives.
    """
    from ddtrace.internal.native._threads import periodic_threads

    live = periodic.PeriodicThread(1.0, lambda: None)
    live.start()
    try:
        assert periodic_threads.get(live.ident) is live

        stale = periodic.PeriodicThread(1.0, lambda: None)
        stale.ident = live.ident  # simulate the OS recycling the freed thread id
        del stale
        gc.collect()

        assert periodic_threads.get(live.ident) is live, (
            "live worker's periodic_threads entry was evicted by a stale worker's "
            "dealloc after simulated thread-id recycling"
        )
    finally:
        live.stop()
        live.join()


def test_periodic_thread_naming():
    """Test that native thread names are set correctly with various formats.

    This verifies that the native thread naming functionality works and handles
    truncation properly, prioritizing the class name after the colon separator.
    """
    native_name = [None]
    thread_started = Event()

    def _capture_native_name():
        native_name[0] = _get_native_thread_name()
        thread_started.set()

    system = platform.system()

    # Test 1: Short name (should work on all platforms)
    thread_started.clear()
    native_name[0] = None
    t1 = periodic.PeriodicThread(0.1, _capture_native_name, name="ShortName")
    t1.start()
    thread_started.wait()
    t1.stop()
    t1.join()

    if native_name[0] is not None:
        assert native_name[0] == "ShortName", f"Expected 'ShortName', got '{native_name[0]}'"

    # Test 2: Long name with module:class format
    # On Linux (15 char limit), should keep "StackCollectorThread" -> truncated to "StackCollectorT"
    # On macOS (63 char limit), should keep the full class name "StackCollectorThread"
    thread_started.clear()
    native_name[0] = None
    t2 = periodic.PeriodicThread(0.1, _capture_native_name, name="ddtrace.profiling.collector:StackCollectorThread")
    t2.start()
    thread_started.wait()
    t2.stop()
    t2.join()

    if native_name[0] is not None:
        if system == "Linux":
            # Linux truncates to 15 characters
            assert native_name[0] == "StackCollectorT", f"Expected 'StackCollectorT' on Linux, got '{native_name[0]}'"
        elif system == "Darwin":
            # macOS can fit the full class name
            assert native_name[0].endswith("StackCollectorThread"), (
                f"Expected 'StackCollectorThread' on macOS, got '{native_name[0]}'"
            )

    # Test 3: Long name without colon (should truncate from start)
    thread_started.clear()
    native_name[0] = None
    t3 = periodic.PeriodicThread(0.1, _capture_native_name, name="VeryLongThreadNameWithoutColonSeparator")
    t3.start()
    thread_started.wait()
    t3.stop()
    t3.join()

    if native_name[0] is not None:
        if system == "Linux":
            # Should truncate from the start to 15 characters
            assert native_name[0] == "VeryLongThreadN", f"Expected 'VeryLongThreadN' on Linux, got '{native_name[0]}'"
        elif system == "Darwin":
            # macOS limit is 63, name is 41 chars, should fit fully
            assert native_name[0] == "VeryLongThreadNameWithoutColonSeparator", (
                f"Expected full name on macOS, got '{native_name[0]}'"
            )

    # Test 4: Edge case - name that's exactly at the limit with colon
    # "module:ClassNameFit" on Linux should become "ClassNameFit" (12 chars, fits)
    thread_started.clear()
    native_name[0] = None
    t4 = periodic.PeriodicThread(0.1, _capture_native_name, name="some.module:ClassNameFit")
    t4.start()
    thread_started.wait()
    t4.stop()
    t4.join()

    if native_name[0] is not None:
        # On all platforms, the full name fits within limits (23 chars < 63 on macOS, extracts to 12 chars on Linux)
        assert native_name[0].endswith("ClassNameFit"), (
            f"Expected name ending with 'ClassNameFit', got '{native_name[0]}'"
        )


def test_timer_reset_during_fork_does_not_break_stop():
    """Regression test for DEBUG-5712.

    ``periodic.Timer.reset()`` runs ``stop(); _set_worker(); start()``. During
    a fork window (``ddtrace.internal.threads._forking == True``),
    PeriodicThread.start() silently defers and the new worker ends up with
    ``_thread == nullptr``. Without the tolerance below, the *next*
    ``reset()`` raised ``RuntimeError("Thread not started")`` on its internal
    ``stop()`` call. In production this killed Symbol DB's installer
    mid-``_process_unseen_loaded_modules`` and Remote Config retried it ~6×
    per second.

    Fix: ``reset()`` swallows ``RuntimeError`` from its internal ``stop()``
    so a deferred-start worker is replaced cleanly. The reset request is
    still honoured — the new worker's deferred ``start()`` fires post-fork.
    """
    from ddtrace.internal import threads as _threads_mod

    class _TestTimer(periodic.Timer):
        def timeout(self):
            pass

    t = _TestTimer(60.0)
    t.start()

    original_forking = _threads_mod._forking
    _threads_mod._forking = True
    try:
        # Repeated resets under a fork window must not raise. The first
        # reset's start() is deferred; the second reset's internal stop()
        # would hit the not-started worker and crash without the tolerance.
        for _ in range(5):
            t.reset()
    finally:
        _threads_mod._forking = original_forking
        _threads_mod._threads_to_start_after_fork.clear()


# ---------------------------------------------------------------------------
# Concurrent stress tests
#
# These tests exercise the native extension under real multi-threading to catch
# races that only manifest under concurrent load, especially on free-threaded
# Python (Py_GIL_DISABLED) or on weak-memory-order architectures (ARM).
# Each test uses a Barrier to maximise contention at the critical moment.
# ---------------------------------------------------------------------------

_N_THREADS = 20


def test_concurrent_start_stop():
    """N threads each independently create, start, and stop a PeriodicThread.

    Exercises concurrent PyDict_SetItem / PyDict_DelItem on the module-level
    periodic_threads dict from multiple native threads simultaneously.
    """
    barrier = Barrier(_N_THREADS)
    errors = []

    def worker():
        t = periodic.PeriodicThread(60.0, lambda: None)
        barrier.wait()
        try:
            t.start()
            t.stop()
            t.join()
        except Exception as e:
            errors.append(e)

    threads = [Thread(target=worker) for _ in range(_N_THREADS)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not errors, f"errors in concurrent start/stop: {errors}"


def test_concurrent_awake():
    """N threads call awake() on the same PeriodicThread simultaneously.

    Exercises _awake_mutex and the _request Event under concurrent writers.
    """
    barrier = Barrier(_N_THREADS)
    errors = []

    t = periodic.PeriodicThread(60.0, lambda: None)
    t.start()
    try:

        def awaker():
            barrier.wait()
            try:
                t.awake()
            except Exception as e:
                errors.append(e)

        threads = [Thread(target=awaker) for _ in range(_N_THREADS)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    finally:
        t.stop()
        t.join()

    assert not errors, f"errors in concurrent awake: {errors}"


def test_concurrent_init_dealloc():
    """N threads simultaneously instantiate and immediately drop PeriodicThread
    objects (without starting them).

    Exercises concurrent PeriodicThread_init (PyImport_GetModule, dict lookup)
    and PeriodicThread_dealloc (PyDict_DelItem on periodic_threads).
    """
    barrier = Barrier(_N_THREADS)
    errors = []

    def worker():
        barrier.wait()
        try:
            for _ in range(10):
                periodic.PeriodicThread(60.0, lambda: None)
        except Exception as e:
            errors.append(e)

    threads = [Thread(target=worker) for _ in range(_N_THREADS)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not errors, f"errors in concurrent init/dealloc: {errors}"


def test_concurrent_stop_join():
    """N threads race to call stop() and join() on the same PeriodicThread.

    stop() is idempotent and join() must not deadlock when called concurrently.
    """
    barrier = Barrier(_N_THREADS)
    errors = []

    t = periodic.PeriodicThread(60.0, lambda: None)
    t.start()

    def stopper():
        barrier.wait()
        try:
            t.stop()
            t.join()
        except Exception as e:
            errors.append(e)

    threads = [Thread(target=stopper) for _ in range(_N_THREADS)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not errors, f"errors in concurrent stop/join: {errors}"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30)
def test_timer_usable_in_child_when_forked_while_lock_held():
    """A fork while another thread holds the Timer's worker lock must not leave the child unable to use the timer."""
    import os
    from threading import Event
    from threading import Thread

    from ddtrace.internal import periodic

    fired = Event()

    class T(periodic.Timer):
        def timeout(self):
            fired.set()

    timer = T(0.1)

    held = Event()
    release = Event()

    def hold():
        with timer._worker_lock:
            held.set()
            release.wait(timeout=10)

    holder = Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)

    pid = os.fork()
    if pid == 0:
        try:
            # The holding thread does not exist in the child: the lock must
            # have been replaced rather than inherited locked.
            assert timer._worker_lock.acquire(timeout=2), "worker lock inherited locked"
            timer._worker_lock.release()

            timer.start()
            assert fired.wait(timeout=5), "timer did not fire in the child"
            fired.clear()
            timer.reset()
            assert fired.wait(timeout=5), "timer did not fire after reset in the child"
            timer.stop()
        except BaseException:
            import traceback

            traceback.print_exc()
            os._exit(1)
        os._exit(0)

    release.set()
    holder.join()

    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child exited with status {status}"


def test_debouncer_calls_target_once_after_the_last_touch():
    calls = []
    debouncer = periodic.Debouncer(1.0, target=lambda: calls.append(monotonic()))
    debouncer.start()
    try:
        # Touches closer together than the delay postpone the call.
        for _ in range(3):
            debouncer.touch()
            last_touch = monotonic()
            sleep(0.05)
        assert calls == []

        deadline = monotonic() + 10
        while not calls:
            assert monotonic() < deadline
            sleep(0.02)
        # The deadline was set just before last_touch was taken.
        assert calls[0] - last_touch >= 0.9

        # One call per quiet period.
        sleep(1.5)
        assert len(calls) == 1
    finally:
        debouncer.stop()
        debouncer.join()


def test_debouncer_without_target_is_dormant():
    calls = []
    debouncer = periodic.Debouncer(0.1)
    debouncer.start()
    try:
        debouncer.touch()
        sleep(0.3)
        assert debouncer.status is service.ServiceStatus.RUNNING

        # A target set later gets the pending call.
        debouncer.target = lambda: calls.append(True)
        deadline = monotonic() + 5
        while not calls:
            assert monotonic() < deadline
            sleep(0.02)
    finally:
        debouncer.stop()
        debouncer.join()


def test_debouncer_touch_while_target_runs_schedules_another_call():
    running = Event()
    release = Event()
    calls = []

    def target():
        calls.append(True)
        if len(calls) == 1:
            running.set()
            assert release.wait(timeout=5)

    debouncer = periodic.Debouncer(0.1, target=target)
    debouncer.start()
    try:
        debouncer.touch()
        assert running.wait(timeout=5)
        # The deadline was cleared before the call, so this touch is not lost.
        debouncer.touch()
        release.set()

        deadline = monotonic() + 5
        while len(calls) < 2:
            assert monotonic() < deadline
            sleep(0.02)
    finally:
        release.set()
        debouncer.stop()
        debouncer.join()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30)
def test_periodic_service_stopped_before_its_restart_after_fork_shuts_down_promptly():
    """Stopping a service right after a fork runs its shutdown callback without waiting for ThreadRestartTimer.

    For example, a process that forks and exits within the restart delay must still flush at exit.
    """
    import os

    from ddtrace.internal import periodic
    from ddtrace.internal import threads
    from ddtrace.internal._threads import periodic_threads

    # Make the timer too slow to be the one that runs the shutdown callback.
    threads.ThreadRestartTimer.__timeout__ = int(60e9)

    shutdowns = []

    class Service(periodic.PeriodicService):
        def periodic(self):
            pass

        def on_shutdown(self):
            shutdowns.append(True)

    service = Service(60.0)
    service.start()
    worker = service._worker

    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    assert worker in threads._threads_to_restart_after_fork

    service.stop()
    service.join(timeout=5)
    assert shutdowns == [True]
    assert worker not in threads._threads_to_restart_after_fork
    assert worker not in periodic_threads.values()
