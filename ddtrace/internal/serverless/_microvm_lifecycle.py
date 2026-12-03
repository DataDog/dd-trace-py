"""Pause ddtrace before an AWS Lambda MicroVM snapshot and resume it in each restored clone.

The /ready hook pauses every ddtrace periodic thread and the native runtime, so the snapshot holds
no sender in flight and every clone restores paused. The /run hook (see
ddtrace.internal._runtime_id.maybe_refresh_identity) drops the native workers built before the
snapshot, rebuilds under a new runtime identity, and resumes. While paused, flush, shutdown and
atexit paths check sends_paused() and return without sending: a native send would otherwise run on
a temporary runtime under the snapshot's identity.

A fork while paused leaves the parent paused: the native fork handler and the threads module skip
their after-fork parent restart while held. The child resumes under its own runtime ID, because no
/run reaches it. A child forked between /ready and the snapshot is captured running in the
snapshot, so the clones all hold a copy of it under the same pre-snapshot runtime ID. A child
forked during /run, after the snapshot, is unique to its clone.
"""

import enum
import logging
import os
import typing as t

from ddtrace.internal import forksafe
from ddtrace.internal import threads
from ddtrace.internal.native.exceptions import is_panic_exception
from ddtrace.internal.native_runtime import NativeRuntime
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import in_aws_lambda_microvm


log = logging.getLogger(__name__)


class LifecycleState(enum.Enum):
    # Before /ready. Outside a MicroVM the state never leaves RUNNING.
    RUNNING = "running"
    # From /ready until the /run refresh finished. Every restored clone starts here.
    PAUSED = "paused"
    # After /run. A later /ready does not pause again, because no /run would follow it.
    RESTORED = "restored"


_state = LifecycleState.RUNNING
# The process that paused. A child made by a native-only fork inherits PAUSED but no Python hook
# runs there to clear it, so sends_paused() compares this with the current pid.
_paused_pid = 0
# Whether _pause() ran to the end. A pause that failed halfway is run again by the next /ready.
_pause_complete = False
# The runtime /ready paused, which /run resumes. None when it was never created or was inherited
# through a fork and not rebuilt yet.
_paused_runtime: t.Optional[NativeRuntime] = None
_lock = forksafe.Lock()
_before_restore: list[t.Callable[[], None]] = []


def sends_paused() -> bool:
    """Return True while flush, shutdown and atexit paths must not send."""
    return _state is LifecycleState.PAUSED and os.getpid() == _paused_pid


def on_before_restore(callback: t.Callable[[], None]) -> None:
    """Run callback on /run right before the native runtime drops the workers built before the snapshot."""
    if callback not in _before_restore:
        _before_restore.append(callback)


def maybe_pause_for_snapshot(method: t.Optional[str], path: t.Optional[str]) -> None:
    """Pause ddtrace if this request is the AWS Lambda MicroVM /ready hook."""
    if _state is LifecycleState.RESTORED:
        return
    if method != MICROVM_READY_HOOK_METHOD or path != MICROVM_READY_HOOK_PATH:
        return
    if not in_aws_lambda_microvm():
        return
    # A concurrent /ready waits here for the first one to finish pausing, because the platform
    # snapshots as soon as any /ready returns. A pause that failed halfway runs again.
    with _lock:
        if _state is LifecycleState.RUNNING or (_state is LifecycleState.PAUSED and not _pause_complete):
            # A failed pause must not fail the readiness request. /run resumes whatever was paused.
            _call("pausing", _pause)


def _pause() -> None:
    global _state, _paused_pid, _pause_complete, _paused_runtime

    # Close the gate first, so a thread that is about to flush sends nothing.
    _state = LifecycleState.PAUSED
    _paused_pid = os.getpid()
    _pause_complete = False
    # A fork while paused must not restart the threads in the parent, or the snapshot would hold
    # running senders again. Held before the threads stop, so a fork on another thread in between
    # cannot restart them.
    threads._restart_held = True
    # Not forksafe.ddtrace_before_fork(): its RLock would stay held by this request thread, and
    # /run usually arrives on another one.
    threads._before_fork()
    # Do not create the runtime just to pause it. An inherited runtime that is not rebuilt yet has
    # no running workers.
    if get_native_runtime.cache_info().currsize == 0:
        _pause_complete = True
        return
    runtime = get_native_runtime()
    if runtime.restart_pending():
        _pause_complete = True
        return
    # Held and recorded before pausing, so a fork cannot restart the workers in between, and /run
    # resumes the runtime even if the pause fails halfway.
    runtime.hold_for_snapshot()
    _paused_runtime = runtime
    runtime.before_fork()
    _pause_complete = True


def _call(what: str, call: t.Callable[[], None]) -> None:
    # /run reaches a process once, so a failed step is logged and the restore goes on. A native call
    # can raise pyo3_runtime.PanicException, which is not an Exception.
    try:
        call()
    except Exception:
        log.debug("MicroVM restore: %s failed", what, exc_info=True)
    except BaseException as e:
        if not is_panic_exception(e):
            raise
        log.debug("MicroVM restore: %s panicked", what, exc_info=True)


def _resume_paused_runtime() -> None:
    global _paused_runtime

    runtime, _paused_runtime = _paused_runtime, None
    if runtime is None:
        return
    _call("releasing the snapshot hold", runtime.release_snapshot_hold)
    # No fork happened, but after_fork_child() is the call that drops every worker registered
    # with restart_on_fork=False without running its shutdown, so none of them flushes data
    # from before the snapshot. Workers that keep restart_on_fork=True are reset and restarted.
    # If it fails, the telemetry worker is not dropped: its refresh callback stops it, which
    # flushes its queue and app-closing once under the snapshot's runtime ID.
    _call("resuming the native runtime", runtime.after_fork_child)


def prepare_restore() -> None:
    """Drop the native workers built before the snapshot. The gate stays closed until finish_restore().

    Never raises on a failed step, so the caller always refreshes the identity and finishes the restore.
    """
    with _lock:
        if _state is not LifecycleState.PAUSED:
            # /ready was missed, or this is a forked child of a restored process.
            _call("pausing", _pause)
        for callback in list(_before_restore):
            _call(f"before-restore callback {callback!r}", callback)
        _resume_paused_runtime()


def finish_restore() -> None:
    """Open the gate and restart the threads stopped by the pause."""
    global _state

    with _lock:
        # Resumes the runtime here if prepare_restore() did not get to it.
        _resume_paused_runtime()
        _state = LifecycleState.RESTORED
        threads._restart_held = False
    threads._after_fork_parent()


@forksafe.register
def _resume_after_fork_in_child() -> None:
    """Resume a process forked while paused, because no /run reaches it.

    It sends under its own runtime ID. This is not gated on the snapshot: a child forked between
    /ready and the snapshot is captured running in it, and every clone then holds a copy with the
    same runtime ID. A child forked during /run, after the snapshot, is unique to its clone.
    """
    global _state, _pause_complete, _paused_runtime

    if _state is LifecycleState.PAUSED:
        _state = LifecycleState.RUNNING
        _pause_complete = False
        if _paused_runtime is not None:
            # The native child handler clears the hold too, but a Python-managed fork can skip it.
            _paused_runtime.release_snapshot_hold()
            _paused_runtime = None
