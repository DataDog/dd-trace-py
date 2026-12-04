"""
An API to provide atexit functionalities


Extracted from dd-trace-py (``ddtrace/internal/atexit.py`` at
DataDog/dd-trace-py@3577325a9c6d7a1def9f8f949a8a062e8fdfc46b).
"""

import atexit
import logging
import signal
import typing

from _ddtrace_internal.logger import logger_name
from _ddtrace_internal.threads import is_main_thread
from _ddtrace_internal.utils import signals
from _ddtrace_native import config as _native_config


log = logging.getLogger(logger_name(__name__))

# Maps originally registered callables to their exception-safe wrappers,
# so that unregister can find the right function to remove.
_atexit_wrapped: dict[typing.Callable, typing.Callable] = {}


def _make_safe_wrapper(func: typing.Callable) -> typing.Callable:
    """Wrap func so that any exception it raises is swallowed at exit time
    unless DD_TESTING_RAISE is set, in which case it is re-raised to allow
    tests to catch regressions in atexit handlers.
    """

    def _wrapped(*args: typing.Any, **kwargs: typing.Any) -> None:
        try:
            func(*args, **kwargs)
        except Exception:
            if _native_config.get_raise():
                raise

    return _wrapped


def register(func: typing.Callable, *args: typing.Any, **kwargs: typing.Any) -> typing.Callable:
    """Register a function to be executed upon normal program termination.

    This wraps the standard library's atexit.register but respects uwsgi's
    --skip-atexit flag when running under uwsgi. When --skip-atexit is set,
    the registration is skipped to avoid running cleanup code during process
    shutdown, which can cause crashes.

    Registered callbacks are wrapped so that any unexpected exception they
    raise is silently swallowed in production and only re-raised when
    DD_TESTING_RAISE is set.
    """
    from _ddtrace_internal import uwsgi

    if uwsgi.should_register_atexit():
        wrapped = _make_safe_wrapper(func)
        _atexit_wrapped[func] = wrapped
        return atexit.register(wrapped, *args, **kwargs)
    return func


def unregister(func: typing.Callable) -> None:
    """Unregister *func* from atexit, handling the safe-wrapper indirection."""
    wrapped = _atexit_wrapped.pop(func, None)
    atexit.unregister(wrapped if wrapped is not None else func)


# registers a function to be called when an exit signal (TERM or INT) or received.
def register_on_exit_signal(f: typing.Callable) -> typing.Optional[tuple[typing.Any, typing.Any]]:
    """Installs a function to be called when an exit signal (TERM or INT) is received.

    Returns the SIGTERM and SIGINT handlers in place after installation, or None if
    nothing was installed. The SIGINT handler can be one we did not install, e.g.
    default_int_handler.
    """

    def handle_exit(sig: int, frame: typing.Any) -> None:
        try:
            f()
        except Exception:
            if _native_config.get_raise():
                raise

    if not is_main_thread():
        return None

    # Each signal is installed on its own, and failures are not reported as "nothing
    # installed". A caller that registers once would then register again and chain a
    # second handler that nothing can remove.
    # We catch a general exception here because we don't know what might go wrong, but we
    # don't want to stop normal program execution based upon failing to register a signal
    # handler.
    try:
        signals.handle_signal(signal.SIGTERM, handle_exit)
        sigterm_handler = signal.getsignal(signal.SIGTERM)
    except Exception:
        log.debug("Encountered an exception while registering SIGTERM", exc_info=True)
        # Stop here so that nothing is installed at all. A caller told "nothing
        # installed" could register again, and a SIGINT handler put in now could not be
        # removed before it does.
        return None

    try:
        # Skipping SIGINT when default_int_handler is installed allows asyncio.Runner
        # to install its own handler; cleanup on KeyboardInterrupt is covered by atexit.
        if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
            signals.handle_signal(signal.SIGINT, handle_exit)
    except Exception:
        log.debug("Encountered an exception while registering SIGINT", exc_info=True)

    return sigterm_handler, signal.getsignal(signal.SIGINT)
