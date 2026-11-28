"""Calls made while a MicroVM is paused for its snapshot return promptly and send nothing.

/ready pauses the native workers. A call that waits on one of them (TelemetryWorker.flush,
NativeTraceBuffer.flush, a synchronous export) would hold the request until the snapshot.
"""

import base64
import json
import os
import socket

import pytest


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}

# The waits these calls must skip are at least 1 s: NativeTraceBuffer.flush and synchronous exports
# are bounded by the agent timeout, floored at 1 s, and TelemetryWorker.flush has no bound. A gated
# call costs microseconds. 50 ms sits 20x under the shortest wait and leaves room for a loaded CI
# machine, and the per-call ceiling still catches a wait that only the first call hits.
MEDIAN_BOUND_S = 0.05
CALL_CEILING_S = 0.5

WRITERS = {
    "native_writer": {},
    "native_trace_buffer": {"_DD_TRACE_NATIVE_BUFFER_ENABLED": "true"},
}

# Runs in the child. agent_requests() lists what this test session's agent received, in arrival order.
CHILD_PRELUDE = """
import http.client
import json
import os
import time
import urllib.parse

from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.metrics import get_metric_recorder
from ddtrace.trace import tracer


def agent_requests():
    headers = dict(h.split(":", 1) for h in os.environ["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"].split(","))
    query = urllib.parse.urlencode({"test_session_token": headers["X-Datadog-Test-Session-Token"]})
    url = urllib.parse.urlparse(agent_config.trace_agent_url)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        conn.request("GET", "/test/session/requests?" + query)
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def pause():
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()


assert telemetry_writer.enable()
"""

# Each probe is (prepare, call, cleanup): prepare's result is call's argument, and call's result is
# cleanup's argument. Only call is timed.
PROBES = {
    "tracer.start_span": ("None", "tracer.start_span('probe')", "arg.finish()"),
    "span.finish": ("tracer.start_span('probe')", "arg.finish()", "None"),
    "telemetry_writer.add_count_metric": (
        "None",
        "telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.TRACERS, 'microvm.probe', 1)",
        "None",
    ),
    "MetricRecorder.add": ("recorder", "arg.add()", "None"),
    "tracer.flush": ("tracer.start_span('probe').finish()", "tracer.flush()", "None"),
    # TraceWriter.flush_queue is what span finishes call in sync mode and what writer retirement
    # calls. For NativeTraceBuffer it is NativeTraceBuffer.flush.
    "writer.flush_queue": (
        "tracer.start_span('probe').finish()",
        "tracer._span_aggregator.writer.flush_queue()",
        "None",
    ),
    # The only caller of TelemetryWorker.flush. CI Visibility and ddtrace.testing call it per test.
    "telemetry_writer.periodic(force_flush=True)": (
        "None",
        "telemetry_writer.periodic(force_flush=True)",
        "None",
    ),
}

PROBE_CODE = """
recorder = get_metric_recorder(TELEMETRY_NAMESPACE.TRACERS, "microvm.recorder")


def run_probe():
    arg = {prepare}
    started = time.monotonic()
    arg = {call}
    elapsed = time.monotonic() - started
    {cleanup}
    return elapsed


unpaused = [run_probe() for _ in range(3)]
tracer.flush()
telemetry_writer.periodic(force_flush=True)
pause()
boundary = len(agent_requests())
paused = [run_probe() for _ in range(5)]
still_paused = lifecycle.sends_paused()
print(json.dumps({{"unpaused": unpaused, "paused": paused, "boundary": boundary, "still_paused": still_paused}}))
"""


def _child_env(**extra):
    env = os.environ.copy()
    env.update(MICROVM_ENV)
    # Other tests in this suite can leave telemetry disabled in the environment.
    env["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "true"
    env.update(extra)
    return env


def _run(run_python_code_in_subprocess, code, env):
    stdout, stderr, status, _ = run_python_code_in_subprocess(CHILD_PRELUDE + code, env=env, timeout=30)
    assert status == 0, stderr.decode()
    return json.loads(stdout.strip().splitlines()[-1])


def _bodies(requests):
    return [base64.b64decode(r["body"]) for r in requests]


@pytest.mark.parametrize("probe", PROBES, ids=list(PROBES))
@pytest.mark.parametrize("writer", WRITERS, ids=list(WRITERS))
def test_paused_call_returns_promptly_and_sends_nothing(
    writer, probe, test_agent_session, run_python_code_in_subprocess
):
    prepare, call, cleanup = PROBES[probe]
    code = PROBE_CODE.format(prepare=prepare, call=call, cleanup=cleanup)
    result = _run(run_python_code_in_subprocess, code, _child_env(**WRITERS[writer]))

    paused = sorted(result["paused"])
    assert paused[len(paused) // 2] < MEDIAN_BOUND_S, result
    assert paused[-1] < CALL_CEILING_S, result
    assert result["still_paused"]
    # The process exits paused, so this also covers the atexit paths.
    after_pause = test_agent_session.requests()[result["boundary"] :]
    assert [r["url"] for r in after_pause] == []


SYNC_CODE = """
assert tracer._span_aggregator.writer._sync_mode, tracer._span_aggregator.writer

with tracer.trace("sync_running"):
    pass
pause()
boundary = len(agent_requests())
started = time.monotonic()
with tracer.trace("sync_paused"):
    pass
elapsed = time.monotonic() - started
time.sleep(0.5)
print(json.dumps({"elapsed": elapsed, "boundary": boundary}))
"""

# The Lambda extension check reads the filesystem, so report the extension as installed while
# ddtrace builds its writer. Every other path keeps its real answer.
SYNC_PRELUDE = """
import os.path
from unittest import mock

real_exists = os.path.exists
with mock.patch("os.path.exists", side_effect=lambda p: p == "/opt/extensions/datadog-agent" or real_exists(p)):
    from ddtrace.trace import tracer
"""


@pytest.mark.parametrize("writer", WRITERS, ids=list(WRITERS))
def test_paused_sync_mode_span_finish_returns_promptly_and_sends_nothing(
    writer, test_agent_session, run_python_code_in_subprocess
):
    env = _child_env(AWS_LAMBDA_FUNCTION_NAME="microvm-sync-mode", **WRITERS[writer])
    stdout, stderr, status, _ = run_python_code_in_subprocess(
        SYNC_PRELUDE + CHILD_PRELUDE + SYNC_CODE, env=env, timeout=30
    )
    assert status == 0, stderr.decode()
    result = json.loads(stdout.strip().splitlines()[-1])

    requests = test_agent_session.requests()
    assert any(b"sync_running" in body for body in _bodies(requests[: result["boundary"]])), "sync send works"
    assert result["elapsed"] < MEDIAN_BOUND_S, result
    assert [r["url"] for r in requests[result["boundary"] :]] == []
    assert not any(b"sync_paused" in body for body in _bodies(requests))


NOTHING_SENT_CODE = """
import socket
import sys

import ddtrace.internal.runtime.runtime_metrics as runtime_metrics

runtime_metrics.DEFAULT_RUNTIME_METRICS_INTERVAL = 0.2
runtime_metrics.RuntimeWorker.enable()
recorder = get_metric_recorder(TELEMETRY_NAMESPACE.TRACERS, "microvm.recorder")


def activity(marker):
    with tracer.trace(marker, resource=marker):
        pass
    telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.TRACERS, "microvm." + marker, 1)
    recorder.add()


activity("before_pause")
# Past the runtime metrics, writer, heartbeat and stats intervals, so each channel sends once.
time.sleep(1.0)
pause()
statsd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
statsd.sendto(b"microvm.test.boundary:1|c", ("127.0.0.1", int(sys.argv[1])))
boundary = len(agent_requests())
# Four times the longest shortened interval, with work for every channel to send.
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline:
    activity("while_paused")
    time.sleep(0.1)
print(json.dumps({"boundary": boundary}))
"""


@pytest.fixture
def dogstatsd():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    try:
        yield sock
    finally:
        sock.close()


def _drain(sock):
    packets = []
    while True:
        try:
            packets.append(sock.recv(65535))
        except BlockingIOError:
            return packets


@pytest.mark.parametrize("writer", WRITERS, ids=list(WRITERS))
def test_nothing_reaches_the_agent_while_paused(writer, test_agent_session, run_python_code_in_subprocess, dogstatsd):
    port = dogstatsd.getsockname()[1]
    env = _child_env(
        DD_DOGSTATSD_URL=f"udp://127.0.0.1:{port}",
        DD_RUNTIME_METRICS_RUNTIME_ID_ENABLED="true",
        DD_TELEMETRY_HEARTBEAT_INTERVAL="0.5",
        DD_TRACE_STATS_COMPUTATION_ENABLED="true",
        DD_TRACE_WRITER_INTERVAL_SECONDS="0.2",
        _DD_TRACE_STATS_WRITER_INTERVAL="0.5",
        **WRITERS[writer],
    )
    stdout, stderr, status, _ = run_python_code_in_subprocess(
        CHILD_PRELUDE + NOTHING_SENT_CODE, args=(str(port),), env=env, timeout=30
    )
    assert status == 0, stderr.decode()
    boundary = json.loads(stdout.strip().splitlines()[-1])["boundary"]

    requests = test_agent_session.requests()
    before, after = requests[:boundary], requests[boundary:]
    assert any("/traces" in r["url"] for r in before), "trace channel works before the pause"
    assert any("apmtelemetry" in r["url"] for r in before), "telemetry channel works before the pause"
    assert [r["url"] for r in after] == []

    packets = b"\n".join(_drain(dogstatsd)).split(b"\n")
    marker = packets.index(b"microvm.test.boundary:1|c")
    assert any(p.startswith(b"runtime.python.") for p in packets[:marker]), "runtime metrics work before the pause"
    assert packets[marker + 1 :] == []
