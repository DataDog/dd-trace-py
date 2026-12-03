from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import sys
import threading

import msgpack
import pytest


_MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1:123456789012:microvm-image:test"}
_RICH_ENV = {
    "DD_PROFILING_ENABLED": "true",
    "DD_APPSEC_ENABLED": "true",
    "DD_RUNTIME_METRICS_ENABLED": "true",
    "DD_LLMOBS_ENABLED": "true",
    "DD_LLMOBS_ML_APP": "deferred-start",
    "DD_LLMOBS_AGENTLESS_ENABLED": "false",
    "DD_FEATURE_FLAGS_ENABLED": "true",
}

# Boot as the MicroVM does: warmup request, /ready, snapshot, then /run (twice) and traffic.
_APP = """
import json
import os
import time
import urllib.request

{boot}
from ddtrace.internal import core
from ddtrace.internal.constants import WEB_REQUEST_STARTING_EVENT
from ddtrace.internal.runtime import get_runtime_id
from ddtrace.trace import tracer


def request(method, path):
    core.dispatch(WEB_REQUEST_STARTING_EVENT, (method, path))


def ddtrace_tasks():
    tasks = []
    for task in os.listdir("/proc/self/task"):
        try:
            tasks.append(open(f"/proc/self/task/{{task}}/comm").read())
        except FileNotFoundError:
            pass  # the thread exited after the listing
    # Python threads keep the process name; ddtrace's native threads and Tokio name theirs.
    return sorted(task.strip() for task in tasks if task != open("/proc/self/comm").read())


with tracer.trace("boot"):
    request("GET", "/warmup")
request("POST", "/aws/lambda-microvms/runtime/v1/ready")
deadline = time.monotonic() + 10
while ddtrace_tasks() and time.monotonic() < deadline:
    time.sleep(0.1)  # the boot-time scan of installed distributions ends on its own
boot = {{"tasks": ddtrace_tasks(), "runtime_id": get_runtime_id()}}
{before_run}
urllib.request.urlopen(os.environ["AGENT_URL"] + "/snapshot").read()

request("POST", "/aws/lambda-microvms/runtime/v1/run")
request("POST", "/aws/lambda-microvms/runtime/v1/run")
with tracer.trace("after.run"):
    {after_run}
print(json.dumps({{"boot": boot, "run_runtime_id": get_runtime_id(), "tasks": ddtrace_tasks()}}))
"""


@pytest.fixture
def microvm_agent():
    """A fake agent that records each request in arrival order and never forwards anything."""
    received = []

    class Agent(BaseHTTPRequestHandler):
        def _reply(self):
            received.append((self.path, self.rfile.read(int(self.headers.get("Content-Length") or 0))))
            body = b'{"rate_by_service": {}}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = _reply

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Agent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", received
    server.shutdown()


def _run_app(python_process, agent_url, env=None, boot="", before_run="", after_run="pass", ddtrace_run=True):
    code = _APP.format(boot=boot, before_run=before_run, after_run=after_run)
    full_env = {**_MICROVM_ENV, "AGENT_URL": agent_url, "DD_TRACE_AGENT_URL": agent_url, **(env or {})}
    full_env.setdefault("DD_TRACE_API_VERSION", "v0.4")
    out, err, status, _ = python_process(code, ddtrace_run=ddtrace_run, env=full_env)
    assert status == 0, err
    return json.loads(out.decode().splitlines()[-1]), err.decode()


def _split(received, mark="/snapshot"):
    """Split the agent's requests at a mark request: (requests before it, decoded payloads after it)."""
    index = [path for path, _ in received].index(mark)
    return received[:index], [_decode(path, body) for path, body in received[index + 1 :]]


def _decode(path, body):
    if path.endswith("/traces"):
        spans = [span for trace in msgpack.unpackb(body, strict_map_key=False) for span in trace]
        return "traces", [(span["name"], span.get("meta", {}).get("runtime-id")) for span in spans]
    if "telemetry" in path:
        payload = json.loads(body)
        events = payload["payload"] if payload["request_type"] == "message-batch" else [payload]
        return "telemetry", [(event["request_type"], payload["runtime_id"]) for event in events]
    return path, []


def _spans(payloads):
    return [span for kind, spans in payloads if kind == "traces" for span in spans]


def _telemetry_events(payloads):
    return [event for kind, events in payloads if kind == "telemetry" for event in events]


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/task")
@pytest.mark.parametrize("env", [{}, _RICH_ENV], ids=["default", "rich"])
@pytest.mark.parametrize(
    "ddtrace_run,boot", [(True, ""), (False, "import ddtrace.auto"), (False, "")], ids=["ddtrace-run", "auto", "manual"]
)
def test_a_microvm_starts_nothing_before_run_and_starts_once_on_run(
    python_process, microvm_agent, env, ddtrace_run, boot
):
    agent_url, received = microvm_agent
    result, _ = _run_app(python_process, agent_url, env, boot=boot, ddtrace_run=ddtrace_run)
    before, after = _split(received)

    assert result["boot"]["tasks"] == []
    assert before == []
    run_runtime_id = result["run_runtime_id"]
    assert run_runtime_id != result["boot"]["runtime_id"]
    assert result["tasks"], "nothing started on /run"
    # The span finished just before exit is flushed at exit, so the tracer atexit hook ran before the runtime's.
    assert _spans(after) == [("after.run", run_runtime_id)]
    events = _telemetry_events(after)
    assert [event for event, _ in events].count("app-started") == 1
    assert "app-closing" in [event for event, _ in events]
    assert {runtime_id for _, runtime_id in events} == {run_runtime_id}


@pytest.mark.subprocess(env={"AWS_LAMBDA_MICROVM_IMAGE_ARN": None})
def test_outside_a_microvm_a_deferred_step_runs_at_once():
    from ddtrace.internal.serverless import _deferred_start

    calls = []
    _deferred_start.defer_until_run(lambda: calls.append("now"))

    assert not _deferred_start.is_deferred()
    assert calls == ["now"]


@pytest.mark.subprocess(env=_MICROVM_ENV)
def test_a_microvm_runs_the_deferred_steps_once_after_the_identity_refresh():
    from ddtrace.internal.serverless import _deferred_start

    calls = []
    _deferred_start.defer_until_run(lambda: calls.append("first"))
    _deferred_start.defer_until_run(lambda: calls.append("second"))
    assert _deferred_start.is_deferred()
    assert calls == []

    _deferred_start.start(lambda: calls.append("refresh"))
    # A process forked after /run refreshes on its own /run, but nothing starts twice.
    _deferred_start.start(lambda: calls.append("child refresh"))
    _deferred_start.defer_until_run(lambda: calls.append("after start"))

    assert not _deferred_start.is_deferred()
    assert calls == ["refresh", "first", "second", "child refresh", "after start"]


@pytest.mark.subprocess(env=_MICROVM_ENV, err=None)
def test_a_failing_step_is_logged_and_does_not_stop_the_others():
    import logging

    from ddtrace.internal.serverless import _deferred_start

    class PanicException(BaseException):
        # What a Rust panic raises through PyO3.
        __module__ = "pyo3_runtime"

    def raise_error():
        raise RuntimeError("no writer")

    def panic():
        raise PanicException("native panic")

    records = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = records.append
    logging.getLogger("ddtrace.internal.serverless._deferred_start").addHandler(handler)

    calls = []
    _deferred_start.defer_until_run(panic)
    _deferred_start.defer_until_run(lambda: calls.append("started"))
    _deferred_start.start(raise_error)

    assert calls == ["started"]
    (record,) = records
    message = record.getMessage()
    assert "did not fully start on /run" in message
    assert "RuntimeError('no writer')" in message
    assert "PanicException('native panic')" in message


@pytest.mark.subprocess(env=_MICROVM_ENV)
def test_only_the_run_hook_starts_the_tracer_and_only_once():
    from ddtrace.internal import _runtime_id
    from ddtrace.internal.serverless import _deferred_start

    boot_runtime_id = _runtime_id.get_runtime_id()
    started_under = []
    _deferred_start.defer_until_run(lambda: started_under.append(_runtime_id.get_runtime_id()))

    _runtime_id.maybe_refresh_identity("POST", "/aws/lambda-microvms/runtime/v1/ready")
    _runtime_id.maybe_refresh_identity("GET", "/aws/lambda-microvms/runtime/v1/run")
    assert _deferred_start.is_deferred()
    assert started_under == []
    assert _runtime_id.get_runtime_id() == boot_runtime_id

    _runtime_id.maybe_refresh_identity("POST", "/aws/lambda-microvms/runtime/v1/run")
    run_runtime_id = _runtime_id.get_runtime_id()
    _runtime_id.maybe_refresh_identity("POST", "/aws/lambda-microvms/runtime/v1/run")

    assert not _deferred_start.is_deferred()
    assert run_runtime_id != boot_runtime_id
    assert started_under == [run_runtime_id]
    assert _runtime_id.get_runtime_id() == run_runtime_id


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/task")
def test_a_start_step_that_fails_on_run_is_reported_and_the_rest_starts(python_process, microvm_agent):
    agent_url, received = microvm_agent
    # Agentless LLM Observability needs an API key, so this enable() fails when /run runs it.
    before_run = "from ddtrace.llmobs import LLMObs\nLLMObs.enable(agentless_enabled=True)"
    result, err = _run_app(python_process, agent_url, {"DD_API_KEY": None}, before_run=before_run)
    before, after = _split(received)

    assert result["boot"]["tasks"] == []
    assert before == []
    assert "The tracer did not fully start on /run" in err
    assert "DD_API_KEY is required" in err
    assert _spans(after) == [("after.run", result["run_runtime_id"])]


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/task")
def test_trace_methods_bound_before_run_are_traced_after_run(python_process, microvm_agent):
    agent_url, received = microvm_agent
    # The name is bound at boot, before /run starts the tracer product.
    boot = "from colorsys import rgb_to_hls"
    result, _ = _run_app(
        python_process,
        agent_url,
        {"DD_TRACE_METHODS": "colorsys:rgb_to_hls"},
        boot=boot,
        after_run="rgb_to_hls(1, 0, 0)",
    )
    _, after = _split(received)

    # Child spans carry no runtime-id tag.
    assert sorted(_spans(after)) == [("after.run", result["run_runtime_id"]), ("trace.annotation", None)]


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/task")
def test_a_process_forked_before_run_waits_for_its_own_run(python_process, microvm_agent):
    agent_url, received = microvm_agent
    # The child is a clone that gets its own /run. The parent's /run comes after the child exited.
    before_run = """
pid = os.fork()
if pid == 0:
    child = {"tasks": ddtrace_tasks()}
    urllib.request.urlopen(os.environ["AGENT_URL"] + "/child-snapshot").read()
    request("POST", "/aws/lambda-microvms/runtime/v1/run")
    with tracer.trace("child.run"):
        pass
    child["runtime_id"] = get_runtime_id()
    print(json.dumps(child))
    raise SystemExit(0)
assert os.waitpid(pid, 0)[1] == 0
"""
    out, err, status, _ = python_process(
        _APP.format(boot="", before_run=before_run, after_run="pass"),
        ddtrace_run=True,
        env={**_MICROVM_ENV, "AGENT_URL": agent_url, "DD_TRACE_AGENT_URL": agent_url, "DD_TRACE_API_VERSION": "v0.4"},
    )
    assert status == 0, err
    child, parent = (json.loads(line) for line in out.decode().splitlines()[-2:])
    before_child_run, after_child_run = _split(received, "/child-snapshot")
    _, after_parent_run = _split(received)

    assert child["tasks"] == [] and parent["boot"]["tasks"] == []
    assert before_child_run == []
    assert ("child.run", child["runtime_id"]) in _spans(after_child_run)
    assert _spans(after_parent_run) == [("after.run", parent["run_runtime_id"])]
    assert len({parent["boot"]["runtime_id"], parent["run_runtime_id"], child["runtime_id"]}) == 3


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/task")
def test_init_api_calls_before_run_start_nothing_and_keep_working_after_run(python_process, microvm_agent):
    agent_url, received = microvm_agent
    before_run = """
from ddtrace.llmobs import LLMObs
from ddtrace.runtime import RuntimeMetrics

tracer.configure(compute_stats_enabled=True)
RuntimeMetrics.enable()
LLMObs.enable(ml_app="boot", agentless_enabled=False)


@tracer.wrap("wrapped")
def wrapped():
    pass
"""
    result, _ = _run_app(python_process, agent_url, before_run=before_run, after_run="wrapped()", ddtrace_run=False)
    before, after = _split(received)

    assert result["boot"]["tasks"] == []
    assert before == []
    assert {"RuntimeWorker", "LLMObsSpanWrite"} <= set(result["tasks"])
    assert sorted(_spans(after)) == [("after.run", result["run_runtime_id"]), ("wrapped", None)]
