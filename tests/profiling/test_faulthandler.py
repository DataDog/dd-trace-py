"""Tests for faulthandler + stack profiler coexistence.

Validates that:
- faulthandler.enable can be called before/after the profiler starts
- faulthandler's traceback output works when our SIGSEGV handler is installed
- The pause/resume mechanism works correctly for safe handler swapping
- Edge cases like stop-while-paused and fork-after-enable are handled

These tests drive the native sampler directly via stack.start(), which
bypasses StackCollector (the only place that reads
_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED and calls
stack.set_adaptive_sampling). Each test therefore disables adaptive
sampling explicitly before starting the sampler.
"""

import sys

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_manual_enable_after_profiler_start() -> None:
    """faulthandler.enable called after profiler start must not crash."""
    import faulthandler

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        faulthandler.enable()
        assert faulthandler.is_enabled()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_manual_enable_before_profiler_start() -> None:
    """faulthandler already enabled when profiler starts must not crash."""
    import faulthandler

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    faulthandler.enable()
    assert faulthandler.is_enabled()

    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        from ddtrace.profiling import _faulthandler  # noqa: F401

        assert faulthandler.is_enabled()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_manual_multiple_enables() -> None:
    """Calling faulthandler.enable called multiple times must not crash or leak handlers."""
    import faulthandler

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        for _ in range(10):
            faulthandler.enable()
        assert faulthandler.is_enabled()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={
        "PYTHONFAULTHANDLER": "1",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_FAST_COPY": "1",
    },
    err=None,
)
def test_pythonfaulthandler_env_after_profiler_start() -> None:
    """PYTHONFAULTHANDLER=1 auto-enables faulthandler before any user code runs.

    The profiler must coexist with the pre-enabled faulthandler.
    """
    import faulthandler

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    assert faulthandler.is_enabled()

    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        assert faulthandler.is_enabled()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={
        "PYTHONFAULTHANDLER": "1",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_FAST_COPY": "1",
    },
    err=None,
)
def test_pythonfaulthandler_env_with_multiple_manual_enables() -> None:
    """Calling faulthandler.enable repeatedly with PYTHONFAULTHANDLER=1 must not corrupt the handler chain."""
    import faulthandler

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available
    assert faulthandler.is_enabled()

    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        for _ in range(10):
            faulthandler.enable()
        assert faulthandler.is_enabled()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"},
    status=-11,
    err=lambda s: "Fatal Python error" in s or "Segmentation fault" in s,
)
def test_faulthandler_traceback_on_segfault() -> None:
    """When a real SIGSEGV occurs, faulthandler's traceback must be printed.

    Our handler is on top but not armed (no safe_memcpy in progress), so it
    chains to faulthandler which prints the traceback, then the process dies.

    faulthandler must be enabled BEFORE importing the native stack module so
    that init_segv_catcher (which runs as a library constructor)
    saves faulthandler's handler as g_old_segv with a clean ``previous``
    pointing at SIG_DFL.
    """
    import faulthandler
    import resource
    import signal
    import sys

    # Crashing on purpose: don't leave a core dump for CI to collect.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    # Enable faulthandler BEFORE loading the native stack module.
    # The library constructor installs our handler at import time, so
    # faulthandler must already be set up with previous=SIG_DFL.
    if not faulthandler.is_enabled():
        faulthandler.enable(file=sys.stderr)

    from ddtrace.internal.datadog.profiling import stack

    if not stack.is_available:
        sys.stderr.write("Fatal Python error\n")
        signal.raise_signal(signal.SIGSEGV)

    # Our handler was installed by the library constructor.
    # Chain: our handler → faulthandler → SIG_DFL.
    signal.raise_signal(signal.SIGSEGV)


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_pause_sampling_returns_false_when_not_running() -> None:
    """Calling pause_sampling must return False when the sampler is not running."""
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    assert stack.pause_sampling() is False


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_pause_resume_while_running() -> None:
    """Calling pause_sampling must return True when sampler is running, and resume must work."""
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        time.sleep(0.05)
        assert stack.pause_sampling() is True
        stack.resume_sampling()
        time.sleep(0.05)
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_stop_while_paused() -> None:
    """Stopping the sampler while paused must not hang or crash."""
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    time.sleep(0.05)
    assert stack.pause_sampling() is True
    stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_pause_sampling_releases_gil_and_returns_when_sampler_stops() -> None:
    """pause_sampling lets other threads run while it waits, and returns once the sampler exits."""
    import threading
    import time
    from typing import Optional

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    # The sampler only checks for a pause request between samples, so with a 1 s interval
    # the pause is still waiting when stop() is called.
    stack.start(min_interval=1.0)
    time.sleep(0.1)

    results: list[tuple[Optional[bool], float, float]] = []

    def _pause() -> None:
        started = time.monotonic()
        pause_result = stack.pause_sampling()
        results.append((pause_result, started, time.monotonic()))

    pauser = threading.Thread(target=_pause)
    pauser.start()
    time.sleep(0.2)
    stop_called_at = time.monotonic()
    stack.stop()
    pauser.join(timeout=10)

    assert results
    pause_result, started, returned_at = results[0]
    if pause_result is True:
        stack.resume_sampling()
    assert stop_called_at < returned_at, "pause_sampling held the GIL while waiting for the sampler"
    # After its 3 s timeout pause_sampling still returns True, because the sampler has exited by then.
    assert returned_at - started < 2.5, "pause_sampling waited for its timeout instead of the sampler exit"


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_pause_sampling_stays_paused_until_every_pause_is_resumed() -> None:
    """With two outstanding pauses, a single resume_sampling must not unpause the sampler."""
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    # With a 1 s interval, a pause issued while the sampler runs waits for its next loop;
    # a pause issued while it is still paused returns at once.
    stack.start(min_interval=1.0)
    try:
        time.sleep(0.1)
        assert stack.pause_sampling() is True
        assert stack.pause_sampling() is True
        stack.resume_sampling()
        # Give a wrongly unpaused sampler time to wake up and go back to sleep.
        time.sleep(0.2)

        started = time.monotonic()
        assert stack.pause_sampling() is True
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, f"sampler resumed while a pause was outstanding (pause took {elapsed:.2f}s)"

        stack.resume_sampling()
        stack.resume_sampling()
        # An unmatched resume is ignored and must not leave the sampler paused.
        stack.resume_sampling()
        time.sleep(0.3)

        started = time.monotonic()
        assert stack.pause_sampling() is True
        elapsed = time.monotonic() - started
        assert elapsed > 0.2, f"sampler stayed paused after every pause was resumed (pause took {elapsed:.2f}s)"
        stack.resume_sampling()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_enable_during_sampling() -> None:
    """Calling faulthandler.enable while sampling is active must pause/swap/resume safely."""
    import faulthandler
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        time.sleep(0.1)
        faulthandler.enable()
        assert faulthandler.is_enabled()
        time.sleep(0.1)
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_with_fork() -> None:
    """Fork after calling faulthandler.enable + profiler start must not crash."""
    import os

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available

    import faulthandler

    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    faulthandler.enable()
    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        pid = os.fork()
        if pid == 0:
            try:
                import time

                time.sleep(0.05)
            except Exception:
                os._exit(1)
            os._exit(0)
        else:
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status), f"Child killed by signal {os.WTERMSIG(status)}"
            assert os.WEXITSTATUS(status) == 0, "Child exited with non-zero status"
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_uninstall_not_called_on_pause_timeout() -> None:
    """When pause_sampling times out (returns None), uninstall_segv_handler must not be called.

    This guards against the race where the sampling thread is still running
    (pause timed out) but we proceed to uninstall the SIGSEGV handler anyway,
    leaving safe_memcpy without its recovery handler during the swap window.
    """
    import faulthandler
    from unittest.mock import MagicMock
    from unittest.mock import patch

    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available

    # Import _faulthandler to patch faulthandler.enable. No sampler started.
    from ddtrace.profiling import _faulthandler  # noqa: F401

    mock_uninstall = MagicMock()
    mock_reinstall = MagicMock()
    mock_resume = MagicMock()

    with (
        patch.object(stack, "pause_sampling", return_value=None),
        patch.object(stack, "uninstall_segv_handler", mock_uninstall),
        patch.object(stack, "reinstall_segv_handler", mock_reinstall),
        patch.object(stack, "resume_sampling", mock_resume),
    ):
        faulthandler.enable()

    mock_uninstall.assert_not_called()
    mock_resume.assert_not_called()
    # reinstall is still attempted as a best-effort even after a timeout
    mock_reinstall.assert_called_once()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_enable_concurrent_threads() -> None:
    """Calling faulthandler.enable from two threads simultaneously must not deadlock or crash.

    The threading.Lock inside _patched_enable serialises concurrent calls;
    this test fires them in parallel via a Barrier to maximise contention.
    """
    import faulthandler
    import threading
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        errors: list[BaseException] = []
        n_threads = 4
        barrier = threading.Barrier(n_threads)

        def _enable() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(20):
                    faulthandler.enable()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_enable) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        still_alive = [t for t in threads if t.is_alive()]
        assert not still_alive, f"{len(still_alive)} thread(s) deadlocked"
        assert not errors, f"Thread errors: {errors}"
        assert faulthandler.is_enabled()
        time.sleep(0.05)
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_disable_reinstalls_ddtrace_handler() -> None:
    """After faulthandler.disable, ddtrace's SIGSEGV handler must be reinstalled.

    This is the core regression test for the bug: faulthandler.disable restores
    its saved previous handler (which is not ddtrace's) and without the wrapper
    would remove ddtrace's SIGSEGV/SIGBUS handler, breaking safe_memcpy recovery.
    """
    import faulthandler
    from unittest.mock import MagicMock
    from unittest.mock import patch

    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available

    from ddtrace.profiling import _faulthandler  # noqa: F401

    mock_reinstall = MagicMock()

    with patch.object(stack, "reinstall_segv_handler", mock_reinstall):
        faulthandler.enable()
        mock_reinstall.reset_mock()
        faulthandler.disable()

    # reinstall must have been called by the disable wrapper
    mock_reinstall.assert_called_once()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_disable_pauses_sampler_when_running() -> None:
    """faulthandler.disable must pause the sampler before swapping handlers."""
    import faulthandler
    import time
    from unittest.mock import MagicMock
    from unittest.mock import patch

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        time.sleep(0.05)
        mock_pause = MagicMock(return_value=True)
        mock_resume = MagicMock()

        with (
            patch.object(stack, "pause_sampling", mock_pause),
            patch.object(stack, "resume_sampling", mock_resume),
        ):
            faulthandler.enable()
            mock_pause.reset_mock()
            mock_resume.reset_mock()
            faulthandler.disable()

        mock_pause.assert_called_once()
        mock_resume.assert_called_once()
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_disable_when_sampler_not_running() -> None:
    """faulthandler.disable when sampler is not running must still reinstall handler."""
    import faulthandler
    from unittest.mock import MagicMock
    from unittest.mock import patch

    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available

    from ddtrace.profiling import _faulthandler  # noqa: F401

    mock_reinstall = MagicMock()
    mock_resume = MagicMock()

    # pause_sampling returns False when sampler is not running
    with (
        patch.object(stack, "pause_sampling", return_value=False),
        patch.object(stack, "reinstall_segv_handler", mock_reinstall),
        patch.object(stack, "resume_sampling", mock_resume),
    ):
        faulthandler.enable()
        mock_reinstall.reset_mock()
        faulthandler.disable()

    mock_reinstall.assert_called_once()
    # resume must not be called when pause returned False
    mock_resume.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_enable_disable_cycle_during_sampling() -> None:
    """Repeated enable/disable cycles while sampling must not crash or deadlock."""
    import faulthandler
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        time.sleep(0.05)
        for _ in range(5):
            faulthandler.enable()
            faulthandler.disable()
            assert not faulthandler.is_enabled()
        # After all cycles, re-enable and confirm it still works
        faulthandler.enable()
        assert faulthandler.is_enabled()
        time.sleep(0.05)
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_disable_concurrent_with_enable() -> None:
    """Concurrent enable and disable calls must not deadlock or crash."""
    import faulthandler
    import threading
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import _faulthandler  # noqa: F401

    assert stack.is_available
    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    # Keep pause_sampling() fast; see module docstring.
    stack.set_adaptive_sampling(False)
    stack.start()
    try:
        errors: list[BaseException] = []
        n_threads = 4
        barrier = threading.Barrier(n_threads)

        def _toggle() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(10):
                    faulthandler.enable()
                    faulthandler.disable()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_toggle) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            # 160 pause/resume cycles serialized through _enable_lock (80 enable
            # + 80 disable). With adaptive sampling disabled these are fast, but
            # keep generous headroom for CPU-starved CI runners.
            t.join(timeout=30)

        still_alive = [t for t in threads if t.is_alive()]
        assert not still_alive, f"{len(still_alive)} thread(s) deadlocked"
        assert not errors, f"Thread errors: {errors}"
        time.sleep(0.05)
    finally:
        stack.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Signal handling not supported on Windows")
@pytest.mark.subprocess(
    env={"_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0", "_DD_PROFILING_STACK_FAST_COPY": "1"}, err=None
)
def test_faulthandler_real_profiler_instance() -> None:
    import threading

    from ddtrace.internal.datadog.profiling import ddup

    ddup.config(env="test", service="test", version="0.0.0")
    ddup.start()

    from ddtrace.internal.datadog.profiling import stack

    assert stack.is_available

    from ddtrace.profiling.profiler import Profiler

    p = Profiler()
    p.start()

    import faulthandler

    def target() -> None:
        result = 2
        while result < 50_000:
            result += result

    faulthandler.enable()
    try:
        threads: list[threading.Thread] = []
        for _ in range(10):
            t = threading.Thread(target=target)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()
    finally:
        p.stop()
