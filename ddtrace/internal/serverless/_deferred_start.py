"""Delay the tracer start in an AWS Lambda MicroVM until the /run hook.

A MicroVM boots the application, snapshots it after /ready and restores each clone with /run. The
snapshot copies whatever the tracer started (threads, native workers, buffers, runtime ID) into every
clone. So in a MicroVM the tracer installs its instrumentation at boot, queues each step that sends,
schedules or identifies with defer_until_run(), and runs the queue once, on /run, under a new runtime
identity. Outside a MicroVM the state is STARTED from boot and defer_until_run() calls back at once.
"""

import enum
import typing as t

from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native_exceptions import is_panic_exception
from ddtrace.internal.serverless import in_aws_lambda_microvm


log = get_logger(__name__)


class State(enum.Enum):
    DEFERRED = "deferred"
    STARTED = "started"


_state = State.DEFERRED if in_aws_lambda_microvm() else State.STARTED
_deferred: list[t.Callable[[], object]] = []
_lock = forksafe.Lock()


def is_deferred() -> bool:
    """Return True in a MicroVM until /run starts the tracer."""
    return _state is State.DEFERRED


def defer_until_run(callback: t.Callable[[], object]) -> None:
    """Call callback on /run while the start is deferred, and now otherwise."""
    with _lock:
        if _state is State.DEFERRED:
            _deferred.append(callback)
            return
    callback()


def start(refresh_identity: t.Callable[[], object]) -> None:
    """Refresh the runtime identity, then run the deferred steps, which run only once.

    The state is STARTED before the refresh, so the writers it rebuilds are the real ones. A process
    forked after /run inherits STARTED and only refreshes on its own /run. A step that fails is logged
    and skipped, so the request that carries /run is still served.
    """
    global _state

    with _lock:
        _state = State.STARTED
        steps = [refresh_identity, *_deferred]
        _deferred.clear()

    failures = []
    for step in steps:
        try:
            step()
        except BaseException as e:
            if not (isinstance(e, Exception) or is_panic_exception(e)):
                raise
            log.debug("Failed to run %r on /run", step, exc_info=True)
            failures.append(f"{step!r} raised {e!r}")
    if failures:
        # One record for all of them: the logger keeps one record per call site a minute.
        log.warning("The tracer did not fully start on /run: %s", "; ".join(failures))
