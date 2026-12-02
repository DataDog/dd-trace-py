import os

import pytest


_IMPLEMENTATIONS = ["candidate"]
if os.environ.get("_DD_EXECUTION_STATE_BASELINE"):
    _IMPLEMENTATIONS.append("baseline")


@pytest.mark.subprocess(
    env={
        "DD_TRACE_ENABLED": "false",
        "DD_REMOTE_CONFIGURATION_ENABLED": "false",
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
        "OTEL_PYTHON_CONTEXT": "ddcontextvars_context",
    },
    parametrize={"IMPLEMENTATION": _IMPLEMENTATIONS, "SEMANTICS_STATE": ["unset", "false", "true"]},
    err=None,
)
def test_legacy_execution_state_compatibility():
    import os
    from pathlib import Path
    import sys
    from wsgiref.util import setup_testing_defaults

    state = os.environ["SEMANTICS_STATE"]
    os.environ.pop("DD_TRACE_OTEL_SEMANTICS_ENABLED", None)
    modern = state == "true" and os.environ["IMPLEMENTATION"] == "candidate"
    if state != "unset":
        os.environ["DD_TRACE_OTEL_SEMANTICS_ENABLED"] = state
    if os.environ["IMPLEMENTATION"] == "baseline":
        sys.path.insert(0, os.environ["_DD_EXECUTION_STATE_BASELINE"])

    import ddtrace
    from ddtrace.contrib.internal.wsgi.wsgi import DDWSGIMiddleware
    from ddtrace.internal import core
    from ddtrace.trace import tracer

    if os.environ["IMPLEMENTATION"] == "baseline":
        assert (
            Path(ddtrace.__file__).resolve().is_relative_to(Path(os.environ["_DD_EXECUTION_STATE_BASELINE"]).resolve())
        )

    with tracer.trace("caller") as caller:
        with core.context_with_data("operation") as operation:
            with tracer.trace("child") as child:
                assert child.parent_id == caller.span_id
                assert core.current is operation
            assert tracer.current_span() is caller
        assert core.current is operation.parent
        assert tracer.current_span() is caller

        observed = []

        def app(environ, start_response):
            observed.append(tracer.current_span()._parent)
            start_response("200 OK", [])
            return [b"ok"]

        environ = {}
        setup_testing_defaults(environ)
        environ.update(HTTP_X_DATADOG_TRACE_ID="123", HTTP_X_DATADOG_PARENT_ID="456")
        response = DDWSGIMiddleware(app)(environ, lambda *args: None)
        assert list(response) == [b"ok"]
        response.close()
        assert observed[-1].parent_id == 456
        assert tracer.current_span() is (caller if modern else None)
        tracer.context_provider.activate(caller)

        from opentelemetry import context
        from opentelemetry import trace

        from ddtrace.opentelemetry import TracerProvider

        empty = context.attach(context.Context())
        assert tracer.current_span() is (None if modern else caller)
        context.detach(empty)
        b = TracerProvider().get_tracer(__name__).start_span("independent", context=context.Context())
        token = context.attach(trace.set_span_in_context(b))
        context.detach(token)
        assert tracer.current_span() is (caller if modern else b._ddspan)
        b.end()
        assert tracer.current_span() is (caller if modern else None)
        tracer.context_provider.activate(caller)
