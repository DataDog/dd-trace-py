"""Simulate AWS Lambda SnapStart restores in tests.

SnapStart initializes a function once, snapshots the memory of the initialized process and
restores that snapshot into many execution environments. A restore resumes the process exactly
where the snapshot left it. No fork handler runs, so state that ddtrace resets after a fork, such
as the runtime ID or the RNG behind trace and span IDs, is shared by every restored environment
unless something replaces it after the restore.

restore_copies() stands in for this. It copies the calling process with the raw clone syscall,
which runs neither Python's os.register_at_fork handlers nor native pthread_atfork handlers. Each
copy runs whatever after-restore hooks are registered with snapshot_restore_py, as the Lambda
runtime does, and then a callback that reports what the copy observed.

The copies differ from a real restore in ways that limit what tests can check:

- A copy has only the thread that made it. Other threads, including ddtrace's background
  threads, do not exist in the copy, though their Python thread objects do. A real restore keeps
  every thread. Neither callbacks nor after-restore hooks may wait on another thread, for example
  by flushing a writer, stopping the native telemetry worker or shutting the tracer down.
- The copy also inherits the state of the interpreter, import and libc locks as they were at
  the clone, because the clone skips the fork-time handling that resets them. If a background
  thread held one of them at that moment, the copy hangs whatever the callback does. A hang
  fails the test after a timeout; it cannot make a test pass.
- A copy gets a new process ID, while a real restore keeps the snapshot's. ddtrace treats a
  changed process ID as a fork, so code that checks os.getpid(), such as the trace writers'
  stop and discard paths, takes its after-fork branch in a copy and its normal branch after a
  real restore. Tests here do not cover the normal branch.
- Nothing here detects SnapStart: tests set AWS_LAMBDA_INITIALIZATION_TYPE=snap-start
  themselves, so they cannot catch the Lambda runtime not setting it before ddtrace reads it.
  The copies also share the test process's kernel, so OS randomness differs between them
  regardless, while after a real restore it differs only because Lambda reseeds the kernel's
  random number generator. Tests here check neither.

Lambda fails a restore when the runtime and its after-restore hooks take more than 10 seconds
in total. A restore hook that is too slow fails the restore rather than raising, so each copy
times the hooks and fails the test when they exceed a budget well under that limit.

The Lambda runtime provides snapshot_restore_py, the module after-restore hooks are registered
with. Call install_snapshot_restore_py() before importing ddtrace, so ddtrace can register hooks
with it outside Lambda.
"""

import ctypes
import json
import os
import platform
import select
import signal
import sys
import time
import types
import typing as t


# The raw clone syscall is only wired up for Linux on these architectures.
SUPPORTED = sys.platform == "linux" and platform.machine() in ("x86_64", "aarch64")
UNSUPPORTED_REASON = "simulates a SnapStart restore with the raw Linux clone syscall"

_SYS_CLONE = {"x86_64": 56, "aarch64": 220}
_PR_SET_PDEATHSIG = 1

# Exit statuses a copy reports when it cannot produce a result.
_EXIT_HOOK_FAILED = 70
_EXIT_CALLBACK_FAILED = 71
_EXIT_SETUP_FAILED = 72
_EXIT_HOOK_TOO_SLOW = 73

# Lambda allows 10 seconds for the runtime and the hooks after a restore. Functions with little
# CPU run hooks more slowly than CI does, and the runtime's own work counts too, so the default
# budget for the hooks is half of that.
DEFAULT_HOOK_BUDGET = 5.0


def install_snapshot_restore_py() -> None:
    """Make snapshot_restore_py importable, installing a stand-in when it is not installed.

    The stand-in mirrors the after-restore registry of the snapshot-restore-py package that the
    Lambda runtime provides: registrations are stored as (func, args, kwargs) and read back by
    the runtime with get_after_restore().
    """
    try:
        import snapshot_restore_py  # noqa: F401
    except ImportError:
        pass
    else:
        return

    after_restore: list[tuple[t.Callable[..., t.Any], tuple, dict]] = []

    def register_after_restore(func, *args, **kwargs):
        after_restore.append((func, args, kwargs))
        return func

    module = types.ModuleType("snapshot_restore_py")
    module.register_after_restore = register_after_restore  # type: ignore[attr-defined]
    module.get_after_restore = lambda: after_restore  # type: ignore[attr-defined]
    sys.modules["snapshot_restore_py"] = module


def run_after_restore_hooks() -> None:
    """Run the hooks registered with snapshot_restore_py, if any, as the Lambda runtime does."""
    try:
        from snapshot_restore_py import get_after_restore
    except ImportError:
        return

    for func, args, kwargs in get_after_restore():
        func(*args, **kwargs)


def _clone() -> int:
    # PyDLL keeps the GIL held across the call, so the copy resumes holding it.
    syscall = ctypes.PyDLL(None, use_errno=True).syscall
    syscall.restype = ctypes.c_long
    # clone(SIGCHLD) with no new stack and no other flags is a plain fork that runs no fork
    # handler. Its flags, stack, parent_tid, child_tid and tls arguments are in this order on
    # x86_64; the last two are swapped on aarch64, which does not matter as both are zero.
    pid = syscall(
        ctypes.c_long(_SYS_CLONE[platform.machine()]),
        ctypes.c_long(signal.SIGCHLD),
        *(ctypes.c_long(0),) * 4,
    )
    if pid < 0:
        raise OSError(ctypes.get_errno(), "clone failed")
    return pid


def _libc_prctl() -> t.Callable[..., int]:
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    return prctl


def _run_copy(
    write_fd: int,
    callback: t.Callable[[], t.Any],
    prctl: t.Callable[..., int],
    parent_pid: int,
    hook_budget: float,
) -> None:
    # Runs in the copy and never returns. Failures are reported on stderr and through the exit
    # status, because the copy must not raise back into the test code it was copied from.
    status = _EXIT_SETUP_FAILED
    try:
        # Die with the test process, so a copy hung on an inherited lock never outlives it.
        if prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
        if os.getppid() != parent_pid:
            # The test process died before the signal was armed, so nothing will collect this
            # copy and nothing will kill it later.
            os._exit(_EXIT_SETUP_FAILED)
        status = _EXIT_HOOK_FAILED
        started = time.monotonic()
        run_after_restore_hooks()
        hook_duration = time.monotonic() - started
        if hook_duration > hook_budget:
            print(
                f"after-restore hooks took {hook_duration:.2f}s, over the {hook_budget:.2f}s budget",
                file=sys.stderr,
            )
            status = _EXIT_HOOK_TOO_SLOW
            return
        status = _EXIT_CALLBACK_FAILED
        data = json.dumps(callback()).encode()
        while data:
            data = data[os.write(write_fd, data) :]
        status = 0
    except BaseException:
        import traceback

        traceback.print_exc()
    finally:
        # os._exit() skips the interpreter's own flush.
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(status)


def _collect(pid: int, read_fd: int, deadline: float) -> t.Any:
    # Read until the copy closes its end of the pipe, then reap it. A copy still running at the
    # deadline, or when collecting fails, is killed.
    chunks = []
    reaped = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"restored copy {pid} did not finish before the deadline")
            ready, _, _ = select.select([read_fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        _, wait_status = os.waitpid(pid, 0)
        reaped = True
    finally:
        os.close(read_fd)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)

    exit_code = os.waitstatus_to_exitcode(wait_status)
    if exit_code == _EXIT_SETUP_FAILED:
        raise AssertionError(f"restored copy {pid} could not be set up; see its stderr")
    if exit_code == _EXIT_HOOK_FAILED:
        raise AssertionError(f"an after-restore hook failed in restored copy {pid}; see its stderr")
    if exit_code == _EXIT_HOOK_TOO_SLOW:
        raise AssertionError(f"the after-restore hooks were too slow in restored copy {pid}; see its stderr")
    if exit_code == _EXIT_CALLBACK_FAILED:
        raise AssertionError(f"the callback failed in restored copy {pid}; see its stderr")
    if exit_code != 0:
        raise AssertionError(f"restored copy {pid} failed with exit code {exit_code}; see its stderr")
    return json.loads(b"".join(chunks))


def restore_copies(
    count: int,
    callback: t.Callable[[], t.Any],
    timeout: float = 40.0,
    hook_budget: float = DEFAULT_HOOK_BUDGET,
) -> list[t.Any]:
    """Restore the calling process count times and return what callback returned in each copy.

    Each copy runs the registered after-restore hooks and then callback, whose return value must
    be JSON-serializable. Copies run one at a time from the same snapshot state. See the module
    docstring for what callback may do.

    timeout bounds all copies together. The default leaves room inside the 60 second limit of
    pytest.mark.subprocess, so a hang is reported as a hung copy rather than a subprocess timeout.
    hook_budget bounds the after-restore hooks in each copy, in seconds.
    """
    if not SUPPORTED:
        raise RuntimeError(UNSUPPORTED_REASON)

    # Flush buffered output so the copies do not write it again.
    sys.stdout.flush()
    sys.stderr.flush()

    # Resolved before cloning, so a copy only has to make the call. The parent PID lets a copy
    # tell whether the test process died before the copy armed its parent-death signal.
    prctl = _libc_prctl()
    parent_pid = os.getpid()
    deadline = time.monotonic() + timeout
    results = []
    for _ in range(count):
        read_fd, write_fd = os.pipe()
        try:
            pid = _clone()
        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise
        if pid == 0:
            os.close(read_fd)
            _run_copy(write_fd, callback, prctl, parent_pid, hook_budget)
        os.close(write_fd)
        results.append(_collect(pid, read_fd, deadline))
    return results
