"""Records that ddtrace threads log under gevent are handled on the main hub (see MainHubLogging).

Each test runs in a subprocess with module cloning enabled, and with a timeout so that a deadlock fails the test.
A subprocess costs an interpreter start with ddtrace and gevent, so a test covers several related cases in turn.
"""

import pytest


# Records logged from the same line are not rate limited. Code origin starts a thread that logs when the agent
# is not the expected one, which these tests would mistake for the records they check.
CLONING = dict(
    DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true", DD_TRACE_LOGGING_RATE="0", DD_CODE_ORIGIN_FOR_SPANS_ENABLED="false"
)


def _exit_sequence_is_ordered(out):
    # The thread stops, then the records it logged while stopping are emitted, then the other registered functions run.
    expected = ["stopped", "logged on shutdown", "after threads"]
    return [line for line in out.splitlines() if line in expected] == expected


@pytest.mark.subprocess(env=CLONING, out=_exit_sequence_is_ordered, err=None, timeout=30)
def test_records_logged_while_threads_stop_at_exit_are_emitted_once_they_are_joined():
    """At exit, the main thread joins the ddtrace threads, which can log from on_shutdown while a greenlet holds a
    handler lock. The records are queued until the threads have been joined, then emitted, before the functions that
    other code registered to run after the threads stopped.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    import sys

    import gevent

    from ddtrace.internal import threads

    class StdoutHandler(logging.Handler):
        def emit(self, record):
            sys.stdout.write(record.getMessage() + "\n")
            sys.stdout.flush()

    handler = StdoutHandler()
    threads.log.addHandler(handler)
    logged = []

    def on_shutdown():
        print("stopped", flush=True)
        threads.log.warning("logged on shutdown")
        logged.append(True)

    def hold_handler_lock():
        # The main hub runs this greenlet whenever the main thread yields, up until the exit flush.
        with handler.lock:
            while not logged:
                gevent.sleep(0.01)

    gevent.spawn(hold_handler_lock)
    gevent.sleep(0)

    threads.exit_hooks.register_after_threads_stopped(lambda: print("after threads", flush=True))
    threads.PeriodicThread(60, lambda: None, name="test-exit-logger", on_shutdown=on_shutdown).start()


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_record_queued_during_exit_flush_is_emitted():
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging

    import gevent

    from ddtrace.internal import threads

    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    threads.log.addHandler(ListHandler())
    gevent.sleep(0)

    allocate_lock = gevent.monkey.get_original("_thread", "allocate_lock")
    putting = allocate_lock()
    putting.acquire()
    flushed = allocate_lock()
    flushed.acquire()
    main_hub_logging = gevent.__datadog_main_hub_logging
    records = main_hub_logging._records

    class PausingQueue:
        """Delays the put until the exit flush has completed, or for a second if the flush waits for the put."""

        def put(self, item):
            putting.release()
            flushed.acquire(timeout=1)
            records.put(item)

        def __getattr__(self, name):
            return getattr(records, name)

    main_hub_logging._records = PausingQueue()
    thread = threads.Thread(target=lambda: threads.log.warning("logged during the exit flush"), name="test-logger")
    thread.start()
    putting.acquire()
    main_hub_logging.flush_at_exit()
    flushed.release()
    thread.join()

    assert messages == ["logged during the exit flush"], messages


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_records_are_handled_inline_without_a_main_hub_or_with_unpatched_threading():
    """Without a gevent hub nothing can wait for it. With gevent used but threading not patched, the logging locks are
    native, and the hub might not run for a while. Either way, the records are handled on the thread that logs them.
    """
    import logging
    import sys

    import ddtrace.auto  # noqa:F401
    from ddtrace.internal import threads

    assert "gevent.hub" not in sys.modules

    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    threads.log.addHandler(ListHandler())

    def log_from_thread(message):
        thread = threads.Thread(target=lambda: threads.log.warning(message), name="test-logger")
        thread.start()
        thread.join()

    log_from_thread("logged without gevent")
    assert messages == ["logged without gevent"], messages

    import gevent

    gevent.sleep(0)  # Creates the main hub.
    log_from_thread("logged with unpatched threading")

    # The hub has not run since the thread started.
    assert messages == ["logged without gevent", "logged with unpatched threading"], messages


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_records_logged_from_ddtrace_threads_are_handled_on_the_main_hub():
    """The records of the threads queue up for the main hub, in logging order, as they were logged."""
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    from types import MappingProxyType

    import gevent

    from ddtrace.internal import threads
    from ddtrace.internal.logger import get_logger

    records = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record)

    threads.log.addHandler(ListHandler())
    gevent.sleep(0)  # Creates the main hub.

    def messages():
        return [record.getMessage() for record in records]

    def run(target):
        thread = threads.Thread(target=target, name="test-logger")
        thread.start()
        thread.join()

    def wait_for(count):
        # Yields to the main hub, which handles the queued records.
        for _ in range(1000):
            if len(records) >= count:
                return
            gevent.sleep(0.01)
        raise AssertionError(messages())

    # The queue is full: the thread handles the last record itself, the hub the others in order.
    main_hub_logging = gevent.__datadog_main_hub_logging
    main_hub_logging.max_records = 2
    run(lambda: [threads.log.warning(message) for message in ("first", "second", "third")])
    assert messages() == ["third"], messages()
    wait_for(3)
    assert messages() == ["third", "first", "second"], messages()
    main_hub_logging.max_records = 1000
    del records[:]

    # The records keep their shape: the message is the constant template, the exception stays on the record.
    failure = []

    def shape():
        threads.log.warning("state=%s", "logged")
        try:
            raise ValueError("boom")
        except ValueError as e:
            failure.append(e)
            threads.log.warning("failed", exc_info=True)
        threads.log.warning("init", extra={"product": "test"})

    run(shape)
    wait_for(3)
    assert records[0].msg == "state=%s" and records[0].args == ("logged",), records[0].__dict__
    assert records[1].msg == "failed" and records[1].exc_info[1] is failure[0], records[1].exc_info
    assert records[2].getMessage() == "test::init", records[2].getMessage()
    del records[:]

    # An argument that is a mapping is logged as well, whatever the kind of mapping.
    failure = []

    def mapping():
        try:
            threads.log.warning("value=%(value)s", MappingProxyType({"value": 42}))
        except Exception as e:
            failure.append(e)

    run(mapping)
    assert not failure, failure
    wait_for(1)
    assert messages() == ["value=42"], messages()
    del records[:]

    # A log from a finalizer, run by the garbage collector while the queue lock is held, does not deadlock.
    def finalizer():
        with gevent.__datadog_main_hub_logging._lock:
            threads.log.warning("logged by a finalizer")

    run(finalizer)
    wait_for(1)
    assert messages() == ["logged by a finalizer"], messages()
    del records[:]

    # A filter that fails does not hold back the records queued after the one it fails on.
    def fail_on_first(record):
        if record.getMessage() == "first":
            raise RuntimeError("filter failed")
        return True

    threads.log.addFilter(fail_on_first)
    run(lambda: [threads.log.warning(message) for message in ("first", "second")])
    wait_for(1)
    assert messages() == ["second"], messages()
    threads.log.removeFilter(fail_on_first)
    del records[:]

    # The records of several threads are handled in the order they were logged in.
    # Each thread waits for its turn, so that the records are logged in the order of the turns.
    allocate_lock = gevent.monkey.get_original("_thread", "allocate_lock")
    turns = [allocate_lock() for _ in range(4)]
    for turn in turns[1:]:
        turn.acquire()

    def turns_of(name, mine):
        for i in mine:
            turns[i].acquire()
            threads.log.warning("%s%d", name, i)
            if i + 1 < len(turns):
                turns[i + 1].release()

    first = threads.Thread(target=lambda: turns_of("a", (0, 2)), name="test-logger-a")
    second = threads.Thread(target=lambda: turns_of("b", (1, 3)), name="test-logger-b")
    first.start()
    second.start()
    first.join()
    second.join()
    wait_for(4)
    assert messages() == ["a0", "b1", "a2", "b3"], messages()
    del records[:]

    # Level changes apply to the records of the threads, whatever the logger cached before.
    log = get_logger("ddtrace.internal.threads.level")
    log.setLevel(logging.WARNING)
    log.debug("caches that debug is disabled")
    run(lambda: log.debug("logged at warning level"))
    log.setLevel(logging.DEBUG)
    run(lambda: log.debug("logged at debug level"))
    wait_for(1)
    assert messages() == ["logged at debug level"], messages()


@pytest.mark.subprocess(
    env=CLONING,
    out="['logged by an earlier child hook', 'logged by the forking thread', 'logged in the child']",
    err=None,
    timeout=30,
)
def test_fork_from_another_thread_handles_child_records_inline():
    """The thread that forks becomes the main thread of the child. Records logged before the reset hook runs in the
    child, while another parent thread might have held the queue lock, are not lost either. Nor are those of the
    ddtrace threads of the child, which might exit with os._exit before its hub runs.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    import os

    import gevent

    from ddtrace.internal import forksafe
    from ddtrace.internal import threads

    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    threads.log.addHandler(ListHandler())
    gevent.sleep(0)
    # The forking thread is a raw native thread. A record that asks threading for its current thread makes gevent
    # create a dummy thread object for it, which gevent < 24.2.1 breaks when CPython 3.11.8+ turns it into the main
    # thread of the child: its later records raise, and the child never exits.
    logging.logThreads = False

    def early_child_hook():
        # As if another thread of the parent had held the lock when forking.
        gevent.__datadog_main_hub_logging._lock.acquire()
        threads.log.warning("logged by an earlier child hook")

    forksafe._registry.insert(0, early_child_hook)

    start_new_thread, allocate_lock = gevent.monkey.get_original("_thread", ["start_new_thread", "allocate_lock"])
    fork, waitpid = gevent.monkey.get_original("os", ["fork", "waitpid"])
    done = allocate_lock()
    done.acquire()

    def fork_and_wait():
        pid = fork()
        if pid == 0:
            threads.log.warning("logged by the forking thread")
            thread = threads.Thread(target=lambda: threads.log.warning("logged in the child"), name="test-logger")
            thread.start()
            thread.join()
            os.write(1, repr(messages).encode())
            os._exit(0)
        waitpid(pid, 0)
        done.release()

    start_new_thread(fork_and_wait, ())
    done.acquire()


@pytest.mark.subprocess(env=CLONING, out="['logged in the child']" * 2, err=None, timeout=30)
def test_fork_child_hands_thread_records_to_its_hub_once_it_runs():
    """gevent reinitializes the loop of the main hub in the child, which keeps the same hub. Both of its ways to fork
    from the main thread are tried, one after the other.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    import os

    import gevent
    import gevent.os

    from ddtrace.internal import threads
    from tests.contrib.gevent.utils import log_while_greenlet_holds_handler_lock

    handler = logging.StreamHandler()
    threads.log.addHandler(handler)
    gevent.sleep(0)
    waitpid = gevent.monkey.get_original("os", "waitpid")

    for fork in (os.fork, gevent.os.fork_and_watch):
        pid = fork()
        if pid == 0:
            log_while_greenlet_holds_handler_lock(handler)
            os._exit(0)

        waitpid(pid, 0)


@pytest.mark.subprocess(env=CLONING, out="['logged in the child']" * 2, err=None, timeout=30)
def test_hub_of_the_thread_that_forked_is_the_main_hub_of_the_child():
    """With the hub of the forking thread created before the fork or not, and each time from a new thread."""
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    import os

    import gevent
    import gevent.os

    from ddtrace.internal import threads
    from tests.contrib.gevent.utils import log_while_greenlet_holds_handler_lock

    handler = logging.StreamHandler()
    threads.log.addHandler(handler)
    gevent.sleep(0)

    start_new_thread, allocate_lock = gevent.monkey.get_original("_thread", ["start_new_thread", "allocate_lock"])
    waitpid = gevent.monkey.get_original("os", "waitpid")
    done = allocate_lock()
    done.acquire()

    def fork_and_wait(hub_before_fork):
        if hub_before_fork:
            gevent.sleep(0)  # Creates the hub of this thread before the fork.
        # The patched os.fork watches the child, which only works on the main thread.
        pid = gevent.os.fork_gevent()
        if pid == 0:
            log_while_greenlet_holds_handler_lock(handler)
            os._exit(0)
        waitpid(pid, 0)
        done.release()

    for hub_before_fork in (False, True):
        start_new_thread(fork_and_wait, (hub_before_fork,))
        done.acquire()


@pytest.mark.subprocess(env=CLONING, out="logged in the worker\n", err=None, timeout=30)
def test_multiprocessing_fork_child_emits_queued_records_before_it_exits():
    """A multiprocessing child exits with os._exit, which skips atexit. Its finalizer emits the records, and the
    process that started it does not have one: it emits them after its native threads stop. The finalizer runs before
    the one that closes a multiprocessing.Queue, so that a QueueHandler still sends the records to the parent.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import faulthandler
    import logging
    import logging.handlers
    import multiprocessing
    import multiprocessing.util as mp_util
    import os

    import gevent
    import gevent.event

    from ddtrace.internal import threads

    class WriteHandler(logging.Handler):
        def emit(self, record):
            os.write(1, (record.getMessage() + "\n").encode())

    handler = WriteHandler()
    threads.log.addHandler(handler)
    context = multiprocessing.get_context("fork")
    queue = context.Queue()
    threads.log.addHandler(logging.handlers.QueueHandler(queue))
    gevent.sleep(0)

    flush = gevent.__datadog_main_hub_logging.flush_at_exit
    assert not any(f._callback == flush for f in mp_util._finalizer_registry.values()), mp_util._finalizer_registry

    def worker():
        faulthandler.dump_traceback_later(20, exit=True)
        gevent.sleep(0)  # The hub runs in the child.
        queue.put(None)  # Starts the feeder of the queue, which has a finalizer from then on.
        release = gevent.event.Event()

        def hold_handler_lock():
            with handler.lock:
                release.wait()

        gevent.spawn(hold_handler_lock)
        gevent.sleep(0)
        thread = threads.Thread(target=lambda: threads.log.warning("logged in the worker"), name="test-logger")
        thread.start()
        thread.join()
        release.set()
        # The worker returns without running the hub again.

    process = context.Process(target=worker)
    process.start()
    process.join()
    assert process.exitcode == 0, process.exitcode
    assert queue.get(timeout=10) is None
    assert queue.get(timeout=10).getMessage() == "logged in the worker"


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_records_are_handled_on_the_hub_that_replaces_a_destroyed_one():
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging

    import gevent

    from ddtrace.internal import threads

    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    threads.log.addHandler(ListHandler())
    gevent.sleep(0)  # Creates the main hub.

    def log_from_thread(message):
        thread = threads.Thread(target=lambda: threads.log.warning(message), name="test-logger")
        thread.start()
        thread.join()

    log_from_thread("first")
    gevent.get_hub().destroy(destroy_loop=True)  # Drops the callback that handles the record.

    def wait_for(expected):
        for _ in range(100):
            if messages == expected:
                return
            gevent.sleep(0.01)
        raise AssertionError(messages)

    wait_for(["first"])  # Creates another main hub, which handles the record queued before.
    log_from_thread("second")
    wait_for(["first", "second"])


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_ddtrace_loggers_do_not_wait_for_greenlet_holding_handler_lock():
    """A ddtrace thread that logs while a greenlet holds a handler lock can be joined from the main thread.

    Once gevent patches threading, handler locks are gevent locks. The thread must not wait for one, because the
    main thread's hub, which would let the greenlet release it, does not run during the join. That holds for the
    loggers however and whenever they were created, including those of a class that overrides isEnabledFor: it
    keeps its own check, but still gets the patch of handle.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging

    import gevent
    import gevent.event

    from ddtrace.internal import threads

    class CustomLogger(logging.Logger):
        pass

    class AppLogger(logging.Logger):
        def isEnabledFor(self, level):
            return super().isEnabledFor(level)

    before_hub = logging.getLogger("ddtrace.test.before_hub")
    logging.setLoggerClass(AppLogger)
    overriding = logging.getLogger("ddtrace.test.overriding")
    logging.setLoggerClass(logging.Logger)

    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = ListHandler()
    logging.getLogger("ddtrace").addHandler(handler)
    gevent.sleep(0)  # Creates the main hub.

    after_hub = logging.getLogger("ddtrace.test.after_hub")
    logging.setLoggerClass(CustomLogger)
    custom = logging.getLogger("ddtrace.test.custom")
    logging.setLoggerClass(logging.Logger)
    assert isinstance(custom, CustomLogger)

    release = gevent.event.Event()

    def hold_handler_lock():
        with handler.lock:
            release.wait()

    holder = gevent.spawn(hold_handler_lock)
    gevent.sleep(0)

    loggers = [threads.log, before_hub, overriding, after_hub, custom]

    def target():
        for logger in loggers:
            logger.warning(logger.name)

    thread = threads.Thread(target=target, name="test-logger")
    thread.start()
    thread.join()

    release.set()
    holder.join()
    for _ in range(1000):
        if len(messages) == len(loggers):
            break
        gevent.sleep(0.01)

    assert messages == [logger.name for logger in loggers], messages


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_captured_warning_of_ddtrace_thread_does_not_wait_for_greenlet_holding_handler_lock():
    """logging.captureWarnings sends the warnings of ddtrace threads to a logger of the application. Only those are
    queued for the main hub: the warnings of the application's own threads are still handled inline.
    """
    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    import warnings

    import gevent
    import gevent.event

    from ddtrace.internal import threads

    logging.captureWarnings(True)
    warnings.simplefilter("always")
    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = ListHandler()
    logging.getLogger("py.warnings").addHandler(handler)
    gevent.sleep(0)  # Creates the main hub.

    start_new_thread, allocate_lock = gevent.monkey.get_original("_thread", ["start_new_thread", "allocate_lock"])
    done = allocate_lock()
    done.acquire()
    start_new_thread(lambda: (warnings.warn("from the application"), done.release()), ())
    done.acquire()
    # The hub has not run since the thread started.
    assert len(messages) == 1 and "from the application" in messages[0], messages

    release = gevent.event.Event()

    def hold_handler_lock():
        with handler.lock:
            release.wait()

    holder = gevent.spawn(hold_handler_lock)
    gevent.sleep(0)
    thread = threads.Thread(target=lambda: warnings.warn("from ddtrace"), name="test-warner")
    thread.start()
    thread.join()

    release.set()
    holder.join()
    for _ in range(1000):
        if len(messages) == 2:
            break
        gevent.sleep(0.01)
    assert len(messages) == 2 and "from ddtrace" in messages[1], messages


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_main_hub_created_before_ddtrace_is_used():
    import gevent

    gevent.sleep(0)  # Creates the main hub before ddtrace is loaded.

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging

    import gevent.event

    from ddtrace.internal import threads

    messages = []
    drained = gevent.event.Event()

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())
            drained.set()

    handler = ListHandler()
    threads.log.addHandler(handler)
    release = gevent.event.Event()

    def hold_handler_lock():
        with handler.lock:
            release.wait()

    holder = gevent.spawn(hold_handler_lock)
    gevent.sleep(0)

    thread = threads.Thread(target=lambda: threads.log.warning("logged from a ddtrace thread"), name="test-logger")
    thread.start()
    thread.join()

    release.set()
    holder.join()
    assert drained.wait(timeout=10), messages
    assert messages == ["logged from a ddtrace thread"], messages


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_ddtrace_loggers_are_patched_per_instance_and_unpatch_restores_them():
    """Nothing changes the class of a logger, and only ddtrace loggers are patched."""
    import logging

    early = logging.getLogger("ddtrace.test.early")
    own_handle = early.manager.getLogger("ddtrace.test.own_handle")
    own_handle.handle = handle = lambda record: None  # Not ours: the patch skips it, and unpatch leaves it.
    own_enabled = early.manager.getLogger("ddtrace.test.own_enabled")
    own_enabled.isEnabledFor = enabled = lambda level: True
    get_logger = logging.Manager.getLogger

    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    from ddtrace.contrib.internal.gevent.patch import patch
    from ddtrace.contrib.internal.gevent.patch import unpatch
    from ddtrace.internal.logger import get_logger as get_ddtrace_logger

    patch()

    class CustomLogger(logging.Logger):
        pass

    child = logging.getLogger("ddtrace.test.placeholder.child")  # Its parent is a placeholder until it is created
    loggers = [get_ddtrace_logger("ddtrace.test.get_logger"), logging.getLogger("ddtrace.test.getLogger"), child]
    loggers.append(logging.getLogger("ddtrace.test.placeholder"))
    logging.setLoggerClass(CustomLogger)
    custom = logging.getLogger("ddtrace.test.custom")

    class FilteringLogger(logging.Logger):
        def isEnabledFor(self, level):
            return super().isEnabledFor(level) and False

    logging.setLoggerClass(FilteringLogger)
    filtering = logging.getLogger("ddtrace.test.filtering")  # Reading the base-class cache would bypass the override.
    logging.setLoggerClass(logging.Logger)
    loggers.append(custom)
    other = logging.getLogger("test.other")

    assert logging.Manager.getLogger is not get_logger
    # A logger created before ddtrace patched gevent is patched too.
    assert all("handle" in vars(logger) for logger in loggers + [early])
    assert type(early) is logging.Logger and type(custom) is CustomLogger
    assert "handle" not in vars(other) and "isEnabledFor" not in vars(other)
    # Its override of isEnabledFor is kept, but the thread still stays off the handler locks.
    assert "handle" in vars(filtering) and "isEnabledFor" not in vars(filtering)
    filtering.warning("dropped")
    assert not filtering.isEnabledFor(logging.WARNING)
    assert child.parent is loggers[3]

    unpatch()

    assert logging.Manager.getLogger is get_logger
    assert not any(
        name in vars(logger) for logger in loggers + [early, filtering] for name in ("handle", "isEnabledFor")
    )
    assert own_handle.handle is handle, vars(own_handle)
    assert own_enabled.isEnabledFor is enabled and "handle" not in vars(own_enabled), vars(own_enabled)


@pytest.mark.subprocess(env=CLONING, err=None, timeout=30)
def test_fork_while_restart_timer_logs_and_greenlet_holds_handler_lock():
    """A fork does not deadlock with the restart timer logging under _forking_lock while a greenlet holds a log lock.

    Regression test for the startup deadlock of two forks within the restart timer's window.
    """
    import faulthandler

    import gevent.monkey

    import ddtrace.auto  # noqa:F401

    gevent.monkey.patch_all()

    import logging
    import os

    import gevent

    # Dump the stacks of a deadlock before the subprocess timeout kills it.
    faulthandler.dump_traceback_later(20, exit=True)
    # Wait natively: the patched waitpid depends on the hub handling SIGCHLD, which varies the timing under load.
    waitpid = gevent.monkey.get_original("os", "waitpid")

    from ddtrace.internal import threads

    messages = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = ListHandler()
    logging.getLogger("ddtrace").addHandler(handler)
    threads.log.setLevel(logging.DEBUG)

    def fork():
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        waitpid(pid, 0)

    worker = threads.PeriodicThread(0.01, lambda: None, name="test-worker")
    worker.start()

    # The timer restarts the worker 100ms after this fork, logging under _forking_lock.
    fork()

    def hold_handler_lock():
        with handler.lock:
            gevent.sleep(1)

    holder = gevent.spawn(hold_handler_lock)
    gevent.sleep(threads.ThreadRestartTimer.__timeout__ / 1e9 * 3)
    # This fork waits for _forking_lock in its before-fork hook. The main thread then logs, waiting for the holder.
    fork()

    holder.join()
    for _ in range(1000):
        if "Restarting thread test-worker after fork" in messages:
            break
        gevent.sleep(0.01)

    assert "Restarting thread test-worker after fork" in messages, messages
    worker.stop()
    worker.join()
    faulthandler.cancel_dump_traceback_later()
