import json
import logging
import os
from unittest import mock

import pytest

from ddtrace import config
from ddtrace.contrib.internal.asyncio.patch import patch as patch_asyncio
from ddtrace.contrib.internal.asyncio.patch import unpatch as unpatch_asyncio
from ddtrace.contrib.internal.futures.patch import patch as patch_futures
from ddtrace.contrib.internal.futures.patch import unpatch as unpatch_futures
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.llmobs._constants import ANNOTATIONS_CONTEXT_ID
from ddtrace.llmobs._constants import BAGGAGE_AGENT_NAME_MAX_ENCODED_BYTES
from ddtrace.llmobs._constants import BAGGAGE_LLMOBS_TRACE_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_ML_APP_KEY
from ddtrace.llmobs._constants import BAGGAGE_PARENT_AGENT_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_PARENT_AGENT_NAME_KEY
from ddtrace.llmobs._constants import BAGGAGE_PARENT_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_SESSION_ID_KEY
from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_LLMOBS_TRACE_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_ML_APP_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_NAME_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_SAMPLE_RATE
from ddtrace.llmobs._constants import PROPAGATED_SAMPLING_DECISION
from ddtrace.llmobs._constants import PROPAGATED_SESSION_ID_KEY
from ddtrace.llmobs._constants import ROOT_PARENT_ID
from ddtrace.llmobs._constants import LLMObsSamplingDecision
from ddtrace.llmobs._utils import _stamp_agent_attribution
from ddtrace.llmobs._utils import get_llmobs_ml_app
from ddtrace.llmobs._utils import get_llmobs_parent_id
from ddtrace.llmobs._utils import get_llmobs_sample_rate
from ddtrace.llmobs._utils import get_llmobs_sampling_decision
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import get_llmobs_trace_id
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.propagation.http import _BaggageHeader
from ddtrace.trace import Context


@pytest.fixture
def patched_futures():
    patch_futures()
    yield
    unpatch_futures()


@pytest.fixture
def patched_asyncio():
    patch_asyncio()
    yield
    unpatch_asyncio()


def test_inject_llmobs_parent_id_no_llmobs_span(llmobs):
    with llmobs._instance.tracer.trace("Non-LLMObs span"):
        with llmobs._instance.tracer.trace("Non-LLMObs span") as span:
            llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_PARENT_ID_KEY) == ROOT_PARENT_ID


def test_inject_llmobs_parent_id_simple(llmobs):
    with llmobs.workflow("LLMObs span") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_PARENT_ID_KEY) == str(span.span_id)
    assert span.context._meta.get(PROPAGATED_ML_APP_KEY) == "unnamed-ml-app"


def test_inject_llmobs_ml_app_override(llmobs):
    with llmobs.workflow(name="LLMObs span", ml_app="test-ml-app") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_ML_APP_KEY) == "test-ml-app"


def test_inject_llmobs_agent_service_uses_ml_app_key(llmobs):
    with llmobs.workflow(name="LLMObs span", agent_service="test-agent-service") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_ML_APP_KEY) == "test-agent-service"
    assert "_dd.p.llmobs_agent_service" not in span.context._meta


def test_inject_llmobs_session_id(llmobs):
    with llmobs.workflow(name="LLMObs span", session_id="test-session-id") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_SESSION_ID_KEY) == "test-session-id"


def test_inject_llmobs_no_session_id(llmobs):
    with llmobs.workflow(name="LLMObs span") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_SESSION_ID_KEY) is None


def test_session_id_trace_default_fills_sibling_gap(llmobs):
    """The first session set in a trace becomes the default; a sibling under a session-less parent inherits it."""
    with llmobs.workflow(name="root"):  # no session on the root
        with llmobs.llm(name="first", session_id="trace-session") as first:
            pass
        with llmobs.llm(name="second") as second:  # sibling, no explicit session
            pass
    assert get_llmobs_session_id(first) == "trace-session"
    assert get_llmobs_session_id(second) == "trace-session"


def test_session_id_local_override_beats_trace_default(llmobs):
    """An explicit session_id overrides the trace default locally; gap spans still get the default."""
    with llmobs.workflow(name="root", session_id="trace-session"):
        with llmobs.llm(name="override", session_id="other-session") as override_span:
            pass
        with llmobs.llm(name="default") as default_span:  # no explicit session
            pass
    assert get_llmobs_session_id(override_span) == "other-session"
    assert get_llmobs_session_id(default_span) == "trace-session"


def test_injection_propagates_trace_default_session_not_override(llmobs):
    """Injecting while an override child is active propagates the trace default, not the override,
    and does not corrupt the trace default for later spans.
    """
    with llmobs.workflow(name="root"):  # no session on the root
        with llmobs.llm(name="first", session_id="trace-session"):  # establishes the trace default
            pass
        with llmobs.llm(name="override", session_id="override-session") as override_span:
            headers = llmobs.inject_distributed_headers({}, span=override_span)
        with llmobs.llm(name="later") as later_span:  # sibling created after the override
            pass
    tags = headers.get("x-datadog-tags", "")
    assert "_dd.p.llmobs_sid=trace-session" in tags
    assert "_dd.p.llmobs_sid=override-session" not in tags
    # the override must not have replaced the trace default for later spans
    assert get_llmobs_session_id(later_span) == "trace-session"


def test_inject_llmobs_parent_id_nested_llmobs_non_llmobs(llmobs):
    with llmobs.workflow("LLMObs span") as root_span:
        with llmobs._instance.tracer.trace("Non-LLMObs span") as span:
            llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_PARENT_ID_KEY) == str(root_span.span_id)


def test_inject_llmobs_parent_id_non_llmobs_root_span(llmobs):
    with llmobs._instance.tracer.trace("Non-LLMObs span"):
        with llmobs.workflow("LLMObs span") as span:
            llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_PARENT_ID_KEY) == str(span.span_id)


def test_inject_llmobs_parent_id_nested_llmobs_spans(llmobs):
    with llmobs.workflow("LLMObs span"):
        with llmobs.workflow("LLMObs child span"):
            with llmobs.workflow("Last LLMObs child span") as last_llmobs_span:
                llmobs._inject_llmobs_context(last_llmobs_span.context, {})
    assert last_llmobs_span.context._meta.get(PROPAGATED_PARENT_ID_KEY) == str(last_llmobs_span.span_id)


def test_propagate_correct_llmobs_parent_id_simple(ddtrace_run_python_code_in_subprocess, llmobs):
    """Test that the correct LLMObs parent ID is propagated in the headers in a simple distributed scenario.
    Service A (subprocess) has a root LLMObs span and a non-LLMObs child span.
    Service B (outside subprocess) has a LLMObs span.
    Service B's span should have the LLMObs parent ID from service A's root LLMObs span.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs
from ddtrace.propagation.http import HTTPPropagator

with LLMObs.workflow("LLMObs span") as root_span:
    with tracer.trace("Non-LLMObs span"):
        headers = {"_DD_LLMOBS_SPAN_ID": str(root_span.span_id)}
        LLMObs.inject_distributed_headers(headers)

print(json.dumps(headers))
        """
    env = os.environ.copy()
    env.update({"DD_LLMOBS_ML_APP": "test-app", "DD_LLMOBS_ENABLED": "1", "DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.workflow("LLMObs span") as span:
        assert str(span.parent_id) == headers["x-datadog-parent-id"]
        assert get_llmobs_parent_id(span) == headers["_DD_LLMOBS_SPAN_ID"]


def test_propagate_llmobs_parent_id_complex(ddtrace_run_python_code_in_subprocess, llmobs):
    """Test that the correct LLMObs parent ID is propagated in the headers in a more complex trace.
    Service A (subprocess) has a root LLMObs span and a non-LLMObs child span.
    Service B (outside subprocess) has a non-LLMObs local root span and a LLMObs child span.
    Both of service B's spans should have the same LLMObs parent ID (Root LLMObs span from service A).
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs
from ddtrace.propagation.http import HTTPPropagator

with LLMObs.workflow("LLMObs span") as root_span:
    with tracer.trace("Non-LLMObs span"):
        headers = {"_DD_LLMOBS_SPAN_ID": str(root_span.span_id)}
        LLMObs.inject_distributed_headers(headers)

print(json.dumps(headers))
        """
    env = os.environ.copy()
    env.update({"DD_LLMOBS_ML_APP": "test-app", "DD_LLMOBS_ENABLED": "1", "DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs._instance.tracer.trace("Non-LLMObs span") as span:
        with llmobs.llm(model_name="llm_model", name="LLMObs span") as llm_span:
            assert str(span.parent_id) == headers["x-datadog-parent-id"]
            assert get_llmobs_parent_id(span) is None
            assert get_llmobs_parent_id(llm_span) == headers["_DD_LLMOBS_SPAN_ID"]


def test_no_llmobs_parent_id_propagated_if_no_llmobs_spans(ddtrace_run_python_code_in_subprocess, llmobs):
    """Test that the correct LLMObs parent ID (None) is extracted from the headers in a simple distributed scenario.
    Service A (subprocess) has spans, but none are LLMObs spans.
    Service B (outside subprocess) has a LLMObs span.
    Service B's span should have no LLMObs parent ID as there are no LLMObs spans from service A.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs
from ddtrace.propagation.http import HTTPPropagator

with tracer.trace("Non-LLMObs span") as span:
    headers = {}
    LLMObs.inject_distributed_headers(headers)
    HTTPPropagator.inject(span.context, headers)

print(json.dumps(headers))
        """
    env = os.environ.copy()
    env.update({"DD_LLMOBS_ML_APP": "test-app", "DD_LLMOBS_ENABLED": "1", "DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.workflow("LLMObs span") as span:
        assert str(span.parent_id) == headers.get("x-datadog-parent-id")
        assert get_llmobs_parent_id(span) == ROOT_PARENT_ID


def test_inject_distributed_headers_simple(llmobs):
    with llmobs.workflow("LLMObs span") as root_span:
        request_headers = llmobs.inject_distributed_headers({}, span=root_span)
    assert f"llmobs_parent_id:{root_span.span_id}" in request_headers.get("tracestate")


def test_inject_distributed_headers_nested_llmobs_non_llmobs(llmobs):
    with llmobs.workflow("LLMObs span") as root_span:
        with llmobs._instance.tracer.trace("Non-LLMObs span") as child_span:
            request_headers = llmobs.inject_distributed_headers({}, span=child_span)
    assert f"llmobs_parent_id:{root_span.span_id}" in request_headers.get("tracestate")


def test_inject_distributed_headers_non_llmobs_root_span(llmobs):
    with llmobs._instance.tracer.trace("Non-LLMObs span"):
        with llmobs.workflow("LLMObs span") as child_span:
            request_headers = llmobs.inject_distributed_headers({}, span=child_span)
    assert f"llmobs_parent_id:{child_span.span_id}" in request_headers.get("tracestate")


def test_inject_distributed_headers_nested_llmobs_spans(llmobs):
    with llmobs.workflow("LLMObs span"):
        with llmobs.workflow("LLMObs child span"):
            with llmobs.workflow("LLMObs grandchild span") as last_llmobs_span:
                request_headers = llmobs.inject_distributed_headers({}, span=last_llmobs_span)
    assert f"llmobs_parent_id:{last_llmobs_span.span_id}" in request_headers.get("tracestate")


def test_activate_distributed_headers_propagate_simple(ddtrace_run_python_code_in_subprocess, llmobs_no_ml_app):
    """Test that the correct LLMObs parent ID is propagated in the headers in a simple distributed scenario.
    Service A (subprocess) has a root LLMObs span and a non-LLMObs child span.
    Service B (outside subprocess) has a LLMObs span.
    Service B's span should have the LLMObs parent ID from service A's root LLMObs span.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._utils import get_llmobs_trace_id

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with LLMObs.workflow("LLMObs span") as root_span:
    with tracer.trace("Non-LLMObs span") as child_span:
        headers = {
            "_DD_LLMOBS_SPAN_ID": str(root_span.span_id),
            "_DD_LLMOBS_TRACE_ID": get_llmobs_trace_id(root_span)
        }
        headers = LLMObs.inject_distributed_headers(headers, span=child_span)

print(json.dumps(headers))
        """
    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs_no_ml_app.activate_distributed_headers(headers)
    with llmobs_no_ml_app.workflow("LLMObs span") as span:
        assert str(span.parent_id) == headers["x-datadog-parent-id"]
        assert get_llmobs_parent_id(span) == headers["_DD_LLMOBS_SPAN_ID"]
        assert get_llmobs_ml_app(span) == "test-app"  # should have been propagated
        assert get_llmobs_trace_id(span) == headers["_DD_LLMOBS_TRACE_ID"]


def test_activate_distributed_headers_propagate_complex(ddtrace_run_python_code_in_subprocess, llmobs):
    """Test that the correct LLMObs parent ID is propagated in the headers in a more complex trace.
    Service A (subprocess) has a root LLMObs span and a non-LLMObs child span.
    Service B (outside subprocess) has a non-LLMObs local root span and a LLMObs child span.
    Service B's LLMObs span should have the  LLMObs parent ID (Root LLMObs span from service A).
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with LLMObs.workflow("LLMObs span") as root_span:
    with tracer.trace("Non-LLMObs span") as child_span:
        headers = {"_DD_LLMOBS_SPAN_ID": str(root_span.span_id)}
        headers = LLMObs.inject_distributed_headers(headers)

print(json.dumps(headers))
        """
    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs._instance.tracer.trace("Non-LLMObs span") as span:
        with llmobs.llm(model_name="llm_model", name="LLMObs span") as llm_span:
            assert str(span.parent_id) == headers["x-datadog-parent-id"]
            assert get_llmobs_parent_id(span) is None
            assert get_llmobs_parent_id(llm_span) == headers["_DD_LLMOBS_SPAN_ID"]
            assert get_llmobs_ml_app(llm_span) == "test-app"  # should be the one set by `llmobs` fixture


def test_activate_distributed_headers_for_local_ml_app(ddtrace_run_python_code_in_subprocess, llmobs):
    """
    Tests that the local ML app is used when injecting distributed headers from service A, and that
    service B's span uses that ML app from the propagated headers.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with LLMObs.workflow(name="LLMObs span", ml_app="local-ml-app") as root_span:
    with tracer.trace("Non-LLMObs span") as child_span:
        headers = LLMObs.inject_distributed_headers({}, span=child_span)

print(json.dumps(headers))
"""

    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.llm(name="llm_model") as llm_span:
        assert get_llmobs_ml_app(llm_span) == "local-ml-app"


def test_activate_distributed_headers_for_twice_propagated_ml_app(ddtrace_run_python_code_in_subprocess, llmobs):
    """
    Tests that if there is a propagate ML app in service A from some other unknown service, that
    the value of that propagated ML app is used when injecting distributed headers from service A.
    Service B's span should use the ML app from the propagated headers.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with tracer.trace("Non-LLMObs span") as root_span:
    root_span.context._meta["_dd.p.llmobs_ml_app"] = "twice-propagated-ml-app"
    with LLMObs.workflow(name="LLMObs span") as llmobs_span:
        headers = LLMObs.inject_distributed_headers({}, span=root_span)

print(json.dumps(headers))
"""

    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())

    llmobs.activate_distributed_headers(headers)
    with llmobs.llm(name="llm_model") as llm_span:
        assert get_llmobs_ml_app(llm_span) == "twice-propagated-ml-app"


def test_activate_distributed_headers_for_session_id(ddtrace_run_python_code_in_subprocess, llmobs):
    """A session_id set on service A's root LLMObs span is inherited by service B's LLMObs child span."""
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with LLMObs.workflow(name="LLMObs span", session_id="session-from-service-a") as root_span:
    with tracer.trace("Non-LLMObs span") as child_span:
        headers = LLMObs.inject_distributed_headers({}, span=child_span)

print(json.dumps(headers))
"""
    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.llm(name="llm_model") as llm_span:
        assert get_llmobs_session_id(llm_span) == "session-from-service-a"


def test_activate_distributed_headers_local_session_id_wins(ddtrace_run_python_code_in_subprocess, llmobs):
    """An explicit session_id on service B's span overrides the session propagated from service A."""
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with LLMObs.workflow(name="LLMObs span", session_id="session-from-service-a") as root_span:
    with tracer.trace("Non-LLMObs span") as child_span:
        headers = LLMObs.inject_distributed_headers({}, span=child_span)

print(json.dumps(headers))
"""
    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.llm(name="llm_model", session_id="local-session") as llm_span:
        assert get_llmobs_session_id(llm_span) == "local-session"


def test_activate_distributed_headers_propagates_trace_default_over_override(
    ddtrace_run_python_code_in_subprocess, llmobs
):
    """When an override child is active at injection time, service B inherits the trace default
    (the first session set in the trace), not the active override.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="test-app", site="datad0g.com", api_key="dummy-key", agentless_enabled=True)

with LLMObs.workflow(name="root"):  # no session; the first child sets the trace default
    with LLMObs.llm(name="first", session_id="trace-session"):
        pass
    with LLMObs.llm(name="override", session_id="override-session"):
        with tracer.trace("Non-LLMObs span") as child_span:
            headers = LLMObs.inject_distributed_headers({}, span=child_span)

print(json.dumps(headers))
"""
    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.llm(name="llm_model") as llm_span:
        assert get_llmobs_session_id(llm_span) == "trace-session"


def test_activate_distributed_headers_does_not_propagate_if_no_llmobs_spans(
    ddtrace_run_python_code_in_subprocess, llmobs
):
    """Test that the correct LLMObs parent ID (None) is extracted from the headers in a simple distributed scenario.
    Service A (subprocess) has spans, but none are LLMObs spans.
    Service B (outside subprocess) has a LLMObs span.
    Service B's span should have no LLMObs parent ID as there are no LLMObs spans from service A.
    """
    code = """
import json

from ddtrace import tracer
from ddtrace.llmobs import LLMObs

with tracer.trace("Non-LLMObs span") as root_span:
    headers = {}
    headers = LLMObs.inject_distributed_headers(headers, span=root_span)

print(json.dumps(headers))
        """
    env = os.environ.copy()
    env.update({"DD_LLMOBS_ML_APP": "test-app", "DD_LLMOBS_ENABLED": "1", "DD_TRACE_ENABLED": "0"})
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code=code, env=env)
    assert status == 0, (stdout, stderr)

    headers = json.loads(stdout.decode())
    llmobs.activate_distributed_headers(headers)
    with llmobs.task("LLMObs span") as span:
        assert str(span.parent_id) == headers["x-datadog-parent-id"]
        assert get_llmobs_parent_id(span) == ROOT_PARENT_ID
        assert get_llmobs_ml_app(span) == "test-app"


def test_threading_submit_propagation(llmobs, test_spans, patched_futures):
    import concurrent.futures

    def fn():
        with llmobs.task("executor.thread"):
            return 42

    with llmobs.workflow("main.thread"):
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(fn)
            result = future.result()
            assert result == 42
    spans = [s for trace in test_spans.pop_traces() for s in trace if get_llmobs_span_kind(s)]
    assert len(spans) == 2
    main_thread_span, executor_thread_span = None, None
    for span in spans:
        if span.name == "main.thread":
            main_thread_span = span
        else:
            executor_thread_span = span
    main_apm_trace_id = format_trace_id(main_thread_span.trace_id)
    assert get_llmobs_parent_id(main_thread_span) == ROOT_PARENT_ID
    assert get_llmobs_parent_id(executor_thread_span) == str(main_thread_span.span_id)
    assert get_llmobs_trace_id(main_thread_span) == get_llmobs_trace_id(executor_thread_span)
    assert main_apm_trace_id == format_trace_id(executor_thread_span.trace_id)
    assert get_llmobs_trace_id(main_thread_span) != main_apm_trace_id


def test_threading_map_propagation(llmobs, test_spans, patched_futures):
    import concurrent.futures

    def fn(value):
        with llmobs.task("executor.thread"):
            return value

    with llmobs.workflow("main.thread"):
        with concurrent.futures.ThreadPoolExecutor() as executor:
            _ = executor.map(fn, (1, 2))
    spans = [s for trace in test_spans.pop_traces() for s in trace if get_llmobs_span_kind(s)]
    assert len(spans) == 3
    main_thread_span = None
    executor_thread_spans = []
    for span in spans:
        if span.name == "main.thread":
            main_thread_span = span
        else:
            executor_thread_spans.append(span)
    main_apm_trace_id = format_trace_id(main_thread_span.trace_id)
    main_trace_id = get_llmobs_trace_id(main_thread_span)
    assert get_llmobs_parent_id(main_thread_span) == ROOT_PARENT_ID
    assert get_llmobs_parent_id(executor_thread_spans[0]) == str(main_thread_span.span_id)
    assert get_llmobs_parent_id(executor_thread_spans[1]) == str(main_thread_span.span_id)
    assert main_trace_id == get_llmobs_trace_id(executor_thread_spans[0])
    assert main_trace_id == get_llmobs_trace_id(executor_thread_spans[1])
    assert main_apm_trace_id == format_trace_id(executor_thread_spans[0].trace_id)
    assert main_apm_trace_id == format_trace_id(executor_thread_spans[1].trace_id)
    assert main_trace_id != main_apm_trace_id


async def test_asyncio_create_task(llmobs, test_spans, patched_asyncio):
    import asyncio

    async def fn():
        with llmobs.task("side_task"):
            return 42

    with llmobs.workflow("main_task"):
        asyncio.create_task(fn())

    await asyncio.sleep(0)  # Need this to allow fn() task to run

    spans = [s for trace in test_spans.pop_traces() for s in trace if get_llmobs_span_kind(s)]
    main_task_span, side_task_span = None, None
    for span in spans:
        if span.name == "main_task":
            main_task_span = span
        else:
            side_task_span = span
    main_apm_trace_id = format_trace_id(main_task_span.trace_id)
    assert get_llmobs_parent_id(main_task_span) == ROOT_PARENT_ID
    assert get_llmobs_parent_id(side_task_span) == str(main_task_span.span_id)
    assert get_llmobs_trace_id(main_task_span) == get_llmobs_trace_id(side_task_span)
    assert main_apm_trace_id == format_trace_id(side_task_span.trace_id)
    assert get_llmobs_trace_id(main_task_span) != main_apm_trace_id


_HEX_TRACE_ID = "ef017ddb6db557ea44fb6ce732fd0687"
_DECIMAL_TRACE_ID = str(int(_HEX_TRACE_ID, 16))


def _make_upstream_llmobs_context(trace_id_value, parent_id="987654321"):
    ctx = Context(trace_id=123456789, span_id=int(parent_id))
    ctx._meta[PROPAGATED_LLMOBS_TRACE_ID_KEY] = trace_id_value
    ctx._meta[PROPAGATED_PARENT_ID_KEY] = parent_id
    return ctx


def test_current_trace_context_includes_parent_id(llmobs):
    """_current_trace_context must set PROPAGATED_PARENT_ID_KEY so that HTTPPropagator.inject
    (and any other consumer that reads _meta directly) propagates _dd.p.llmobs_parent_id to
    subprocess / HTTP consumers. Without this, dd-trace-go's contextWithPropagatedLLMSpan
    sees an empty parent_id and falls through to newLLMObsTraceID(), orphaning the child trace.
    """
    with llmobs.workflow("w") as span:
        ctx = llmobs._instance._current_trace_context()
    assert ctx is not None
    assert ctx._meta.get(PROPAGATED_PARENT_ID_KEY) == str(span.span_id)
    assert ctx._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY) is not None


def test_injected_trace_id_is_decimal_on_the_wire(llmobs):
    """Wire must stay decimal so older SDKs that do int(header) keep working."""
    with llmobs.workflow("w") as span:
        llmobs._inject_llmobs_context(span.context, {})
    wire_value = span.context._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY)
    assert wire_value and wire_value.isdigit()


def test_activate_decimal_header_stores_canonical_hex(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_trace_id(span) == _HEX_TRACE_ID


def test_activate_hex_header_stores_canonical_hex(llmobs):
    ctx = _make_upstream_llmobs_context(_HEX_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_trace_id(span) == _HEX_TRACE_ID


def test_activate_non_numeric_header_passthrough_does_not_raise(llmobs):
    custom_tid = "my-custom-trace-id-not-numeric"
    ctx = _make_upstream_llmobs_context(custom_tid)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_trace_id(span) == custom_tid


def test_submitted_event_trace_id_is_hex_when_upstream_sent_decimal(llmobs, test_spans):
    """Backend must always see hex so trace joining works even across mixed-version upstreams."""
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w"):
        pass
    spans = [s for trace in test_spans.pop_traces() for s in trace if get_llmobs_span_kind(s)]
    assert len(spans) == 1
    assert get_llmobs_trace_id(spans[0]) == _HEX_TRACE_ID


def test_inject_skips_header_when_trace_id_is_empty(llmobs, monkeypatch):
    monkeypatch.setattr("ddtrace.llmobs._llmobs._trace_id_to_wire", lambda _v: None)
    with llmobs.workflow("w") as span:
        llmobs._inject_llmobs_context(span.context, {})
        assert PROPAGATED_LLMOBS_TRACE_ID_KEY not in span.context._meta


# Ambiguous trace_id class: 32-char hex composed only of [0-9] with no leading zero.
# Indistinguishable by shape from a 32-digit decimal, which is why
# _normalize_wire_trace_id_to_hex is non-idempotent on these values and must only ever be
# called on wire-sourced inputs. The wire-decimal form is the int's decimal representation
# (~38 digits for 128-bit), so wire-in/hex-out round-trips cleanly.
_AMBIGUOUS_HEX_TRACE_ID = "12345678901234567890123456789012"
_AMBIGUOUS_WIRE_TRACE_ID = str(int(_AMBIGUOUS_HEX_TRACE_ID, 16))


def test_submitted_event_trace_id_matches_stored_for_ambiguous_hex(llmobs, test_spans):
    """Regression: submit must not re-normalize the stored hex. A trace_id whose 32-char hex
    form is all-[0-9] with no leading zero would otherwise be mangled by
    _normalize_wire_trace_id_to_hex reinterpreting it as decimal.
    """
    ctx = _make_upstream_llmobs_context(_AMBIGUOUS_WIRE_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        stored = get_llmobs_trace_id(span)
    assert stored == _AMBIGUOUS_HEX_TRACE_ID
    spans = [s for trace in test_spans.pop_traces() for s in trace if get_llmobs_span_kind(s)]
    assert len(spans) == 1
    assert get_llmobs_trace_id(spans[0]) == _AMBIGUOUS_HEX_TRACE_ID
    assert get_llmobs_trace_id(spans[0]) == stored


def test_inject_includes_sample_rate(llmobs):
    with llmobs.workflow("w") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_SAMPLE_RATE) == "1"


def test_inject_forwards_propagated_sample_rate_from_span(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.SAMPLED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_SAMPLE_RATE) == "0.5"


def test_inject_forwards_propagated_sample_rate_from_context(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.25"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.SAMPLED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs._instance.tracer.trace("non-llmobs") as apm_span:
        llmobs._inject_llmobs_context(apm_span.context, {})
    assert apm_span.context._meta.get(PROPAGATED_SAMPLE_RATE) == "0.25"


def test_activate_distributed_context_stores_propagated_sample_rate(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.SAMPLED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    active_ctx = llmobs._instance._llmobs_context_provider.active()
    assert active_ctx._meta.get(PROPAGATED_SAMPLE_RATE) == "0.5"


def test_activate_distributed_context_without_sample_rate(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    active_ctx = llmobs._instance._llmobs_context_provider.active()
    assert PROPAGATED_SAMPLE_RATE not in active_ctx._meta


def test_activate_distributed_context_root_sentinel_no_warning(llmobs, caplog):
    ctx = Context(trace_id=123456789, span_id=987654321)
    ctx._meta[PROPAGATED_LLMOBS_TRACE_ID_KEY] = _DECIMAL_TRACE_ID
    ctx._meta[PROPAGATED_PARENT_ID_KEY] = ROOT_PARENT_ID
    with caplog.at_level(logging.DEBUG, logger="ddtrace.llmobs._llmobs"):
        llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    assert "Failed to parse LLMObs parent ID from request headers." not in caplog.text


def test_activate_distributed_context_garbage_parent_id_still_warns(llmobs, caplog):
    ctx = Context(trace_id=123456789, span_id=987654321)
    ctx._meta[PROPAGATED_LLMOBS_TRACE_ID_KEY] = _DECIMAL_TRACE_ID
    ctx._meta[PROPAGATED_PARENT_ID_KEY] = "not-a-number"
    with caplog.at_level(logging.WARNING, logger="ddtrace.llmobs._llmobs"):
        llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    assert "Failed to parse LLMObs parent ID from request headers." in caplog.text


def test_propagated_sample_rate_stored_in_meta_struct(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.SAMPLED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_sample_rate(span) == "0.5"


def test_propagated_sample_rate_inherited_by_child_span(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.SAMPLED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("root"):
        with llmobs.workflow("child") as child:
            assert get_llmobs_sample_rate(child) == "0.5"


def test_sampling_decision_uses_propagated_rate(llmobs, llmobs_events):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.SAMPLED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w"):
        pass
    assert len(llmobs_events) == 1
    assert llmobs_events[0]["_dd"]["sample_rate"] == "0.5"
    assert llmobs_events[0]["_dd"]["sampling_decision"] == LLMObsSamplingDecision.SAMPLED


def test_no_sampling_decision_when_upstream_context_has_no_tags(llmobs, llmobs_events):
    # Upstream LLMObs context present but no sampling tags — the root service did not make
    # a decision, so we do not fabricate one. The span event carries no sampling fields.
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w"):
        pass
    assert len(llmobs_events) == 1
    assert "sample_rate" not in llmobs_events[0]["_dd"]
    assert "sampling_decision" not in llmobs_events[0]["_dd"]


def test_sampling_decision_defaults_to_sampled_for_root_span(llmobs, llmobs_events):
    # Root span with no LLMObs parent and no propagated context always samples.
    with llmobs.workflow("w"):
        pass
    assert len(llmobs_events) == 1
    assert llmobs_events[0]["_dd"]["sample_rate"] == "1"
    assert llmobs_events[0]["_dd"]["sampling_decision"] == LLMObsSamplingDecision.SAMPLED


def test_inject_includes_sampling_decision(llmobs):
    with llmobs.workflow("w") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_SAMPLING_DECISION) == LLMObsSamplingDecision.SAMPLED


def test_inject_propagates_dropped_decision(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.DROPPED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        llmobs._inject_llmobs_context(span.context, {})
    assert span.context._meta.get(PROPAGATED_SAMPLING_DECISION) == LLMObsSamplingDecision.DROPPED


def test_activate_distributed_context_stores_propagated_sampling_decision(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.DROPPED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    active_ctx = llmobs._instance._llmobs_context_provider.active()
    assert active_ctx._meta.get(PROPAGATED_SAMPLING_DECISION) == LLMObsSamplingDecision.DROPPED


def test_propagated_sampling_decision_stored_in_meta_struct(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.DROPPED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_sampling_decision(span) == LLMObsSamplingDecision.DROPPED


def test_propagated_sampling_decision_inherited_by_child_span(llmobs):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.DROPPED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("root"):
        with llmobs.workflow("child") as child:
            assert get_llmobs_sampling_decision(child) == LLMObsSamplingDecision.DROPPED


def test_propagated_sampling_decision_in_span_event(llmobs, llmobs_events):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = LLMObsSamplingDecision.DROPPED
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w"):
        pass
    assert len(llmobs_events) == 1
    assert llmobs_events[0]["_dd"]["sampling_decision"] == LLMObsSamplingDecision.DROPPED


# --- Agent attribution propagation ---------------------------------------------------------


def test_inject_agent_attribution_under_agent(llmobs):
    """Injecting from within an agent propagates the agent's id and name."""
    with llmobs.agent(name="my_agent") as agent_span:
        ctx = Context(trace_id=1, span_id=2)
        llmobs._inject_llmobs_context(ctx, {})
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == str(agent_span.span_id)
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) == "my_agent"


def test_inject_agent_attribution_inherited_through_tool(llmobs):
    """Injecting from a tool under an agent propagates the agent (inherited attribution)."""
    with llmobs.agent(name="my_agent") as agent_span:
        with llmobs.tool(name="my_tool"):
            ctx = Context(trace_id=1, span_id=2)
            llmobs._inject_llmobs_context(ctx, {})
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == str(agent_span.span_id)
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) == "my_agent"


def test_inject_no_agent_attribution_without_agent(llmobs):
    """No agent in the chain: neither agent key is written."""
    with llmobs.workflow("w"):
        ctx = Context(trace_id=1, span_id=2)
        llmobs._inject_llmobs_context(ctx, {})
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) is None
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) is None


def test_inject_unsafe_agent_name_skips_name_keeps_id(llmobs):
    """An agent name with a comma (illegal in tagset values) is skipped; the id still propagates."""
    with llmobs.agent(name="Researcher, v2") as agent_span:
        ctx = Context(trace_id=1, span_id=2)
        llmobs._inject_llmobs_context(ctx, {})
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == str(agent_span.span_id)
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) is None


def test_inject_oversized_agent_name_truncated(llmobs):
    """An agent name that would overflow the tagset budget is truncated rather than dropped."""
    # Build a name large enough to overflow the budget; it must use only safe chars.
    oversized_name = "A" * 500
    with llmobs.agent(name=oversized_name) as agent_span:
        ctx = Context(trace_id=1, span_id=2)
        llmobs._inject_llmobs_context(ctx, {})
    propagated_name = ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY)
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == str(agent_span.span_id)
    # The name must be truncated (not absent, not the full oversized value).
    assert propagated_name is not None
    assert len(propagated_name) < len(oversized_name)
    # The truncated name must consist only of the safe chars we used.
    assert set(propagated_name) == {"A"}


def test_inject_agent_name_with_equals_propagates(llmobs):
    """`=` is legal in tagset values (only illegal in keys), so a name with `=` must propagate."""
    with llmobs.agent(name="model=gpt4") as agent_span:
        ctx = Context(trace_id=1, span_id=2)
        llmobs._inject_llmobs_context(ctx, {})
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == str(agent_span.span_id)
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) == "model=gpt4"


def test_inject_agent_name_with_equals_survives_header_roundtrip(llmobs):
    """A name with `=` encodes into x-datadog-tags and decodes back unchanged (value-until-comma)."""
    with llmobs.agent(name="model=gpt4") as agent_span:
        headers = llmobs.inject_distributed_headers({}, span=agent_span)
    tags_header = headers.get("x-datadog-tags", "")
    assert "_dd.p.llmobs_pagent_name=model=gpt4" in tags_header
    assert "_dd.propagation_error" not in tags_header


def test_inject_unsafe_agent_name_does_not_drop_header(llmobs):
    """Critical regression: an unsafe agent name must not poison x-datadog-tags.

    The agent_attribution id key is digit-safe and the name key is skipped when unsafe, so
    the full _dd.p.* tagset still encodes and ml_app / llmobs_trace_id survive on the wire.
    """
    with llmobs.agent(name="Researcher, v2") as agent_span:
        headers = llmobs.inject_distributed_headers({}, span=agent_span)
    tags_header = headers.get("x-datadog-tags", "")
    # Header is present and still carries the pre-existing llmobs keys (not dropped).
    assert "_dd.p.llmobs_ml_app" in tags_header
    assert f"_dd.p.llmobs_pagent_span_id={agent_span.span_id}" in tags_header
    # The unsafe name was skipped, so no propagation error and no name key.
    assert "_dd.p.llmobs_pagent_name" not in tags_header
    assert "_dd.propagation_error" not in tags_header


def test_distributed_agent_attribution_round_trip(llmobs, llmobs_events):
    """Inbound _dd.p.* agent keys are seeded onto the local context and surfaced on a child."""
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_PARENT_AGENT_ID_KEY] = "987654321"
    ctx._meta[PROPAGATED_PARENT_AGENT_NAME_KEY] = "upstream_agent"
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.tool(name="downstream_tool"):
        pass
    assert len(llmobs_events) == 1
    assert llmobs_events[0]["meta"]["agent_attribution"] == {
        "pagent_name": "upstream_agent",
        "pagent_span_id": "987654321",
    }


def test_distributed_agent_attribution_round_trip_no_name(llmobs, llmobs_events):
    """Old-SDK upstream propagates only the id; the name resolves to None (backend fills it)."""
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID)
    ctx._meta[PROPAGATED_PARENT_AGENT_ID_KEY] = "987654321"
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.tool(name="downstream_tool"):
        pass
    assert len(llmobs_events) == 1
    assert llmobs_events[0]["meta"]["agent_attribution"] == {
        "pagent_name": None,
        "pagent_span_id": "987654321",
    }


def test_agent_attribution_propagates_across_asyncio_task(llmobs, llmobs_events, patched_asyncio):
    """A tool span created in an asyncio task under an agent still attributes to that agent.

    The in-process llmobs context handed to the child task travels through
    ``_current_trace_context()``; it must carry the agent id/name so the child resolves
    attribution instead of silently dropping it.
    """
    import asyncio

    holder = {}

    async def main():
        with llmobs.agent(name="my_agent") as agent_span:
            holder["span_id"] = str(agent_span.span_id)

            async def child():
                with llmobs.tool(name="async_tool"):
                    pass

            await asyncio.create_task(child())

    asyncio.run(main())
    matches = [e for e in llmobs_events if e["name"] == "async_tool"]
    assert len(matches) == 1, f"expected exactly one async_tool event, got {len(matches)}"
    assert matches[0]["meta"].get("agent_attribution") == {
        "pagent_name": "my_agent",
        "pagent_span_id": holder["span_id"],
    }


_APM_TRACE_HEADERS = (
    "x-datadog-trace-id",
    "x-datadog-parent-id",
    "x-datadog-origin",
    "x-datadog-sampling-priority",
    "x-datadog-tags",
    "traceparent",
    "tracestate",
)


def _extract_baggage(headers):
    """Baggage items an inbound peer would see, read back through the real extractor."""
    return HTTPPropagator.extract(headers).get_all_baggage_items()


def _drop_apm_trace_headers(headers):
    """Simulate a hop that discards APM trace context but forwards everything else."""
    return {k: v for k, v in headers.items() if k.lower() not in _APM_TRACE_HEADERS}


def _extract_baggage_only_context(trace_id_value=None, parent_id="987654321", **extra_baggage_items):
    """An inbound context carrying LLMObs context in baggage only, encoded and extracted through
    the propagator rather than hand-assembled.
    """
    baggage = {BAGGAGE_PARENT_ID_KEY: parent_id}
    if trace_id_value is not None:
        baggage[BAGGAGE_LLMOBS_TRACE_ID_KEY] = trace_id_value
    baggage.update(extra_baggage_items)
    headers = {}
    _BaggageHeader._inject(Context(baggage=baggage), headers)
    return HTTPPropagator.extract(headers)


def test_inject_writes_llmobs_context_to_baggage(llmobs):
    with llmobs.workflow("w", session_id="test-session") as span:
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    baggage = _extract_baggage(headers)
    assert baggage[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)
    assert baggage[BAGGAGE_ML_APP_KEY] == "unnamed-ml-app"
    assert baggage[BAGGAGE_SESSION_ID_KEY] == "test-session"
    assert baggage[BAGGAGE_LLMOBS_TRACE_ID_KEY] == get_llmobs_trace_id(span)


def test_injected_baggage_trace_id_is_canonical_hex(llmobs):
    with llmobs.workflow("w") as span:
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    baggage_value = _extract_baggage(headers)[BAGGAGE_LLMOBS_TRACE_ID_KEY]
    tag_value = span.context._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY)
    assert baggage_value == get_llmobs_trace_id(span)
    assert tag_value.isdigit()
    # Different encodings of the same ID, so a hop reading either carrier joins one trace.
    assert int(baggage_value, 16) == int(tag_value)


def test_baggage_round_trip_preserves_ambiguous_hex_trace_id(llmobs):
    """The payoff of a typed carrier: a 32-char hex ID that is all digits with no leading zero
    is indistinguishable from a decimal serialization, so the tag carrier's format guess
    mangles it. Baggage is declared hex, so nothing guesses.
    """
    ctx = _extract_baggage_only_context(_AMBIGUOUS_HEX_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_trace_id(span) == _AMBIGUOUS_HEX_TRACE_ID


def test_reinjecting_baggage_parent_preserves_both_formats(llmobs):
    """A pass-through hop (no local LLMObs span) must re-emit hex in baggage and decimal in the
    tag, not whichever format it happened to receive.
    """
    ctx = _extract_baggage_only_context(_HEX_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs._instance.tracer.trace("non-llmobs") as span:
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    assert _extract_baggage(headers)[BAGGAGE_LLMOBS_TRACE_ID_KEY] == _HEX_TRACE_ID
    assert span.context._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY) == _DECIMAL_TRACE_ID


def test_inject_does_not_leak_stale_baggage_between_calls(llmobs):
    """Baggage lives on the trace-shared Context, so a key that does not apply to this request
    must be removed rather than left behind from an earlier injection in the same trace.
    """
    with llmobs.workflow("root"):
        with llmobs.agent(name="researcher") as agent_span:
            agent_headers = {}
            HTTPPropagator.inject(agent_span.context, agent_headers)
        with llmobs.tool(name="t") as tool_span:
            headers = {}
            HTTPPropagator.inject(tool_span.context, headers)
    assert _extract_baggage(agent_headers)[BAGGAGE_PARENT_AGENT_NAME_KEY] == "researcher"
    assert BAGGAGE_PARENT_AGENT_NAME_KEY not in _extract_baggage(headers)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("a" * 600, "a" * BAGGAGE_AGENT_NAME_MAX_ENCODED_BYTES),
        # Each emoji percent-encodes to 12 bytes, so 10 fit in 128.
        ("\U0001f600" * 600, "\U0001f600" * 10),
    ],
)
def test_inject_baggage_caps_agent_name_by_encoded_bytes(llmobs, name, expected):
    """The cap counts encoded bytes, which is what the baggage budget counts, and never splits a character."""
    with llmobs.agent(name=name) as agent_span:
        headers = {}
        HTTPPropagator.inject(agent_span.context, headers)
    baggage = _extract_baggage(headers)
    assert baggage[BAGGAGE_PARENT_AGENT_NAME_KEY] == expected
    assert baggage[BAGGAGE_PARENT_AGENT_ID_KEY] == str(agent_span.span_id)


def test_inject_skips_an_oversized_llmobs_value_and_keeps_the_rest(llmobs):
    """An oversized value would stop the encoder and drop every item after it, so it is not sent."""
    with llmobs.workflow("w", session_id="s" * 9000) as span:
        span.context.set_baggage_item("tenant", "acme")
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    baggage = _extract_baggage(headers)
    assert BAGGAGE_SESSION_ID_KEY not in baggage
    assert baggage[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)
    assert "llmobs.sampling_decision" in baggage
    assert baggage["tenant"] == "acme"


@pytest.mark.parametrize("kwargs", [{"session_id": " "}, {"ml_app": " "}])
def test_inject_skips_blank_llmobs_values(llmobs, kwargs):
    """An empty member makes the receiving extractor reject the whole header, user baggage included."""
    with llmobs.workflow("w", **kwargs) as span:
        span.context.set_baggage_item("tenant", "acme")
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    baggage = _extract_baggage(headers)
    assert baggage["tenant"] == "acme"
    assert baggage[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)


def test_inject_skips_a_blank_agent_name(llmobs):
    with llmobs.agent(name=" ") as agent_span:
        agent_span.context.set_baggage_item("tenant", "acme")
        headers = {}
        HTTPPropagator.inject(agent_span.context, headers)
    baggage = _extract_baggage(headers)
    assert baggage["tenant"] == "acme"
    assert BAGGAGE_PARENT_AGENT_NAME_KEY not in baggage
    assert baggage[BAGGAGE_PARENT_AGENT_ID_KEY] == str(agent_span.span_id)


def test_llmobs_items_come_first_at_the_item_limit(llmobs):
    """At the 64-item limit the llmobs.* items are kept and the last application items are dropped."""
    with llmobs.workflow("w") as span:
        for i in range(64):
            span.context.set_baggage_item("app%d" % i, "v")
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    baggage = _extract_baggage(headers)
    llmobs_keys = [k for k in baggage if k.startswith("llmobs.")]
    assert {BAGGAGE_PARENT_ID_KEY, BAGGAGE_LLMOBS_TRACE_ID_KEY} <= set(llmobs_keys)
    assert len(baggage) == 64
    assert [k for k in baggage if k.startswith("app")] == ["app%d" % i for i in range(64 - len(llmobs_keys))]


def test_llmobs_context_survives_dropped_apm_trace_headers(llmobs, llmobs_events):
    """The Bits-chat shape, end to end: an intermediary strips the APM trace headers to start a
    fresh local trace, and every piece of LLMObs context still crosses the hop in baggage.
    """
    with llmobs.agent(name="upstream_agent", session_id="upstream-session", ml_app="upstream-ml-app") as upstream:
        headers = llmobs.inject_distributed_headers({}, span=upstream)
        upstream_trace_id = get_llmobs_trace_id(upstream)
        upstream_span_id = str(upstream.span_id)
        upstream_sample_rate = get_llmobs_sample_rate(upstream)
        upstream_sampling_decision = get_llmobs_sampling_decision(upstream)

    forwarded = _drop_apm_trace_headers(headers)
    assert "baggage" in forwarded
    assert not [h for h in forwarded if h.lower().startswith("x-datadog")]

    llmobs.activate_distributed_headers(forwarded)
    with llmobs.tool(name="downstream_tool") as downstream:
        assert get_llmobs_parent_id(downstream) == upstream_span_id
        assert get_llmobs_trace_id(downstream) == upstream_trace_id
        assert get_llmobs_ml_app(downstream) == "upstream-ml-app"
        assert get_llmobs_session_id(downstream) == "upstream-session"
        assert get_llmobs_sample_rate(downstream) == upstream_sample_rate
        assert get_llmobs_sampling_decision(downstream) == upstream_sampling_decision
    downstream_event = [e for e in llmobs_events if e["name"] == "downstream_tool"][0]
    assert downstream_event["meta"]["agent_attribution"] == {
        "pagent_name": "upstream_agent",
        "pagent_span_id": upstream_span_id,
    }


def test_activate_prefers_baggage_when_carriers_agree(llmobs):
    """Both carriers written by one hop: baggage wins, so its hex trace ID needs no format guess."""
    ctx = _make_upstream_llmobs_context(_AMBIGUOUS_WIRE_TRACE_ID, parent_id="111111111")
    ctx.set_baggage_item(BAGGAGE_PARENT_ID_KEY, "111111111")
    ctx.set_baggage_item(BAGGAGE_LLMOBS_TRACE_ID_KEY, _AMBIGUOUS_HEX_TRACE_ID)
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == "111111111"
        assert get_llmobs_trace_id(span) == _AMBIGUOUS_HEX_TRACE_ID


def test_activate_uses_tags_when_baggage_is_stale(llmobs):
    """A -> B -> C where B rewrites only the tags: the tag parent differs from the baggage parent,
    so every field comes from the tags (B), none from A's forwarded baggage.
    """
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID, parent_id="111111111")
    ctx._meta[PROPAGATED_ML_APP_KEY] = "app-b"
    ctx.set_baggage_item(BAGGAGE_PARENT_ID_KEY, "222222222")
    ctx.set_baggage_item(BAGGAGE_LLMOBS_TRACE_ID_KEY, "ab" * 16)
    ctx.set_baggage_item(BAGGAGE_ML_APP_KEY, "app-a")
    ctx.set_baggage_item(BAGGAGE_SESSION_ID_KEY, "session-a")
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == "111111111"
        assert get_llmobs_trace_id(span) == _HEX_TRACE_ID
        assert get_llmobs_ml_app(span) == "app-b"
        assert get_llmobs_session_id(span) != "session-a"


def test_activate_ignores_baggage_on_restart(llmobs):
    """`restart` drops the inbound trace but keeps baggage; LLMObs must not continue across it."""
    ctx = _extract_baggage_only_context(_HEX_TRACE_ID)
    with mock.patch.object(config, "_propagation_behavior_extract", "restart"):
        llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == ROOT_PARENT_ID
        assert get_llmobs_trace_id(span) != _HEX_TRACE_ID


def test_activate_distributed_headers_without_any_context_does_not_raise(llmobs):
    llmobs.activate_distributed_headers({})
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == ROOT_PARENT_ID


def test_inject_does_not_write_llmobs_items_to_shared_baggage(llmobs):
    """Concurrent injections from one trace share span.context._baggage, so the request-scoped
    items must only go on the request.
    """
    with llmobs.workflow("w") as span:
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    assert _extract_baggage(headers)[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)
    assert not [k for k in span.context.get_all_baggage_items() if k.startswith("llmobs.")]


def test_inject_replaces_inbound_llmobs_baggage(llmobs):
    """Inbound `llmobs.*` items stay on the extracted context; they must not be forwarded."""
    inbound = _extract_baggage_only_context(_HEX_TRACE_ID, parent_id="987654321", **{"user.id": "u1"})
    llmobs._instance.tracer.context_provider.activate(inbound)
    with llmobs.workflow("w") as span:
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    baggage = _extract_baggage(headers)
    assert baggage[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)
    assert baggage["user.id"] == "u1"
    assert headers["baggage"].count("llmobs.parent_id=") == 1


def test_inject_without_llmobs_context_sends_no_llmobs_baggage(llmobs):
    with llmobs._instance.tracer.trace("non-llmobs") as span:
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    assert not [k for k in _extract_baggage(headers) if k.startswith("llmobs.")]


def test_inject_merges_caller_baggage_header_inside_llmobs_span(llmobs):
    """The caller's members are kept after ours, verbatim, so W3C properties survive."""
    headers = {"baggage": "tenant=a;scope=internal,llmobs.parent_id=1"}
    with llmobs.workflow("w") as span:
        HTTPPropagator.inject(span.context, headers)
    assert headers["baggage"].endswith(",tenant=a;scope=internal")
    assert headers["baggage"].count("llmobs.parent_id=") == 1
    assert _extract_baggage(headers)[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)


def test_inject_merges_caller_baggage_header_with_capitalized_key(llmobs):
    headers = {"Baggage": "tenant=acme"}
    with llmobs.workflow("w") as span:
        HTTPPropagator.inject(span.context, headers)
    assert [k for k in headers if k.lower() == "baggage"] == ["baggage"]
    baggage = _extract_baggage(headers)
    assert baggage["tenant"] == "acme"
    assert baggage[BAGGAGE_PARENT_ID_KEY] == str(span.span_id)


def test_reused_headers_drop_stale_llmobs_baggage(llmobs):
    """A dict reused after an LLMObs injection must not carry the earlier request's parent."""
    headers = {}
    with llmobs.workflow("w") as span:
        HTTPPropagator.inject(span.context, headers)
    assert BAGGAGE_PARENT_ID_KEY in _extract_baggage(headers)
    with llmobs._instance.tracer.trace("non-llmobs") as span:
        HTTPPropagator.inject(span.context, headers)
    assert "baggage" not in headers


def test_reused_headers_keep_caller_baggage_and_drop_stale_llmobs_baggage(llmobs):
    headers = {"baggage": "tenant=a"}
    with llmobs.workflow("w") as span:
        HTTPPropagator.inject(span.context, headers)
    with llmobs._instance.tracer.trace("non-llmobs") as span:
        HTTPPropagator.inject(span.context, headers)
    assert headers["baggage"] == "tenant=a"


def test_inject_context_baggage_wins_over_caller_header(llmobs):
    llmobs._instance.tracer.context_provider.activate(Context(trace_id=123, span_id=456, baggage={"tenant": "ctx"}))
    headers = {"baggage": "tenant=caller"}
    with llmobs.workflow("w") as span:
        HTTPPropagator.inject(span.context, headers)
    assert _extract_baggage(headers)["tenant"] == "ctx"


def test_thread_pool_child_keeps_its_own_trace_after_injection(llmobs, patched_futures):
    """An injection from one LLMObs trace must not leak its trace ID into a thread-pool child of
    another LLMObs trace under the same APM trace.
    """
    import concurrent.futures

    def child():
        with llmobs.tool("t") as t:
            return get_llmobs_trace_id(t)

    with llmobs._instance.tracer.trace("request"):
        with llmobs.workflow("w1") as w1:
            HTTPPropagator.inject(w1.context, {})
        with llmobs.workflow("w2") as w2:
            with concurrent.futures.ThreadPoolExecutor(1) as ex:
                child_trace_id = ex.submit(child).result()
    assert child_trace_id == get_llmobs_trace_id(w2)
    assert child_trace_id != get_llmobs_trace_id(w1)


def test_asyncio_child_keeps_its_own_trace_after_injection(llmobs, patched_asyncio):
    import asyncio

    async def child():
        with llmobs.tool("t") as t:
            return get_llmobs_trace_id(t)

    async def main():
        with llmobs._instance.tracer.trace("request"):
            with llmobs.workflow("w1") as w1:
                HTTPPropagator.inject(w1.context, {})
            with llmobs.workflow("w2") as w2:
                child_trace_id = await asyncio.create_task(child())
        return get_llmobs_trace_id(w2), child_trace_id

    w2_trace_id, child_trace_id = asyncio.run(main())
    assert child_trace_id == w2_trace_id


def test_thread_pool_child_ignores_inbound_placeholder_trace_id(llmobs, patched_futures):
    """An inbound request made outside any LLMObs span carries no usable parent; its trace ID must
    not replace the local root's in thread-pool children.
    """
    import concurrent.futures

    inbound = _extract_baggage_only_context("cd" * 16, parent_id=ROOT_PARENT_ID)
    llmobs._instance.tracer.context_provider.activate(inbound)
    llmobs._instance._activate_llmobs_distributed_context({}, inbound)

    def child():
        with llmobs.tool("t") as t:
            return get_llmobs_trace_id(t)

    with llmobs.workflow("w") as w:
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            child_trace_id = ex.submit(child).result()
    assert child_trace_id == get_llmobs_trace_id(w)
    assert child_trace_id != "cd" * 16


def test_activate_falls_back_to_tags_when_no_baggage(llmobs):
    """An upstream on a pre-baggage SDK still propagates through the tag carrier."""
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID, parent_id="111111111")
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == "111111111"
        assert get_llmobs_trace_id(span) == _HEX_TRACE_ID


def test_agent_version_propagates_across_asyncio_task(llmobs, llmobs_events, patched_asyncio):
    import asyncio

    async def main():
        with llmobs.agent(name="my_agent", version="v3"):

            async def child():
                with llmobs.tool(name="async_tool"):
                    pass

            await asyncio.create_task(child())

    asyncio.run(main())
    matches = [e for e in llmobs_events if e["name"] == "async_tool"]
    assert len(matches) == 1
    assert "agent_version:v3" in matches[0]["tags"]


def test_agent_version_propagates_across_thread_pool(llmobs, llmobs_events, patched_futures):
    import concurrent.futures

    def child():
        with llmobs.tool(name="thread_tool"):
            pass

    with llmobs.agent(name="my_agent", version="v3"):
        with concurrent.futures.ThreadPoolExecutor() as executor:
            executor.submit(child).result()
    matches = [e for e in llmobs_events if e["name"] == "thread_tool"]
    assert len(matches) == 1
    assert "agent_version:v3" in matches[0]["tags"]


def test_agent_version_not_propagated_across_services(llmobs):
    with llmobs.agent(name="my_agent", version="v3"):
        with llmobs.tool(name="my_tool") as tool_span:
            headers = llmobs.inject_distributed_headers({}, span=tool_span)
    assert "v3" not in json.dumps(headers)


def test_inject_no_stale_agent_attribution_after_agent_finishes(llmobs):
    """A sibling with no agent ancestor must not inherit the agent that injected before it.

    ``Context._meta`` is trace-scoped and shared, so attribution written while inside the agent
    outlives the agent span unless it is cleared.
    """
    with llmobs.workflow(name="handle_request"):
        with llmobs.agent(name="triage"):
            llmobs.inject_distributed_headers({})
        with llmobs.tool(name="write_audit_log"):
            headers = llmobs.inject_distributed_headers({})
    tags_header = headers.get("x-datadog-tags", "")
    assert "_dd.p.llmobs_pagent_span_id" not in tags_header
    assert "_dd.p.llmobs_pagent_name" not in tags_header


def test_inject_no_stale_agent_attribution_across_asyncio_task(llmobs, patched_asyncio):
    """Same guard for the in-process task path, which stamps via _current_trace_context()."""
    import asyncio

    holder = {}

    async def main():
        with llmobs.workflow(name="root"):
            with llmobs.agent(name="triage"):

                async def under_agent():
                    with llmobs.tool(name="agent_tool"):
                        pass

                await asyncio.create_task(under_agent())
            with llmobs.tool(name="sibling"):
                holder["ctx"] = llmobs._instance._current_trace_context()

    asyncio.run(main())
    assert holder["ctx"]._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) is None
    assert holder["ctx"]._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) is None


def test_inject_stale_agent_name_not_paired_with_new_id(llmobs):
    """An id-only upstream must not pick up a name left behind by an earlier agent."""
    with llmobs.workflow(name="root"):
        with llmobs.agent(name="first_agent"):
            llmobs.inject_distributed_headers({})
        ctx = Context(trace_id=1, span_id=2)
        ctx._meta[PROPAGATED_PARENT_AGENT_NAME_KEY] = "first_agent"
        _stamp_agent_attribution(ctx._meta, None, "987654321")
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == "987654321"
    assert ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) is None


def test_queued_work_keeps_agent_attribution_when_sibling_clears(llmobs):
    """Work queued under an agent keeps its attribution when a later sibling clears.

    The task and thread hooks store _current_trace_context() when work is submitted and
    activate it once that work runs. The returned context therefore has to be a snapshot: if it
    shared the trace-level _meta, the clear performed by a sibling span with no agent ancestor
    would strip the queued work's attribution before it ever ran.
    """
    with llmobs.workflow(name="handle_request"):
        with llmobs.agent(name="triage") as agent_span:
            queued_ctx = llmobs._instance._current_trace_context()
        agent_span_id = str(agent_span.span_id)
        assert queued_ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == agent_span_id

        with llmobs.tool(name="write_audit_log"):
            sibling_ctx = llmobs._instance._current_trace_context()

        # The sibling has no agent ancestor, so it propagates nothing.
        assert sibling_ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) is None
        assert sibling_ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) is None

        # The queued context is unaffected by that clear and still names the agent.
        assert queued_ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == agent_span_id
        assert queued_ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY) == "triage"

        # The root cause: the trace-level _meta was never written to in the first place.
        assert PROPAGATED_PARENT_AGENT_ID_KEY not in agent_span.context._meta
        assert PROPAGATED_PARENT_AGENT_NAME_KEY not in agent_span.context._meta


def test_current_trace_context_does_not_mutate_shared_trace_meta(llmobs):
    """The snapshot must not leak this span's per-span values into trace-level state."""
    with llmobs.workflow(name="root") as root_span:
        with llmobs.agent(name="triage") as agent_span:
            ctx = llmobs._instance._current_trace_context()
            # A snapshot, not the live context the active span carries.
            assert ctx is not agent_span.context
            assert ctx._meta is not agent_span.context._meta
            # Identity is preserved, so activating the snapshot rejoins the same trace at the
            # same point.
            assert ctx.trace_id == agent_span.context.trace_id
            assert ctx.span_id == agent_span.context.span_id
            # The attribution landed on the snapshot and nowhere else.
            assert ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY) == str(agent_span.span_id)
            assert PROPAGATED_PARENT_AGENT_ID_KEY not in agent_span.context._meta
        assert PROPAGATED_PARENT_AGENT_ID_KEY not in root_span.context._meta


def test_inject_agent_attribution_still_set_for_child_inside_agent(llmobs):
    """No over-clearing: a child inside the agent still propagates the agent."""
    with llmobs.workflow(name="root"):
        with llmobs.agent(name="triage") as agent_span:
            with llmobs.tool(name="agent_tool"):
                headers = llmobs.inject_distributed_headers({})
    tags_header = headers.get("x-datadog-tags", "")
    assert f"_dd.p.llmobs_pagent_span_id={agent_span.span_id}" in tags_header
    assert "_dd.p.llmobs_pagent_name=triage" in tags_header


@pytest.mark.parametrize("trace_id", [None, _DECIMAL_TRACE_ID])
def test_distributed_context_keeps_application_without_apm_parent(llmobs, trace_id):
    ctx = _make_upstream_llmobs_context(trace_id)
    ctx._meta[PROPAGATED_ML_APP_KEY] = "remote-app"
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("detached-child") as span:
        assert get_llmobs_ml_app(span) == "remote-app"


def test_session_survives_baggage_only_pass_through_hop(llmobs):
    """A -> (APM headers dropped) -> B, with no LLMObs span in B -> C: the session must reach C."""
    with llmobs.workflow("a", session_id="sess-1") as a:
        headers = llmobs.inject_distributed_headers({}, span=a)
    llmobs.activate_distributed_headers(_drop_apm_trace_headers(headers))
    with llmobs._instance.tracer.trace("http.client") as span:
        outbound = {}
        HTTPPropagator.inject(span.context, outbound)
    downstream_ctx = HTTPPropagator.extract(outbound)
    assert downstream_ctx.get_baggage_item(BAGGAGE_SESSION_ID_KEY) == "sess-1"
    assert downstream_ctx._meta.get(PROPAGATED_SESSION_ID_KEY) == "sess-1"


def test_baggage_merge_failure_does_not_escape_inject():
    """The merge reads trace-shared baggage that another thread can mutate; a failure there must stay
    inside the encoder's guard instead of failing the request.
    """

    class _FailingItems(dict):
        def items(self):
            raise RuntimeError("dictionary changed size during iteration")

    headers = {}
    _BaggageHeader._inject(Context(), headers, _FailingItems({BAGGAGE_PARENT_ID_KEY: "1"}))
    assert "baggage" not in headers


@pytest.mark.parametrize(
    "tag_parent,baggage_parent,expected",
    [
        (None, "222222222", "baggage"),
        ("111111111", "111111111", "baggage"),
        ("111111111", None, "tags"),
        ("111111111", "222222222", "stale_baggage"),
        (None, None, "none"),
    ],
)
def test_activate_records_carrier_decision(llmobs, tag_parent, baggage_parent, expected):
    ctx = Context(trace_id=123456789, span_id=987654321)
    if tag_parent is not None:
        ctx._meta[PROPAGATED_PARENT_ID_KEY] = tag_parent
    if baggage_parent is not None:
        ctx.set_baggage_item(BAGGAGE_PARENT_ID_KEY, baggage_parent)
    with mock.patch("ddtrace.llmobs._llmobs.telemetry.record_activate_distributed_headers") as record:
        llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    assert record.call_args.kwargs["carrier"] == expected


def test_activate_records_no_carrier_under_restart(llmobs):
    ctx = _extract_baggage_only_context(_HEX_TRACE_ID)
    with mock.patch.object(config, "_propagation_behavior_extract", "restart"):
        with mock.patch("ddtrace.llmobs._llmobs.telemetry.record_activate_distributed_headers") as record:
            llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    assert record.call_args.kwargs["carrier"] == "none"


def test_record_activate_distributed_headers_adds_carrier_tag():
    from ddtrace.llmobs import _telemetry

    with mock.patch.object(_telemetry, "telemetry_writer") as writer:
        _telemetry.record_activate_distributed_headers(None, carrier="stale_baggage")
        _telemetry.record_activate_distributed_headers("missing_parent_id")
    first, second = (c.kwargs["tags"] for c in writer.add_count_metric.call_args_list)
    assert ("carrier", "stale_baggage") in first
    assert not [t for t in second if t[0] == "carrier"]


def test_inject_without_llmobs_context_leaves_caller_baggage_header_untouched(llmobs):
    """With nothing to add, the caller's header must pass through as sent, W3C properties included."""
    with llmobs._instance.tracer.trace("non-llmobs") as span:
        headers = {"baggage": "tenant=a;scope=internal"}
        HTTPPropagator.inject(span.context, headers)
    assert headers["baggage"] == "tenant=a;scope=internal"


def _tags_and_baggage_context(baggage_trace_id, tag_parent="111", baggage_parent="111"):
    ctx = _make_upstream_llmobs_context(_DECIMAL_TRACE_ID, parent_id=tag_parent)
    ctx.set_baggage_item(BAGGAGE_PARENT_ID_KEY, baggage_parent)
    if baggage_trace_id is not None:
        ctx.set_baggage_item(BAGGAGE_LLMOBS_TRACE_ID_KEY, baggage_trace_id)
    return ctx


@pytest.mark.parametrize(
    "bad", ["-1", "a" * 33, "1" * 42, "0" * 32 + "1", "0123", "ABCDEF0123456789ABCDEF0123456789", "\u00b2"]
)
def test_activate_falls_back_to_the_tag_trace_id_when_baggage_is_not_canonical(llmobs, bad):
    llmobs._instance._activate_llmobs_distributed_context({}, _tags_and_baggage_context(bad))
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == "111"
        assert get_llmobs_trace_id(span) == _HEX_TRACE_ID


def test_activate_falls_back_to_the_apm_trace_id_when_baggage_alone_is_not_canonical(llmobs):
    ctx = _extract_baggage_only_context("-1", parent_id="111")
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_parent_id(span) == "111"
        assert get_llmobs_trace_id(span) != "-1"


def test_activate_accepts_a_64_bit_decimal_baggage_trace_id(llmobs):
    ctx = _extract_baggage_only_context("12345", parent_id="111")
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_trace_id(span) == "12345"


def test_activate_fills_fields_missing_from_baggage_from_matching_tags(llmobs):
    ctx = _tags_and_baggage_context(_HEX_TRACE_ID)
    ctx._meta[PROPAGATED_SAMPLE_RATE] = "0.5"
    ctx._meta[PROPAGATED_SAMPLING_DECISION] = "0"
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_sample_rate(span) == "0.5"
        assert get_llmobs_sampling_decision(span) == "0"


def test_activate_prefers_baggage_values_over_matching_tags(llmobs):
    ctx = _tags_and_baggage_context(_HEX_TRACE_ID)
    ctx._meta[PROPAGATED_SESSION_ID_KEY] = "from-tags"
    ctx.set_baggage_item(BAGGAGE_SESSION_ID_KEY, "from-baggage")
    llmobs._instance._activate_llmobs_distributed_context({}, ctx)
    with llmobs.workflow("w") as span:
        assert get_llmobs_session_id(span) == "from-baggage"


def test_activating_empty_headers_clears_the_previous_request_context(llmobs):
    """Two requests in sequence on one thread: the second, with no LLMObs context, starts a new trace."""
    with llmobs.workflow("first") as first:
        headers = llmobs.inject_distributed_headers({}, span=first)
    llmobs.activate_distributed_headers(headers)
    llmobs.activate_distributed_headers({})
    with llmobs.workflow("second") as second:
        assert get_llmobs_parent_id(second) == ROOT_PARENT_ID
        assert get_llmobs_trace_id(second) != get_llmobs_trace_id(first)


def test_inject_baggage_sends_this_requests_sampling_decision(llmobs):
    """Another LLMObs trace under the same APM trace can rewrite the shared _meta decision during this
    injection; baggage must carry the decision this request computed.
    """

    def other_injection(meta, *args):
        meta[PROPAGATED_SAMPLING_DECISION] = "0"

    with llmobs.workflow("w") as span:
        with mock.patch("ddtrace.llmobs._llmobs._stamp_agent_attribution", side_effect=other_injection):
            headers = {}
            HTTPPropagator.inject(span.context, headers)
        decision = get_llmobs_sampling_decision(span)
    assert decision == "1"
    assert _extract_baggage(headers)["llmobs.sampling_decision"] == "1"


def test_inject_baggage_does_not_send_a_stale_sampling_decision(llmobs):
    """With no decision of its own, the request sends none, not one left in _meta by another trace."""
    llmobs._instance._activate_llmobs_distributed_context({}, _extract_baggage_only_context(_HEX_TRACE_ID))
    with llmobs._instance.tracer.trace("non-llmobs") as span:
        span.context._meta[PROPAGATED_SAMPLING_DECISION] = "0"
        headers = {}
        HTTPPropagator.inject(span.context, headers)
    assert "llmobs.sampling_decision" not in _extract_baggage(headers)


def test_baggage_tags_copied_to_nested_llmobs_spans(llmobs):
    headers = {
        "traceparent": f"00-{_HEX_TRACE_ID}-0000000000000001-01",
        "baggage": "user.id=alice,session.id=rum-sess-1,account.id=acct-9,ignored=secret",
    }
    ctx = HTTPPropagator.extract(headers)
    llmobs._instance.tracer.context_provider.activate(ctx)

    with llmobs._instance.tracer.trace("http.request"):
        with llmobs._instance.tracer.trace("app.handler"):
            with llmobs.workflow("chat") as wf_span:
                with llmobs.llm("gpt-4o", model_provider="openai") as llm_span:
                    pass

    for span in (wf_span, llm_span):
        tags = get_llmobs_tags(span)
        assert tags["baggage.user.id"] == "alice"
        assert tags["baggage.session.id"] == "rum-sess-1"
        assert tags["baggage.account.id"] == "acct-9"
        assert "baggage.ignored" not in tags
        assert get_llmobs_session_id(span) is None
        assert "session_id" not in tags

    event = llmobs._instance._llmobs_span_event(llm_span)
    assert "baggage.user.id:alice" in event["tags"]
    assert "baggage.session.id:rum-sess-1" in event["tags"]
    assert "baggage.account.id:acct-9" in event["tags"]


def test_baggage_tags_do_not_override_llmobs_session_id_and_annotate_wins(llmobs):
    ctx = HTTPPropagator.extract({"baggage": "user.id=alice,session.id=rum-sess-1"})
    llmobs._instance.tracer.context_provider.activate(ctx)

    with llmobs.workflow("chat", session_id="conv-42") as span:
        llmobs.annotate(span, tags={"baggage.user.id": "override"})

    tags = get_llmobs_tags(span)
    assert get_llmobs_session_id(span) == "conv-42"
    assert tags["session_id"] == "conv-42"
    assert tags["baggage.session.id"] == "rum-sess-1"
    assert tags["baggage.user.id"] == "override"


def test_baggage_tags_wildcard_excludes_internal_llmobs_keys(llmobs, monkeypatch):
    monkeypatch.setattr(config, "_baggage_tag_keys", ["*"])

    with llmobs.workflow("upstream", session_id="conv-1") as upstream:
        upstream.context.set_baggage_item("user.id", "alice")
        upstream.context.set_baggage_item("custom.key", "val")
        upstream.context.set_baggage_item(ANNOTATIONS_CONTEXT_ID, "ctx-1")
        upstream.context.set_baggage_item(EXPERIMENT_ID_KEY, "exp-1")
        headers = {}
        HTTPPropagator.inject(upstream.context, headers)

    llmobs.activate_distributed_headers(headers)
    with llmobs.workflow("downstream") as downstream:
        pass

    tags = get_llmobs_tags(downstream)
    assert tags["baggage.user.id"] == "alice"
    assert tags["baggage.custom.key"] == "val"
    assert tags["experiment_id"] == "exp-1"
    assert not any(k.startswith("baggage.llmobs.") for k in tags)
    assert f"baggage.{ANNOTATIONS_CONTEXT_ID}" not in tags
    assert not any(k.startswith("baggage._ml_obs.") for k in tags)


def test_baggage_tags_disabled_when_baggage_tag_keys_empty(llmobs, monkeypatch):
    monkeypatch.setattr(config, "_baggage_tag_keys", [])
    ctx = HTTPPropagator.extract({"baggage": "user.id=alice,session.id=rum-sess-1"})
    llmobs._instance.tracer.context_provider.activate(ctx)

    with llmobs.workflow("chat") as span:
        pass

    tags = get_llmobs_tags(span)
    assert "baggage.user.id" not in tags
    assert "baggage.session.id" not in tags


def test_baggage_tags_ignore_programmatic_set_baggage_item(llmobs):
    with llmobs._instance.tracer.trace("http.request") as root:
        root.context.set_baggage_item("user.id", "local-only")
        with llmobs.workflow("chat") as span:
            pass

    tags = get_llmobs_tags(span)
    assert "baggage.user.id" not in tags
