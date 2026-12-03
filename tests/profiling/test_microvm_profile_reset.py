from email import message_from_bytes
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import json
import os
import threading
from typing import cast

import pytest

from tests.profiling.collector import pprof_utils


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}


@pytest.fixture
def profile_uploads():
    uploads: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            # Telemetry is sent to the same agent URL.
            if self.path.startswith("/profiling/v1/input"):
                uploads.append((self.headers["Content-Type"], body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}", uploads
        finally:
            server.shutdown()
            thread.join()


def _upload_parts(content_type: str, body: bytes) -> dict[str, bytes]:
    message = message_from_bytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    return {str(part.get_filename()): cast(bytes, part.get_payload(decode=True)) for part in message.walk()}


@pytest.mark.parametrize("restore_fails", [False, True])
def test_first_profile_after_run_excludes_data_from_before_restore(
    restore_fails, profile_uploads, tmp_path, run_python_code_in_subprocess
):
    code = f"""
import time

from ddtrace.ext import SpanTypes
from ddtrace.internal import runtime
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
from ddtrace.profiling import profiler
from ddtrace.trace import tracer


def burn_cpu(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        sum(range(1000))


def before_snapshot():
    burn_cpu(1.0)


def while_paused():
    burn_cpu(1.0)


def after_restore():
    burn_cpu(1.0)


def request(resource):
    with tracer.trace("web.request", resource=resource, span_type=SpanTypes.WEB):
        pass


def fail():
    raise RuntimeError("resume failed")


p = profiler.Profiler()
p.start()

before_snapshot()
request("GET /before")
maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
while_paused()
request("GET /paused")

if {restore_fails}:
    get_native_runtime().after_fork_child = fail
restored_at = time.time_ns()
runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
after_restore()
request("GET /after")
p.stop()
print(restored_at)
"""
    url, uploads = profile_uploads
    env = os.environ.copy()
    env.update(MICROVM_ENV)
    env.update(DD_TRACE_AGENT_URL=url, DD_PROFILING_UPLOAD_INTERVAL="600")
    env.pop("DD_PROFILING_OUTPUT_PPROF", None)
    stdout, stderr, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, stderr
    restored_at = int(stdout.strip())

    assert len(uploads) == 1, "only the stop after /run uploads"
    parts = _upload_parts(*uploads[0])
    event = json.loads(parts["event.json"])
    assert event["endpoint_counts"] == {"GET /after": 1}, event
    pprof = tmp_path / "profile.pprof"
    pprof.write_bytes(parts["profile.pprof"])
    profile = pprof_utils.parse_profile(str(pprof))
    assert profile.time_nanos >= restored_at, (profile.time_nanos, restored_at)
    samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    assert pprof_utils.get_samples_with_function(profile, samples, "after_restore")
    assert not pprof_utils.get_samples_with_function(profile, samples, "before_snapshot")
    assert not pprof_utils.get_samples_with_function(profile, samples, "while_paused")


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_scheduler_stopped_before_run_is_not_reset() -> None:
    from unittest import mock

    from ddtrace.internal.datadog.profiling import ddup
    import ddtrace.internal.runtime as runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
    from ddtrace.profiling import scheduler

    sched = scheduler.Scheduler(interval=600)
    sched.start()
    sched.stop()
    last_export = sched._last_export

    with mock.patch.object(ddup, "reset") as reset:
        maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
        runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)

    reset.assert_not_called()
    assert sched._last_export == last_export


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_scheduler_flush_sends_nothing_while_paused() -> None:
    from unittest import mock

    from ddtrace.internal.datadog.profiling import ddup
    import ddtrace.internal.runtime as runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless._microvm_lifecycle import maybe_pause_for_snapshot
    from ddtrace.profiling import scheduler

    calls = []
    sched = scheduler.Scheduler(before_flush=lambda: calls.append("before_flush"), interval=600)
    with mock.patch.object(ddup, "upload", side_effect=lambda *args: calls.append("upload")):
        maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
        sched.flush()
        assert calls == []

        runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
        sched.flush()
        assert calls == ["before_flush", "upload"]
