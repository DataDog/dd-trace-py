import base64
import os

import pytest


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}


def _microvm_env():
    env = os.environ.copy()
    env.update(MICROVM_ENV)
    # Other tests in this suite can leave telemetry disabled in the environment.
    env["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "true"
    return env


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_ready_pauses_threads_and_run_resumes_them():
    import time

    from ddtrace.internal import periodic
    import ddtrace.internal.runtime as runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    ticks = []

    class Ticker(periodic.PeriodicService):
        def periodic(self):
            ticks.append(time.monotonic())

    def wait_for_ticks(count):
        deadline = time.monotonic() + 5
        while len(ticks) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return len(ticks) >= count

    ticker = Ticker(0.01)
    ticker.start()
    assert wait_for_ticks(1)

    lifecycle.maybe_pause_for_snapshot("GET", MICROVM_READY_HOOK_PATH)
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, "/other")
    assert not lifecycle.sends_paused()

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()
    paused_ticks = len(ticks)
    time.sleep(0.2)
    assert len(ticks) == paused_ticks, "periodic threads stay stopped while paused"

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()

    snapshot_runtime_id = runtime.get_runtime_id()
    runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
    assert not lifecycle.sends_paused()
    assert runtime.get_runtime_id() != snapshot_runtime_id
    assert wait_for_ticks(paused_ticks + 1), "periodic threads restart after /run"

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert not lifecycle.sends_paused(), "no /run follows a /ready after the restore"
    ticker.stop()


@pytest.mark.subprocess()
def test_ready_is_ignored_outside_microvm():
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert not lifecycle.sends_paused()


def _request_bodies(test_agent_session):
    return [(r["url"], base64.b64decode(r["body"])) for r in test_agent_session.requests()]


@pytest.mark.parametrize("pause", [True, False])
def test_paused_flush_shutdown_and_atexit_send_nothing(pause, test_agent_session, run_python_code_in_subprocess):
    code = f"""
from ddtrace.internal.runtime import get_runtime_id
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.trace import tracer

with tracer.trace("pre_ready", resource="pre_ready"):
    pass
telemetry_writer.app_started()
if {pause}:
    maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
tracer.flush()
telemetry_writer.app_shutdown()
tracer.shutdown()
print(get_runtime_id())
"""
    stdout, stderr, status, _ = run_python_code_in_subprocess(code, env=_microvm_env())
    assert status == 0, stderr
    runtime_id = stdout.strip().decode("utf-8")

    pre_ready_sent = any(b"pre_ready" in body for _, body in _request_bodies(test_agent_session))
    app_closing = [e for e in test_agent_session.get_events("app-closing") if e["runtime_id"] == runtime_id]
    if pause:
        assert not pre_ready_sent
        assert app_closing == []
    else:
        assert pre_ready_sent
        assert len(app_closing) == 1


@pytest.mark.parametrize("ready", [True, False])
def test_run_restores_under_new_identity_without_snapshot_data(
    ready, test_agent_session, run_python_code_in_subprocess
):
    """Nothing built before the snapshot reaches the agent, with or without /ready before /run.

    The /run refresh replaces the trace writer while its thread is stopped. The thread restarts in
    stopping state and runs the old writer's on_shutdown, which must not flush the old stats.
    """
    code = f"""
import time

from ddtrace.internal import runtime
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.trace import tracer

with tracer.trace("pre_ready", resource="pre_ready"):
    pass
telemetry_writer.app_started()
telemetry_writer.periodic(force_flush=True)
snapshot_runtime_id = runtime.get_runtime_id()
old_writer = tracer._span_aggregator.writer
if {ready}:
    maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    # Longer than the trace writer and telemetry heartbeat intervals.
    time.sleep(1.5)

runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
assert tracer._span_aggregator.writer is not old_writer

with tracer.trace("post_run", resource="post_run"):
    pass
print(snapshot_runtime_id, runtime.get_runtime_id())
"""
    env = _microvm_env()
    env["DD_TRACE_STATS_COMPUTATION_ENABLED"] = "true"
    env["DD_TELEMETRY_HEARTBEAT_INTERVAL"] = "0.5"
    stdout, stderr, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, stderr
    snapshot_runtime_id, runtime_id = stdout.strip().decode("utf-8").split()

    requests = _request_bodies(test_agent_session)
    assert not any(b"pre_ready" in body for _, body in requests)
    assert any(b"post_run" in body for url, body in requests if "/traces" in url)
    assert any(b"post_run" in body for url, body in requests if "/stats" in url)

    events = test_agent_session.get_events(filter_heartbeats=False)
    snapshot_events = [e for e in events if e["runtime_id"] == snapshot_runtime_id]
    assert [e for e in snapshot_events if e["request_type"] == "app-started"]
    assert [e for e in snapshot_events if e["request_type"] == "app-closing"] == []
    assert [e for e in events if e["runtime_id"] == runtime_id and e["request_type"] == "app-started"]


# Subprocess scripts below poll the test agent themselves, so they can assert while still paused.
AGENT_HELPERS = """
import base64
import json
import time

from ddtrace.internal.settings._agent import config as agent_config
from tests.utils import TestAgentClient


def telemetry_sends(token, runtime_id, request_type=None):
    agent = TestAgentClient(agent_config.trace_agent_url, token)
    bodies = [json.loads(base64.b64decode(r["body"])) for r in agent.requests() if "apmtelemetry" in r["url"]]
    return len(
        [
            b
            for b in bodies
            if b["runtime_id"] == runtime_id and request_type in (None, b["request_type"])
        ]
    )


def wait_for_telemetry_sends(token, runtime_id, count, request_type=None):
    deadline = time.monotonic() + 10
    while telemetry_sends(token, runtime_id, request_type) < count:
        assert time.monotonic() < deadline, (runtime_id, request_type, count)
        time.sleep(0.05)
"""


# err=None: Python warns on stderr about forking a multi-threaded process.
@pytest.mark.subprocess(env=MICROVM_ENV, err=None)
def test_fork_while_paused_keeps_parent_threads_stopped_and_resumes_child():
    import os
    import time

    from ddtrace.internal import periodic
    from ddtrace.internal import threads
    import ddtrace.internal.runtime as runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    ticks = []

    class Ticker(periodic.PeriodicService):
        def periodic(self):
            ticks.append(time.monotonic())

    def wait_for_ticks(count):
        deadline = time.monotonic() + 5
        while len(ticks) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return len(ticks) >= count

    ticker = Ticker(0.01)
    ticker.start()
    assert wait_for_ticks(1)

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    paused_ticks = len(ticks)
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        resumed = not lifecycle.sends_paused() and wait_for_ticks(paused_ticks + 1)
        os.write(write_fd, b"1" if resumed else b"0")
        os._exit(0)
    os.waitpid(pid, 0)
    assert os.read(read_fd, 1) == b"1", "a child forked while paused sends and runs its threads"
    assert lifecycle.sends_paused(), "the parent stays paused after the fork"
    # A fork restarts the parent's threads once ThreadRestartTimer's quiet period has passed.
    time.sleep(5 * threads.ThreadRestartTimer.__timeout__ / 1e9)
    assert len(ticks) == paused_ticks, "the fork does not restart the parent's periodic threads"

    snapshot_runtime_id = runtime.get_runtime_id()
    runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
    assert not lifecycle.sends_paused()
    assert runtime.get_runtime_id() != snapshot_runtime_id
    assert wait_for_ticks(paused_ticks + 1), "periodic threads restart after /run"
    ticker.stop()


@pytest.mark.parametrize("fork", ["os.fork", "libc.fork", "binding"])
def test_fork_while_paused_keeps_native_workers_paused(fork, test_agent_session, run_python_code_in_subprocess):
    """No native worker sends between a fork while paused and the end of the paused window.

    libc.fork runs only the native pthread_atfork handlers, as a uWSGI fork does, so no Python
    after-fork hook can pause the workers again. binding pauses and resumes the runtime the way
    the Celery integration does around its fork.
    """
    code = f"""
import ctypes
import os

{AGENT_HELPERS}
from ddtrace.internal import runtime
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
from ddtrace.internal.serverless._microvm_lifecycle import sends_paused
from ddtrace.internal.telemetry import telemetry_writer

token = {test_agent_session.token!r}
runtime_id = runtime.get_runtime_id()
telemetry_writer.app_started()
telemetry_writer.periodic(force_flush=True)
wait_for_telemetry_sends(token, runtime_id, telemetry_sends(token, runtime_id, "app-heartbeat") + 2, "app-heartbeat")

maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
paused_sends = telemetry_sends(token, runtime_id)
if {fork!r} == "binding":
    get_native_runtime().before_fork()
    get_native_runtime().after_fork_parent()
else:
    # The second fork runs while the runtime is already stopped by the first one.
    for _ in range(2):
        pid = ctypes.CDLL(None).fork() if {fork!r} == "libc.fork" else os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
# Five heartbeat intervals: a restarted worker would send in each of them.
time.sleep(1)
assert sends_paused()
assert telemetry_sends(token, runtime_id) == paused_sends, "no native send while paused"
"""
    env = _microvm_env()
    env["DD_TELEMETRY_HEARTBEAT_INTERVAL"] = "0.2"
    _, stderr, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, stderr


def test_fork_during_restore_leaves_native_workers_running(test_agent_session, run_python_code_in_subprocess):
    """A fork from a /run refresh callback must not leave the runtime the restore resumed paused."""
    code = f"""
import os

{AGENT_HELPERS}
from ddtrace.internal import runtime
from ddtrace.internal._runtime_id import on_runtime_identity_refresh
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
from ddtrace.internal.serverless._microvm_lifecycle import sends_paused
from ddtrace.internal.telemetry import telemetry_writer


def fork_during_refresh(_runtime_id):
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)


telemetry_writer.app_started()
maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
# Refresh callbacks run in set order, so the fork can come before or after the telemetry worker
# is rebuilt. Either way the rebuilt worker must run.
on_runtime_identity_refresh(fork_during_refresh)
runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
assert not sends_paused()
wait_for_telemetry_sends({test_agent_session.token!r}, runtime.get_runtime_id(), 1, "app-heartbeat")
"""
    env = _microvm_env()
    env["DD_TELEMETRY_HEARTBEAT_INTERVAL"] = "0.2"
    _, stderr, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, stderr


@pytest.mark.parametrize("error", ["exception", "panic"])
def test_failed_pause_still_restores(error, test_agent_session, run_python_code_in_subprocess):
    """/run without /ready pauses first. A pause that fails halfway still completes the restore."""
    code = f"""
{AGENT_HELPERS}
from ddtrace.internal import periodic
from ddtrace.internal import runtime
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
from ddtrace.internal.telemetry import telemetry_writer


class PanicException(BaseException):
    pass


PanicException.__module__ = "pyo3_runtime"


class Ticker(periodic.PeriodicService):
    def periodic(self):
        ticks.append(time.monotonic())


ticks = []
ticker = Ticker(0.01)
ticker.start()
telemetry_writer.app_started()

native_runtime = get_native_runtime()
pause = native_runtime.before_fork


def pause_then_fail():
    pause()
    raise RuntimeError("pause failed") if {error!r} == "exception" else PanicException("pause panicked")


native_runtime.before_fork = pause_then_fail
callbacks = []
lifecycle.on_before_restore(lambda: callbacks.append("before-restore"))
snapshot_runtime_id = runtime.get_runtime_id()
runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)

assert callbacks == ["before-restore"], "before-restore callbacks run after a failed pause"
assert runtime.get_runtime_id() != snapshot_runtime_id, "a failed pause still rotates the runtime ID"
assert not lifecycle.sends_paused(), "a failed pause does not leave sends paused"
lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
assert not lifecycle.sends_paused(), "the restore finished, so a later /ready is ignored"
# The rebuilt telemetry worker runs on the native runtime, so its heartbeats prove it resumed.
wait_for_telemetry_sends({test_agent_session.token!r}, runtime.get_runtime_id(), 1, "app-heartbeat")
paused_ticks = len(ticks)
deadline = time.monotonic() + 5
while len(ticks) == paused_ticks:
    assert time.monotonic() < deadline, "periodic threads restart"
    time.sleep(0.01)
ticker.stop()
"""
    env = _microvm_env()
    env["DD_TELEMETRY_HEARTBEAT_INTERVAL"] = "0.2"
    _, stderr, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, stderr
