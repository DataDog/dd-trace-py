import os
from pathlib import Path
import signal
import socketserver
import subprocess
import sys
from threading import Event
from threading import Thread
from typing import Any
from typing import Callable
from typing import Generator
from typing import Optional
from typing import cast

from _datadog_profiling import profiler as _profiler
import pytest

from ddtrace.profiling import profiler
from ddtrace.profiling.collector import _lock
from tests.profiling._profiler_helpers import install_recording_watchdog
from tests.subprocesstest import ManagedProcess
from tests.subprocesstest import PythonProcess


TESTING_GEVENT = os.getenv("DD_PROFILE_TEST_GEVENT") or False


@pytest.fixture(autouse=True)
def _reset_profiler_active_instance() -> Generator[None, None, None]:
    yield
    # The state lives on the datadog-profiling base class, so reset it there.
    _profiler.Profiler._active_instance = None
    _profiler.Profiler._exit_signal_handler = None


@pytest.mark.parametrize("pytorch_enabled", [False, True])
def test_lock_collectors_keep_their_tracer(pytorch_enabled: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    # Use a mock ModuleWatchdog to simulate the delayed import of threading/asyncio.
    # This is needed because in practice, when running the test suite, both threading and asyncio
    # have already been imported by the time the profiler starts.
    registered_hooks: list[tuple[str, Callable[[Any], None]]] = install_recording_watchdog(monkeypatch)[0]

    p = profiler.Profiler(_pytorch_collector_enabled=pytorch_enabled)
    # Hooks are armed on start, not at construction.
    p.start()
    try:
        for module, hook in registered_hooks:
            if module in ("threading", "asyncio"):
                hook(sys.modules[module])

        locks = [c for c in p._profiler._collectors if isinstance(c, _lock.LockCollector)]
        assert locks, "expected lock collectors"
        current_span = p._profiler.tracer.current_span
        missing = sorted({type(c).__name__ for c in locks if c.current_span != current_span})
        assert not missing, "lock collectors built without the tracer's current_span: %s" % missing
    finally:
        p.stop(flush=False)


@pytest.mark.subprocess(
    env=dict(DD_PROFILING_ENABLED="true"),
    err="Failed to load ddup module (mock failure message), disabling profiling\n",
)
def test_libdd_failure_telemetry_logging() -> None:
    """Test that libdd initialization failures log to telemetry. This mimics
    one of the two scenarios where profiling can be configured.
    1) using ddtrace-run with DD_PROFILING_ENABLED=true
    2) import ddtrace.profiling.auto
    """

    from unittest import mock

    with (
        mock.patch.multiple(
            "_ddtrace_native.profiling.ddup",
            failure_msg="mock failure message",
            is_available=False,
        ),
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.add_log") as mock_add_log,
    ):
        from ddtrace.internal.settings.profiling import config  # noqa:F401
        from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL

        mock_add_log.assert_called_once()
        call_args = mock_add_log.call_args
        assert call_args[0][0] == TELEMETRY_LOG_LEVEL.ERROR
        message = call_args[0][1]
        assert "Failed to load ddup module" in message
        assert "mock failure message" in message


@pytest.mark.subprocess(
    # We'd like to check the stderr, but it somehow leads to triggering the
    # upload code path on macOS
    err=None
)
def test_libdd_failure_telemetry_logging_with_auto() -> None:
    from unittest import mock

    with (
        mock.patch.multiple(
            "_ddtrace_native.profiling.ddup",
            failure_msg="mock failure message",
            is_available=False,
        ),
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.add_log") as mock_add_log,
    ):
        from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL
        import ddtrace.profiling.auto  # noqa: F401

        mock_add_log.assert_called_once()
        call_args = mock_add_log.call_args
        assert call_args[0][0] == TELEMETRY_LOG_LEVEL.ERROR
        message = call_args[0][1]
        assert "Failed to load ddup module" in message
        assert "mock failure message" in message


@pytest.mark.subprocess(
    env=dict(DD_PROFILING_ENABLED="true"),
    err="Failed to load stack module (mock failure message), disabling stack profiling\n",
)
def test_stack_failure_telemetry_logging() -> None:
    # Test that stack initialization failures log to telemetry. This is
    # mimicking the behavior of ddtrace-run, where the config is imported to
    # determine if profiling/stack is enabled

    from unittest import mock

    with (
        mock.patch.multiple(
            "_ddtrace_native.profiling.stack",
            failure_msg="mock failure message",
            is_available=False,
        ),
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.add_log") as mock_add_log,
    ):
        from ddtrace.internal.settings.profiling import config  # noqa: F401
        from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL

        mock_add_log.assert_called_once()
        call_args = mock_add_log.call_args
        assert call_args[0][0] == TELEMETRY_LOG_LEVEL.ERROR
        message = call_args[0][1]
        assert "Failed to load stack module" in message
        assert "mock failure message" in message


@pytest.mark.subprocess(
    # We'd like to check the stderr, but it somehow leads to triggering the
    # upload code path on macOS.
    err=None,
)
def test_stack_failure_telemetry_logging_with_auto() -> None:
    from unittest import mock

    with (
        mock.patch.multiple(
            "_ddtrace_native.profiling.stack",
            failure_msg="mock failure message",
            is_available=False,
        ),
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.add_log") as mock_add_log,
    ):
        from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL
        import ddtrace.profiling.auto  # noqa: F401

        mock_add_log.assert_called_once()
        call_args = mock_add_log.call_args
        assert call_args[0][0] == TELEMETRY_LOG_LEVEL.ERROR
        message = call_args[0][1]
        assert "Failed to load stack module" in message
        assert "mock failure message" in message


@pytest.mark.subprocess(err=None)
def test_profiling_auto_degrades_when_unavailable() -> None:
    """import ddtrace.profiling.auto must not crash when native extensions are missing."""
    import sys

    import ddtrace.profiling as profiling_pkg

    profiling_pkg.is_available = False
    profiling_pkg.failure_msg = "native extensions missing"
    sys.modules.pop("ddtrace.profiling.bootstrap.sitecustomize", None)
    sys.modules.pop("ddtrace.profiling.auto", None)

    import ddtrace.profiling.auto  # noqa: F401


@pytest.mark.subprocess(out="OK\n", err=None)
def test_profiling_auto_degrades_when_datadog_profiling_is_broken() -> None:
    """import ddtrace.profiling.auto must not raise when datadog-profiling is installed but fails to load."""
    import sys

    from ddtrace.internal.profiling import DATADOG_PROFILING_INSTALLED
    from ddtrace.internal.profiling import lifecycle
    import ddtrace.profiling as profiling_pkg

    assert DATADOG_PROFILING_INSTALLED
    assert profiling_pkg.is_available
    sys.modules.pop("ddtrace.internal.settings.profiling", None)
    sys.modules.pop("ddtrace.profiling.bootstrap.sitecustomize", None)
    sys.modules.pop("ddtrace.profiling.auto", None)
    # A None entry makes the settings import raise, as a broken install would.
    sys.modules["_datadog_profiling.settings"] = None  # type: ignore[assignment]

    import ddtrace.profiling.auto

    ddtrace.profiling.auto.start_profiler()
    assert lifecycle.current_profiler() is None
    print("OK")


@pytest.mark.subprocess(out="OK\n", err=lambda err: "The Datadog Profiler failed to start" in err)
def test_profiling_auto_logs_start_failure() -> None:
    """import ddtrace.profiling.auto logs a failure to start the profiler instead of raising it."""
    import sys

    from ddtrace.internal.profiling import lifecycle
    from ddtrace.internal.settings import profiling as profiling_settings

    config = profiling_settings.config

    class OldConfig:
        # A datadog-profiling release that predates the gc_time setting.
        def __getattr__(self, name: str) -> object:
            if name == "gc_time":
                raise AttributeError(name)
            return getattr(config, name)

    profiling_settings.config = OldConfig()  # type: ignore[assignment]
    sys.modules.pop("ddtrace.profiling.bootstrap.sitecustomize", None)
    sys.modules.pop("ddtrace.profiling.auto", None)

    import ddtrace.profiling.auto  # noqa: F401

    assert lifecycle.current_profiler() is None
    print("OK")


@pytest.mark.skipif(not TESTING_GEVENT, reason="gevent is not available")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_ENABLED="true",
    ),
    ddtrace_run=True,
    err=None,
)
def test_gevent_patched_when_ddtrace_run_is_used() -> None:
    import gevent
    import gevent.hub

    # NOTE: In this test (and the test_gevent_patched* tests below), we do not
    # assert on `gevent.Greenlet.__module__`. That check is brittle across gevent
    # internals/import aliasing and can fail even when gevent patching is active.
    # We instead assert on patched function entry points (e.g., `gevent.spawn`,
    # `gevent.wait`, `gevent.iwait`), and behavior is already covered by profiling
    # tests that validate gevent tasks are sampled.
    assert gevent.spawn.__module__ == "_datadog_profiling._gevent"
    assert gevent.spawn_later.__module__ == "_datadog_profiling._gevent"
    assert gevent.joinall.__module__ == "_datadog_profiling._gevent"
    assert gevent.wait.__module__ == "_datadog_profiling._gevent"
    assert gevent.iwait.__module__ == "_datadog_profiling._gevent"
    assert gevent.hub.spawn_raw.__module__ == "_datadog_profiling._gevent"


@pytest.mark.skipif(not TESTING_GEVENT, reason="gevent is not available")
@pytest.mark.subprocess(err=None)
def test_gevent_patched_when_profiling_auto() -> None:
    import gevent
    import gevent.hub

    assert gevent.spawn.__module__ != "_datadog_profiling._gevent"
    assert gevent.spawn_later.__module__ != "_datadog_profiling._gevent"
    assert gevent.joinall.__module__ != "_datadog_profiling._gevent"
    assert gevent.wait.__module__ != "_datadog_profiling._gevent"
    assert gevent.iwait.__module__ != "_datadog_profiling._gevent"
    assert gevent.hub.spawn_raw.__module__ != "_datadog_profiling._gevent"

    import ddtrace.profiling.auto  # noqa: F401

    assert gevent.spawn.__module__ == "_datadog_profiling._gevent"
    assert gevent.spawn_later.__module__ == "_datadog_profiling._gevent"
    assert gevent.joinall.__module__ == "_datadog_profiling._gevent"
    assert gevent.wait.__module__ == "_datadog_profiling._gevent"
    assert gevent.iwait.__module__ == "_datadog_profiling._gevent"
    assert gevent.hub.spawn_raw.__module__ == "_datadog_profiling._gevent"

    # (unreachable: _raise_default re-raises SIGTERM with SIG_DFL, killing the process)


def _returncode_after_sigterm_while_holding(python_process: PythonProcess, lock: str) -> Optional[int]:
    """Return the exit status of a profiled process sent SIGTERM while holding lock, or None if it hung."""
    code = (
        "import os, signal\n"
        "from ddtrace.profiling import profiler\n"
        "prof = profiler.Profiler()\n"
        "prof.start()\n"
        "assert profiler.Profiler._exit_signal_handler is not None, 'the exit signal handler is not installed'\n"
        f"with {lock}:\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
    )
    env = dict(
        os.environ,
        DD_TRACE_AGENT_URL="http://127.0.0.1:9",  # the final flush fails fast
        DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
        DD_REMOTE_CONFIGURATION_ENABLED="false",
    )
    try:
        # A healthy child exits in under 0.5 s, and under 1.5 s on a 2x oversubscribed host.
        return python_process(code, env=env, timeout=5).returncode
    except subprocess.TimeoutExpired:
        return None


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM not supported on Windows")
@pytest.mark.xfail(strict=True, raises=(), reason="the SIGTERM handler deadlocks on the endpoint counter lock")
def test_sigterm_terminates_while_main_thread_holds_endpoint_counts_lock(python_process: PythonProcess) -> None:
    returncode = _returncode_after_sigterm_while_holding(
        python_process, "prof._profiler.tracer._endpoint_call_counter_span_processor._endpoint_counts_lock"
    )
    if returncode is None:
        pytest.xfail("the process was still running 5 s after SIGTERM while holding the endpoint counter lock")
    assert returncode == -signal.SIGTERM, f"exit status {returncode}"

    # (unreachable: application_handler exits the process)

    # (unreachable: _raise_default re-raises SIGINT with SIG_DFL, killing the process)

    # (unreachable: application_handler exits the process)

    # (unreachable: application_handler exits the process)

    # (unreachable: application_handler exits the process)


@pytest.mark.subprocess(
    env=dict(DD_PROFILING_ENABLED="true"),
    ddtrace_run=True,
    err=None,
)
def test_auto_profiler_blocks_manual_start() -> None:
    """When DD_PROFILING_ENABLED=1 auto-starts a profiler, manually starting another one should log an error."""
    import logging
    import logging.handlers

    from ddtrace.profiling import bootstrap
    from ddtrace.profiling import profiler

    assert hasattr(bootstrap, "profiler"), "Auto profiler should have been started by ddtrace-run"
    assert profiler.Profiler._active_instance is not None

    logger = logging.getLogger("ddtrace.profiling.profiler")
    handler = logging.handlers.MemoryHandler(capacity=100)
    logger.addHandler(handler)

    p = profiler.Profiler()
    p.start()

    error_records = [r for r in handler.buffer if r.levelno >= logging.ERROR and "already running" in r.getMessage()]
    assert len(error_records) == 1, (
        f"Expected exactly one 'already running' error, got: {[r.getMessage() for r in handler.buffer]}"
    )

    assert profiler.Profiler._active_instance is bootstrap.profiler  # pyright: ignore[reportAttributeAccessIssue]


class _BlackHoleAgentHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        if b" /profiling/" in self.rfile.readline():
            cast(_BlackHoleAgent, self.server).upload_started.set()
        # Drain the request until the client goes away, and never reply.
        while self.rfile.read1(65536):
            pass


class _BlackHoleAgent(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _BlackHoleAgentHandler)
        self.upload_started = Event()


@pytest.fixture
def black_hole_agent() -> Generator[_BlackHoleAgent, None, None]:
    agent = _BlackHoleAgent()
    serve_thread = Thread(target=agent.serve_forever, daemon=True)
    serve_thread.start()
    try:
        yield agent
    finally:
        agent.shutdown()
        agent.server_close()
        serve_thread.join(timeout=5)


# Waits for stdin to close, which the test does once a profile upload is in flight, then exits or forks.
_UPLOAD_IN_FLIGHT_APP = """
import os
import sys
import time

from ddtrace.profiling import Profiler

Profiler().start()
sys.stdin.read()
if sys.argv[1] == "exit":
    sys.exit(0)
start = time.monotonic()
pid = os.fork()
if pid == 0:
    os._exit(0)
fork_seconds = time.monotonic() - start
os.waitpid(pid, 0)
with open(sys.argv[2] + ".tmp", "w") as f:
    f.write(str(fork_seconds))
os.replace(sys.argv[2] + ".tmp", sys.argv[2])
os._exit(0)
"""

# Uploads take up to DD_PROFILING_API_TIMEOUT_MS (30 s here) against the black-hole agent.
_UPLOAD_IN_FLIGHT_BUDGET_SECONDS = 5.0


def _upload_in_flight_env(agent: _BlackHoleAgent) -> dict[str, str]:
    return dict(
        os.environ,
        DD_TRACE_AGENT_URL="http://127.0.0.1:%d" % agent.server_address[1],
        DD_PROFILING_UPLOAD_INTERVAL="1",
        DD_PROFILING_API_TIMEOUT_MS="30000",
        DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
        DD_REMOTE_CONFIGURATION_ENABLED="false",
        DD_CRASHTRACKING_ENABLED="false",
    )


def _close_stdin_once_upload_in_flight(app: ManagedProcess, agent: _BlackHoleAgent) -> None:
    app.wait_until(agent.upload_started.is_set, timeout=30)
    assert app.process.stdin is not None
    app.process.stdin.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="fork test only on linux")
@pytest.mark.xfail(
    strict=True,
    raises=(),
    reason="the before-fork hook in ddtrace.internal.threads joins the profile Scheduler with no timeout, "
    "so os.fork() waits for the in-flight upload to time out",
)
def test_fork_does_not_wait_for_inflight_upload(
    black_hole_agent: _BlackHoleAgent, python_process: PythonProcess, tmp_path: Path
) -> None:
    fork_seconds_path = tmp_path / "fork_seconds"
    with python_process.start(
        _UPLOAD_IN_FLIGHT_APP,
        args=("fork", str(fork_seconds_path)),
        env=_upload_in_flight_env(black_hole_agent),
        stdin=subprocess.PIPE,
    ) as app:
        _close_stdin_once_upload_in_flight(app, black_hole_agent)
        try:
            result = app.wait(timeout=_UPLOAD_IN_FLIGHT_BUDGET_SECONDS)
        except subprocess.TimeoutExpired:
            app.process.kill()
            pytest.xfail(
                f"os.fork() had not returned {_UPLOAD_IN_FLIGHT_BUDGET_SECONDS} s after it was called during an upload"
            )

    result.check_returncode()
    assert float(fork_seconds_path.read_text()) < _UPLOAD_IN_FLIGHT_BUDGET_SECONDS


@pytest.mark.xfail(
    strict=True,
    raises=(),
    reason="Profiler._stop_service and the native _threads atexit hook join the profile Scheduler with no timeout, "
    "and the final flush is synchronous, so exit waits for the in-flight and final uploads to time out",
)
def test_exit_does_not_wait_for_inflight_upload(
    black_hole_agent: _BlackHoleAgent, python_process: PythonProcess
) -> None:
    with python_process.start(
        _UPLOAD_IN_FLIGHT_APP,
        args=("exit",),
        env=_upload_in_flight_env(black_hole_agent),
        stdin=subprocess.PIPE,
    ) as app:
        _close_stdin_once_upload_in_flight(app, black_hole_agent)
        try:
            result = app.wait(timeout=_UPLOAD_IN_FLIGHT_BUDGET_SECONDS)
        except subprocess.TimeoutExpired:
            app.process.kill()
            pytest.xfail(
                f"the process was still running {_UPLOAD_IN_FLIGHT_BUDGET_SECONDS} s after sys.exit(0) during an upload"
            )

    result.check_returncode()


@pytest.mark.skipif(not TESTING_GEVENT, reason="gevent is not available")
@pytest.mark.subprocess(
    env=dict(DD_PROFILING_ENABLED="true"),
    err=lambda stderr: "AssertionError" not in stderr,
)
def test_profiler_atexit_no_assertion_error_with_gevent() -> None:
    """Regression test: atexit callbacks must not raise AssertionError when
    gevent >= 26.4.0 is monkey-patched and the gevent hub is torn down before
    atexit runs (gevent/thread.py _set_greenlet assert glet is not None).
    """

    import time

    import gevent.monkey  # noqa: E402

    import ddtrace.auto  # noqa: F401, I001
    import ddtrace.profiling.auto  # noqa: F401

    gevent.monkey.patch_all()

    time.sleep(0.1)

    # We don't need to assert anything here, we only want to make sure the subprocess
    # runs (and exits) without raising an exception/crashing.


def test_unavailable_profiler_matches_real_interface() -> None:
    import inspect

    from ddtrace.profiling import _UnavailableProfiler
    from ddtrace.profiling.profiler import Profiler as RealProfiler

    # __init__ and __getattr__ are part of the callable contract callers rely
    # on (construction and attribute delegation), so include them alongside
    # public methods when comparing interfaces.
    interesting_dunders: set[str] = {"__init__", "__getattr__"}

    def _relevant_methods(cls: type) -> set[str]:
        return {
            name
            for name, _ in inspect.getmembers(cls, predicate=inspect.isfunction)
            if not name.startswith("_") or name in interesting_dunders
        }

    real_methods: set[str] = _relevant_methods(RealProfiler)
    stub_methods: set[str] = _relevant_methods(_UnavailableProfiler)
    assert real_methods == stub_methods, (
        f"Interface drift between Profiler and _UnavailableProfiler: "
        f"missing on stub={real_methods - stub_methods}, extra on stub={stub_methods - real_methods}"
    )

    for name in real_methods:
        real_sig: inspect.Signature = inspect.signature(getattr(RealProfiler, name))
        stub_sig: inspect.Signature = inspect.signature(getattr(_UnavailableProfiler, name))
        assert real_sig == stub_sig, f"Signature mismatch on {name}: real={real_sig}, stub={stub_sig}"


def test_unavailable_profiler_preserves_public_name() -> None:
    from ddtrace.profiling import _UnavailableProfiler
    from ddtrace.profiling.profiler import Profiler as RealProfiler

    Profiler: type[_UnavailableProfiler] = type("Profiler", (_UnavailableProfiler,), {})

    assert Profiler.__name__ == RealProfiler.__name__
    assert Profiler.__qualname__ == RealProfiler.__qualname__


def test_unavailable_profiler_raises_import_error() -> None:
    from ddtrace.profiling import _UnavailableProfiler

    _UnavailableProfiler._import_error = RuntimeError("native ext missing")
    try:
        with pytest.raises(ImportError) as excinfo:
            _UnavailableProfiler()
        assert isinstance(excinfo.value.__cause__, RuntimeError)

        # __init__ raises, so drive start/stop/__getattr__ against the class
        # using a bare instance created without calling __init__.
        bare: _UnavailableProfiler = _UnavailableProfiler.__new__(_UnavailableProfiler)
        with pytest.raises(ImportError):
            bare.start()
        with pytest.raises(ImportError):
            bare.stop()
        with pytest.raises(ImportError):
            bare.stop(flush=False)
        with pytest.raises(ImportError):
            _ = bare.status  # delegated attribute on the real Profiler
    finally:
        _UnavailableProfiler._import_error = None
