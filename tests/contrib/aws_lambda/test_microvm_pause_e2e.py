"""A ddtrace-run WSGI app sends nothing from before the snapshot once /ready arrives, and reports under a new
runtime ID after /run.
"""

import base64
import http.client
import json
import os
import time

from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}

APP = """
import os
import sys
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIRequestHandler
from wsgiref.simple_server import make_server

from ddtrace.contrib.wsgi import DDWSGIMiddleware
from ddtrace.internal.runtime import get_runtime_id
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.trace import tracer


def app(environ, start_response):
    if environ["PATH_INFO"] == "/span":
        marker = parse_qs(environ["QUERY_STRING"])["marker"][0]
        tracer.current_root_span().set_tag("marker", marker)
        telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.TRACERS, "microvm.e2e", 1, tags=(("marker", marker),))
    # The platform's /ready and /run hooks get a plain 200 from the application.
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [get_runtime_id().encode()]


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


server = make_server("127.0.0.1", 0, DDWSGIMiddleware(app), handler_class=QuietHandler)
with open(sys.argv[1] + ".tmp", "w") as f:
    f.write(str(server.server_port))
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
server.serve_forever()
"""


def _app_env():
    env = os.environ.copy()
    env.update(MICROVM_ENV)
    env.update(
        {
            # Other tests in this suite can leave telemetry disabled in the environment.
            "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true",
            "DD_TELEMETRY_HEARTBEAT_INTERVAL": "0.5",
            "DD_TRACE_STATS_COMPUTATION_ENABLED": "true",
            "DD_TRACE_WRITER_INTERVAL_SECONDS": "0.2",
            "_DD_TRACE_STATS_WRITER_INTERVAL": "0.5",
        }
    )
    return env


def _call(port, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        assert response.status == 200, (method, path, response.status)
        return response.read().decode()
    finally:
        conn.close()


def _decoded(requests):
    return [(r["url"], base64.b64decode(r["body"])) for r in requests]


def _wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    return predicate()


def _telemetry_events(requests):
    events = []
    for url, body in _decoded(requests):
        if "apmtelemetry" not in url:
            continue
        payload = json.loads(body)
        batch = payload["payload"] if payload["request_type"] == "message-batch" else [payload]
        events.extend({"runtime_id": payload["runtime_id"], "request_type": e["request_type"]} for e in batch)
    return events


def test_ready_to_run_sends_nothing_from_the_snapshot(test_agent_session, python_process, tmp_path):
    port_file = tmp_path / "port"
    with python_process.start(APP, args=(str(port_file),), ddtrace_run=True, env=_app_env()) as app:
        app.wait_until(port_file.exists)
        port = int(port_file.read_text())

        snapshot_runtime_id = _call(port, "GET", "/span?marker=pre_ready")
        # Let the pre_ready trace, telemetry and stats go out, as they would before a real /ready.
        assert _wait_for(
            lambda: any(
                b"pre_ready" in body for url, body in _decoded(test_agent_session.requests()) if "/traces" in url
            )
        )
        _call(port, MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
        boundary = len(test_agent_session.requests())

        # Past the writer, stats and heartbeat intervals.
        time.sleep(2.0)
        assert len(test_agent_session.requests()) == boundary, "nothing is sent while paused"

        _call(port, MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
        runtime_id = _call(port, "GET", "/span?marker=post_run")
        assert runtime_id != snapshot_runtime_id

        def restored():
            after = test_agent_session.requests()[boundary:]
            decoded = _decoded(after)
            traces = any(b"post_run" in body for url, body in decoded if "/traces" in url)
            stats = any(runtime_id.encode() in body for url, body in decoded if "/stats" in url)
            started = any(
                e["runtime_id"] == runtime_id and e["request_type"] == "app-started" for e in _telemetry_events(after)
            )
            return traces and stats and started

        restored_in_time = _wait_for(restored)

    after = test_agent_session.requests()[boundary:]
    leaked = [url for url, body in _decoded(after) if b"pre_ready" in body or snapshot_runtime_id.encode() in body]
    assert leaked == []
    assert restored_in_time, [url for url, _ in _decoded(after)]
