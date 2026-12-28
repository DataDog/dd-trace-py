import contextlib
from functools import wraps

import gevent


_NOT_ERROR = gevent.hub.Hub.NOT_ERROR


@contextlib.contextmanager
def gevent_patched(*, force_context_switch=False):
    """Patch gevent for the duration of the block, always unpatching on exit.

    force_context_switch overrides the platform/config gate on the greenlet context-switch
    watcher, so tests can exercise it regardless of the host platform or DD_TRACE_OTEL_CTX_ENABLED.
    """
    import gevent.pool  # noqa:F401  greenlet.py's module-level class defs need this already imported

    from ddtrace.contrib.internal.gevent import greenlet as greenlet_module
    from ddtrace.contrib.internal.gevent.patch import patch
    from ddtrace.contrib.internal.gevent.patch import unpatch

    previous_enabled = greenlet_module._CONTEXT_SWITCH_ENABLED
    if force_context_switch:
        greenlet_module._CONTEXT_SWITCH_ENABLED = True
    patch()
    try:
        yield
    finally:
        unpatch()
        greenlet_module._CONTEXT_SWITCH_ENABLED = previous_enabled


def silence_errors(f):
    """
    Test decorator for gevent that silences all errors when
    a greenlet raises an exception.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        gevent.hub.Hub.NOT_ERROR = (Exception,)
        f(*args, **kwargs)
        gevent.hub.Hub.NOT_ERROR = _NOT_ERROR

    return wrapper


def log_while_greenlet_holds_handler_lock(handler):
    """Log from a ddtrace thread in a fork child, and write to stdout the messages that the handler gets.

    The main thread joins the thread while a greenlet holds the lock of the handler, then runs the hub.
    """
    import faulthandler
    import os

    import gevent
    import gevent.event

    from ddtrace.internal import threads

    faulthandler.dump_traceback_later(20, exit=True)
    messages = []
    drained = gevent.event.Event()
    handler.emit = lambda record: (messages.append(record.getMessage()), drained.set())

    gevent.sleep(0)  # The hub of the thread that forked runs as the main hub of the child.
    release = gevent.event.Event()

    def hold_handler_lock():
        with handler.lock:
            release.wait()

    holder = gevent.spawn(hold_handler_lock)
    gevent.sleep(0)
    thread = threads.Thread(target=lambda: threads.log.warning("logged in the child"), name="test-logger")
    thread.start()
    thread.join()
    release.set()
    holder.join()
    drained.wait(timeout=10)
    os.write(1, repr(messages).encode())
