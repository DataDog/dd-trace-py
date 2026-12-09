import asyncio
from io import BufferedRandom
import json
import os
import signal
import subprocess
import tempfile
import time
from types import SimpleNamespace
from typing import Any
from typing import cast
from unittest import mock

from azure.durable_functions.orchestrator import Orchestrator
from azure.functions import OrchestrationContext
import pytest
import requests

from ddtrace import config
from ddtrace.constants import SPAN_KIND
import ddtrace.contrib  # noqa: F401
from ddtrace.contrib.internal.azure_durable_functions.patch import patched_get_current_activity_context
from ddtrace.contrib.internal.azure_durable_functions.patch import patched_legacy_post_async_request
from ddtrace.contrib.internal.azure_functions import shared as azure_functions_shared
from ddtrace.contrib.internal.azure_functions._worker import _run_sync_with_context
from ddtrace.contrib.internal.azure_functions.shared import _context_from_carrier
from ddtrace.contrib.internal.azure_functions.shared import patched_get_functions
from ddtrace.contrib.internal.azure_functions.shared import wrap_durable_trigger
from ddtrace.contrib.internal.azure_functions.shared import wrap_orchestration_trigger
from ddtrace.contrib.internal.trace_utils import int_service
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.constants import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.schema import schematize_cloud_faas_operation
from tests.utils import TracerSpanContainer
from tests.utils import override_global_config
from tests.utils import scoped_tracer
from tests.webclient import Client


DEFAULT_HEADERS = {"User-Agent": "python-httpx/x.xx.x"}
# HTTP routes defined in azure_function_app/function_app.py.
AZURE_FUNCTION_ROUTES = ("/api/startactivity", "/api/startfailedactivity", "/api/startentity")


def _read_log(log_file: BufferedRandom) -> str:
    return os.pread(log_file.fileno(), os.fstat(log_file.fileno()).st_size, 0).decode("utf-8", errors="replace")


def _wait_for_function_routes(log_file: BufferedRandom) -> None:
    missing = AZURE_FUNCTION_ROUTES
    for _ in range(100):
        stdout = _read_log(log_file)
        missing = tuple(route for route in AZURE_FUNCTION_ROUTES if route not in stdout)
        if not missing:
            return
        time.sleep(0.1)
    raise TimeoutError(
        "Azure Functions host did not finish indexing the durable function routes, missing: %s" % ", ".join(missing)
    )


@pytest.fixture
def azure_functions_client(request):
    env_vars = getattr(request, "param", {})

    # Copy the env to get the correct PYTHONPATH and such
    # from the virtualenv.
    env = os.environ.copy()
    env.update(env_vars)

    port = 7072
    env["AZURE_FUNCTIONS_TEST_PORT"] = str(port)
    env["DD_TRACE_STATS_COMPUTATION_ENABLED"] = "False"  # disable stats computation to avoid potential flakes in tests
    env["DD_TRACE_WRITER_INTERVAL_SECONDS"] = "0.1"

    token = f"{request.node.name}-{os.getpid()}-{time.time_ns()}"
    agent_url = env["DD_TRACE_AGENT_URL"].rstrip("/")
    response = requests.get(f"{agent_url}/test/session/start", params={"test_session_token": token}, timeout=5)
    response.raise_for_status()
    additional_headers = env.get("_DD_TRACE_WRITER_ADDITIONAL_HEADERS", "")
    separator = "," if additional_headers else ""
    env["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"] = f"{additional_headers}{separator}X-Datadog-Test-Session-Token:{token}"

    # Use temp files instead of PIPE to capture logs without deadlocking when func is verbose.
    stdout_log = tempfile.TemporaryFile(mode="w+b")
    stderr_log = tempfile.TemporaryFile(mode="w+b")

    # webservers might exec or fork into another process, so we need to os.setsid() to create a process group
    # (all of which will listen to signals sent to the parent) so that we can kill the whole application.
    proc = subprocess.Popen(
        ["func", "start", "--port", str(port)],
        stdout=stdout_log,
        stderr=stderr_log,
        close_fds=True,
        env=env,
        preexec_fn=os.setsid,
        cwd=os.path.join(os.path.dirname(__file__), "azure_function_app"),
    )
    try:
        client = Client(f"http://0.0.0.0:{port}")
        # Wait for the server to start up. The host answers / with 200 before it has
        # indexed the function routes, so also wait for the routes in its stdout.
        try:
            client.wait(delay=0.5)
            _wait_for_function_routes(stdout_log)
        except Exception as e:
            raise TimeoutError(
                "Azure Functions host failed to start\n======STDOUT=====%s\n\n======STDERR=====%s\n"
                % (_read_log(stdout_log), _read_log(stderr_log))
            ) from e
        yield client, token
        try:
            client.get_ignored("/shutdown")
        except Exception:
            pass
        # At this point the traces have been sent to the test agent
        # but the test agent hasn't necessarily finished processing
        # the traces (race condition) so wait just a bit for that
        # processing to complete.
        time.sleep(1)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        stdout_log.close()
        stderr_log.close()


def _wait_for_durable_completion(client: Client, response) -> None:
    if response.status_code == 200:
        return

    assert response.status_code == 202
    payload = response.json()
    status_url = payload.get("statusQueryGetUri")
    assert status_url

    for _ in range(20):
        status_response = client.get(status_url, timeout=5)
        if status_response.status_code == 200:
            status_payload = status_response.json()
            if status_payload.get("runtimeStatus") == "Completed":
                return
        time.sleep(0.5)

    pytest.fail("Durable orchestration did not complete before timeout")


def _wait_for_durable_spans(token: str, expected_resources: set[str]) -> list[list[dict[str, Any]]]:
    agent_url = os.environ["DD_TRACE_AGENT_URL"].rstrip("/")
    for _ in range(50):
        response = requests.get(f"{agent_url}/test/session/traces", params={"test_session_token": token}, timeout=1)
        response.raise_for_status()
        traces = cast(list[list[dict[str, Any]]], response.json())
        resources = {span["resource"] for trace in traces for span in trace}
        if expected_resources <= resources:
            return traces
        time.sleep(0.1)

    pytest.fail(f"Did not receive durable spans {expected_resources - resources}")
    raise AssertionError


def _span_by_resource(traces: list[list[dict[str, Any]]], resource: str) -> dict[str, Any]:
    spans = [span for trace in traces for span in trace if span["resource"] == resource]
    assert len(spans) == 1
    return spans[0]


def test_legacy_durable_client_forces_w3c_headers(monkeypatch):
    request = {}

    class Response:
        status = 202

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def json(self, content_type=None):
            return {"id": "instance"}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        def post(self, url, **kwargs):
            request.update(url=url, **kwargs)
            return Response()

    monkeypatch.setattr("ddtrace.contrib.internal.azure_durable_functions.patch.aiohttp.ClientSession", Session)

    async def invoke():
        with scoped_tracer() as tracer:
            with tracer.trace("http.request"):
                result = await patched_legacy_post_async_request(
                    lambda *_args, **_kwargs: None, None, ("http://durable/orchestrators/sample", "input"), {}
                )
        return result

    assert asyncio.run(invoke()) == [202, {"id": "instance"}]
    assert request["json"] == "input"
    assert request["headers"]["traceparent"].startswith("00-")


@pytest.mark.parametrize(
    "func_name, trigger_name, context_name",
    [
        ("sample_activity", "Activity", "azure.durable_functions.patched_activity"),
        ("sample_entity", "Entity", "azure.durable_functions.patched_entity"),
    ],
)
def test_trigger_wrapper(func_name, trigger_name, context_name):
    with scoped_tracer() as tracer:

        def trigger_func():
            return "ok"

        wrapped = wrap_durable_trigger(
            trigger_func,
            func_name,
            trigger_name,
            context_name,
        )
        assert wrapped() == "ok"

        spans = TracerSpanContainer(tracer).pop()
        assert len(spans) == 1
        span = spans[0]

        expected_name = schematize_cloud_faas_operation(
            "azure.functions.invoke", cloud_provider="azure", cloud_service="functions"
        )
        assert span.name == expected_name
        assert span.service == int_service(None, config.azure_functions)
        assert span.resource == f"{trigger_name} {func_name}"
        assert span.span_type == SpanTypes.SERVERLESS
        assert span.get_tag("aas.function.name") == func_name  # codespell:ignore
        assert span.get_tag("aas.function.trigger") == trigger_name  # codespell:ignore
        assert span.get_tag(SPAN_KIND) == SpanKind.INTERNAL


def test_durable_trigger_continues_http_trace_across_invocations():
    with scoped_tracer() as tracer:
        with tracer.trace("http.request") as http_span:
            traceparent, tracestate = patched_get_current_activity_context(lambda: (None, None), None, (), {})

        assert traceparent is not None
        carrier = {"traceparent": traceparent}
        if tracestate is not None:
            carrier["tracestate"] = tracestate

        invocation_context = SimpleNamespace(
            trace_context=SimpleNamespace(trace_parent=carrier["traceparent"], trace_state=carrier.get("tracestate"))
        )

        def invoke_trigger(*_):
            wrapped = wrap_durable_trigger(
                lambda: "ok",
                "sample_activity",
                "Activity",
                "azure.durable_functions.patched_activity",
            )
            return wrapped()

        assert _run_sync_with_context(invoke_trigger, None, ("invocation-id", invocation_context), {}) == "ok"

        spans = TracerSpanContainer(tracer).pop()
        activity_span = next(span for span in spans if span.resource == "Activity sample_activity")
        assert activity_span.trace_id == http_span.trace_id
        assert activity_span.parent_id == http_span.span_id


def test_durable_trigger_preserves_propagated_keep_when_host_clears_sampled_flag():
    carrier = {
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00",
        "tracestate": "dd=s:2",
    }
    invocation_context = SimpleNamespace(
        trace_context=SimpleNamespace(trace_parent=carrier["traceparent"], trace_state=carrier["tracestate"])
    )
    with scoped_tracer() as tracer:

        def invoke_trigger(*_):
            wrapped = wrap_durable_trigger(
                lambda: "ok",
                "sample_activity",
                "Activity",
                "azure.durable_functions.patched_activity",
            )
            return wrapped()

        assert _run_sync_with_context(invoke_trigger, None, ("invocation-id", invocation_context), {}) == "ok"
        span = TracerSpanContainer(tracer).pop()[0]
        assert span.context.sampling_priority == 2


@pytest.mark.parametrize(
    "traceparent,tracestate,expected_priority",
    [
        ("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01", "dd=s:1", 1),
        ("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00", "dd=s:-1", -1),
        ("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00", "other=vendor", 0),
    ],
)
def test_durable_context_preserves_non_conflicting_sampling_decisions(traceparent, tracestate, expected_priority):
    context = _context_from_carrier({"traceparent": traceparent, "tracestate": tracestate})

    assert context is not None
    assert context.sampling_priority == expected_priority


def test_durable_context_preserves_sampling_decision_maker_when_restoring_keep():
    context = _context_from_carrier(
        {
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00",
            "tracestate": "dd=s:2;t.dm:-3",
        }
    )

    assert context is not None
    assert context.sampling_priority == 2
    assert context._meta[SAMPLING_DECISION_TRACE_TAG_KEY] == "-3"


def test_durable_context_does_not_reparse_sampled_traceparent(monkeypatch):
    calls = 0
    get_traceparent_values = azure_functions_shared._TraceContext._get_traceparent_values

    def count_traceparent_values(*args, **kwargs):
        nonlocal calls
        calls += 1
        return get_traceparent_values(*args, **kwargs)

    monkeypatch.setattr(azure_functions_shared._TraceContext, "_get_traceparent_values", count_traceparent_values)

    context = _context_from_carrier(
        {
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            "tracestate": "dd=s:1",
        }
    )

    assert context is not None
    assert calls == 1


def test_durable_context_honors_ignore_extract_behavior():
    with override_global_config(dict(_propagation_behavior_extract="ignore")):
        context = _context_from_carrier({"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"})

    assert context is None


def test_durable_context_honors_restart_extract_behavior():
    with override_global_config(dict(_propagation_behavior_extract="restart")):
        context = _context_from_carrier(
            {
                "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                "tracestate": "dd=s:2",
            }
        )

    assert context is not None
    assert context.trace_id is None
    assert context.span_id is None
    assert context.sampling_priority is None
    assert len(context._span_links) == 1
    link = context._span_links[0]
    assert link.trace_id == int("4bf92f3577b34da6a3ce929d0e0e4736", 16)
    assert link.span_id == int("00f067aa0ba902b7", 16)
    assert link.attributes == {
        "reason": "propagation_behavior_extract",
        "context_headers": "tracecontext",
    }


def _orchestration_context(has_previous_activation: bool = False, parent_carrier=None) -> OrchestrationContext:
    history = [
        {
            "EventType": 12,
            "EventId": -1,
            "IsPlayed": False,
            "Timestamp": "2020-01-01T00:00:00Z",
        },
        {
            "EventType": 0,
            "EventId": 0,
            "IsPlayed": False,
            "Timestamp": "2020-01-01T00:00:00Z",
            "Name": "sample_orchestrator",
            "Input": None,
            "Version": None,
            "ParentTraceContext": (
                {
                    "TraceParent": parent_carrier["traceparent"],
                    "TraceState": parent_carrier.get("tracestate"),
                }
                if parent_carrier is not None
                else None
            ),
        },
    ]
    if has_previous_activation:
        history.extend(
            [
                {
                    "EventType": 13,
                    "EventId": 1,
                    "IsPlayed": False,
                    "Timestamp": "2020-01-01T00:00:01Z",
                },
                {
                    "EventType": 12,
                    "EventId": 2,
                    "IsPlayed": False,
                    "Timestamp": "2020-01-01T00:00:02Z",
                },
            ]
        )

    body = {
        "history": history,
        "instanceId": "abc-123",
        "isReplaying": has_previous_activation,
        "parentInstanceId": None,
    }
    return OrchestrationContext(json.dumps(body))


def test_orchestration_trigger_wrapper():
    def orchestrator(_):
        return "ok"

    handler = Orchestrator.create(orchestrator)
    wrapped = wrap_orchestration_trigger(handler, "sample_orchestrator", "context")

    with scoped_tracer() as tracer:
        result = wrapped(_orchestration_context())

        assert json.loads(result)["output"] == "ok"
        spans = TracerSpanContainer(tracer).pop()
        assert len(spans) == 1
        span = spans[0]
        expected_name = schematize_cloud_faas_operation(
            "azure.functions.invoke", cloud_provider="azure", cloud_service="functions"
        )
        assert span.name == expected_name
        assert span.service == int_service(None, config.azure_functions)
        assert span.resource == "Orchestration sample_orchestrator"
        assert span.span_type == SpanTypes.SERVERLESS
        assert span.get_tag("aas.function.name") == "sample_orchestrator"  # codespell:ignore
        assert span.get_tag("aas.function.trigger") == "Orchestration"  # codespell:ignore
        assert span.get_tag(SPAN_KIND) == SpanKind.SERVER


def test_orchestration_trigger_wrapper_traces_initial_activation_error():
    def orchestrator(_):
        if False:
            yield None
        raise RuntimeError("initial orchestration failed")

    handler = Orchestrator.create(orchestrator)
    wrapped = wrap_orchestration_trigger(handler, "sample_orchestrator", "context")

    with scoped_tracer() as tracer:
        with pytest.raises(Exception, match="initial orchestration failed"):
            wrapped(_orchestration_context())

        span = TracerSpanContainer(tracer).pop()[0]
        assert span.resource == "Orchestration sample_orchestrator"
        assert span.error == 1


def test_orchestration_trigger_parses_history_once(monkeypatch):
    calls = 0
    get_orchestration_data = azure_functions_shared._get_orchestration_data

    def count_orchestration_data(*args, **kwargs):
        nonlocal calls
        calls += 1
        return get_orchestration_data(*args, **kwargs)

    monkeypatch.setattr(azure_functions_shared, "_get_orchestration_data", count_orchestration_data)
    wrapped = wrap_orchestration_trigger(lambda _: "ok", "sample_orchestrator", "context")

    with scoped_tracer():
        assert wrapped(_orchestration_context()) == "ok"

    assert calls == 1


def test_orchestration_trigger_uses_parent_from_execution_started_history():
    def orchestrator(_):
        return "ok"

    handler = Orchestrator.create(orchestrator)
    wrapped = wrap_orchestration_trigger(handler, "sample_orchestrator", "context")

    with scoped_tracer() as tracer:
        with tracer.trace("http.request") as http_span:
            traceparent, tracestate = patched_get_current_activity_context(lambda: (None, None), None, (), {})

        assert traceparent is not None
        carrier = {"traceparent": traceparent}
        if tracestate is not None:
            carrier["tracestate"] = tracestate

        wrapped(_orchestration_context(parent_carrier=carrier))
        orchestration_span = next(
            span for span in TracerSpanContainer(tracer).pop() if span.resource == "Orchestration sample_orchestrator"
        )
        assert orchestration_span.trace_id == http_span.trace_id
        assert orchestration_span.parent_id == http_span.span_id


def test_orchestration_trigger_is_wrapped_during_function_discovery():
    def orchestrator(_):
        return "ok"

    handler = Orchestrator.create(orchestrator)

    class Trigger:
        name = "context"

        def get_binding_name(self):
            return "orchestrationTrigger"

        def get_dict_repr(self):
            return {}

    class Function:
        def __init__(self):
            self._func = handler

        def get_trigger(self):
            return Trigger()

        def get_function_name(self):
            return "sample_orchestrator"

        def get_user_function(self):
            return self._func

    function = Function()
    patched_get_functions(lambda: [function], None, (), {})

    assert function._func is not handler
    assert function._func.__wrapped__.__code__ is handler.__code__


def test_orchestration_trigger_discovery_is_idempotent():
    def orchestrator(_):
        return "ok"

    handler = Orchestrator.create(orchestrator)

    class Trigger:
        name = "context"

        def get_binding_name(self):
            return "orchestrationTrigger"

        def get_dict_repr(self):
            return {}

    class Function:
        def __init__(self):
            self._func = handler

        def get_trigger(self):
            return Trigger()

        def get_function_name(self):
            return "sample_orchestrator"

        def get_user_function(self):
            return self._func

    function = Function()
    patched_get_functions(lambda: [function], None, (), {})
    first_wrapper = function._func
    patched_get_functions(lambda: [function], None, (), {})

    assert function._func is first_wrapper
    with scoped_tracer() as tracer:
        result = function._func(_orchestration_context())

        assert json.loads(result)["output"] == "ok"
        orchestration_spans = [
            span for span in TracerSpanContainer(tracer).pop() if span.resource == "Orchestration sample_orchestrator"
        ]
        assert len(orchestration_spans) == 1


def test_activity_trigger_wrapper_traces_error():
    def activity():
        raise RuntimeError("activity failed")

    wrapped = wrap_durable_trigger(
        activity,
        "sample_activity",
        "Activity",
        "azure.durable_functions.patched_activity",
    )

    with scoped_tracer() as tracer:
        with pytest.raises(RuntimeError, match="activity failed"):
            wrapped()

        span = TracerSpanContainer(tracer).pop()[0]
        assert span.resource == "Activity sample_activity"
        assert span.error == 1


def test_orchestration_trigger_wrapper_skips_previous_activation():
    def orchestrator(_):
        return "ok"

    handler = Orchestrator.create(orchestrator)
    wrapped = wrap_orchestration_trigger(handler, "sample_orchestrator", "context")

    with scoped_tracer() as tracer:
        result = wrapped(context=_orchestration_context(has_previous_activation=True))

        assert json.loads(result)["output"] == "ok"
        assert TracerSpanContainer(tracer).pop() == []


def test_orchestration_trigger_wrapper_traces_error_after_previous_activation():
    calls = 0

    def orchestrator(_):
        nonlocal calls
        calls += 1
        if False:
            yield None
        raise RuntimeError("orchestration failed")

    handler = Orchestrator.create(orchestrator)
    wrapped = wrap_orchestration_trigger(handler, "sample_orchestrator", "context")

    with scoped_tracer() as tracer:
        with tracer.trace("http.request") as http_span:
            traceparent, tracestate = patched_get_current_activity_context(lambda: (None, None), None, (), {})
        assert traceparent is not None
        parent_carrier = {"traceparent": traceparent}
        if tracestate is not None:
            parent_carrier["tracestate"] = tracestate

        with pytest.raises(Exception, match="orchestration failed"):
            wrapped(context=_orchestration_context(has_previous_activation=True, parent_carrier=parent_carrier))

        assert calls == 1
        spans = TracerSpanContainer(tracer).pop()
        orchestration_spans = [span for span in spans if span.resource == "Orchestration sample_orchestrator"]
        assert len(orchestration_spans) == 1
        span = orchestration_spans[0]
        assert span.resource == "Orchestration sample_orchestrator"
        assert span.get_tag(SPAN_KIND) == SpanKind.SERVER
        assert span.error == 1
        assert span.trace_id == http_span.trace_id
        assert span.parent_id == http_span.span_id


def test_wait_for_function_routes() -> None:
    with tempfile.TemporaryFile(mode="w+b") as stdout_log:
        stdout_log.write("".join(route + "\n" for route in AZURE_FUNCTION_ROUTES).encode())
        stdout_log.flush()

        _wait_for_function_routes(stdout_log)


def test_wait_for_function_routes_timeout() -> None:
    with tempfile.TemporaryFile(mode="w+b") as stdout_log:
        stdout_log.write(b"/api/startactivity\n")
        stdout_log.flush()
        with mock.patch.object(time, "sleep") as sleep:
            with pytest.raises(
                TimeoutError, match="did not finish indexing.*/api/startfailedactivity, /api/startentity"
            ):
                _wait_for_function_routes(stdout_log)

    assert sleep.call_count == 100


def test_activity_trigger_distributed_tracing_end_to_end(azure_functions_client: tuple[Client, str]) -> None:
    client, token = azure_functions_client
    response = client.get("/api/startactivity", headers=DEFAULT_HEADERS)
    _wait_for_durable_completion(client, response)
    traces = _wait_for_durable_spans(
        token, {"GET /api/startactivity", "Orchestration activity_orchestrator", "Activity durable_activity"}
    )
    assert response.status_code in (200, 202)
    resources = ("GET /api/startactivity", "Orchestration activity_orchestrator", "Activity durable_activity")
    spans_by_resource = {resource: _span_by_resource(traces, resource) for resource in resources}
    trace_ids_by_resource = {resource: span["trace_id"] for resource, span in spans_by_resource.items()}
    assert len(set(trace_ids_by_resource.values())) == 1, trace_ids_by_resource
    # Durable Task inserts host-owned spans between these spans. Those remote
    # parents are not emitted by ddtrace, but their IDs must still be retained.
    for resource in resources[1:]:
        assert spans_by_resource[resource]["parent_id"] != 0


def test_failed_activity_trigger_distributed_tracing_end_to_end(
    azure_functions_client: tuple[Client, str],
) -> None:
    client, token = azure_functions_client
    response = client.get("/api/startfailedactivity", headers=DEFAULT_HEADERS)
    traces = _wait_for_durable_spans(
        token,
        {
            "GET /api/startfailedactivity",
            "Orchestration failed_activity_orchestrator",
            "Activity failing_activity",
        },
    )
    assert response.status_code == 500

    activity_span = _span_by_resource(traces, "Activity failing_activity")
    assert activity_span["error"] == 1
    assert activity_span["meta"]["error.type"] == "builtins.RuntimeError"
    assert activity_span["meta"]["error.message"] == "simulated durable activity failure"


def test_entity_trigger_distributed_tracing_end_to_end(azure_functions_client: tuple[Client, str]) -> None:
    client, token = azure_functions_client
    response = client.get("/api/startentity", headers=DEFAULT_HEADERS)
    _wait_for_durable_completion(client, response)
    traces = _wait_for_durable_spans(
        token, {"GET /api/startentity", "Orchestration entity_orchestrator", "Entity counter"}
    )
    assert response.status_code in (200, 202)
    http_span = _span_by_resource(traces, "GET /api/startentity")
    orchestration_span = _span_by_resource(traces, "Orchestration entity_orchestrator")
    entity_span = _span_by_resource(traces, "Entity counter")
    assert orchestration_span["trace_id"] == http_span["trace_id"]
    assert orchestration_span["parent_id"] != 0
    assert entity_span["trace_id"] != http_span["trace_id"]
