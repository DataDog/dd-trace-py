from importlib.util import find_spec
from unittest import mock

import opentelemetry
from opentelemetry.trace import set_span_in_context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
import pytest

from ddtrace import config
from ddtrace._trace.processor import SpanProcessor
from ddtrace.constants import AUTO_KEEP
from ddtrace.contrib.internal.flask.patch import flask_version
from ddtrace.internal.opentelemetry.trace import OTEL_VERSION
from tests.contrib.flask.test_flask_snapshot import flask_client  # noqa:F401
from tests.contrib.flask.test_flask_snapshot import flask_default_env  # noqa:F401
from tests.opentelemetry.utils import worker_port


def test_otel_compatible_tracer_is_returned_by_tracer_provider():
    ddtrace_traceprovider = opentelemetry.trace.get_tracer_provider()
    otel_compatible_tracer = ddtrace_traceprovider.get_tracer("some_tracer")
    assert isinstance(otel_compatible_tracer, opentelemetry.trace.Tracer)


def test_otel_creation_attributes(oteltracer):
    attributes = {"customer.tier": "premium"}
    with oteltracer.start_span("operation", kind=opentelemetry.trace.SpanKind.SERVER, attributes=attributes) as span:
        assert span._ddspan.get_tag("customer.tier") == "premium"
        assert span._ddspan.get_tag("span.kind") == "server"
    assert attributes == {"customer.tier": "premium"}


@pytest.mark.parametrize("semantics_enabled", [False, True])
@pytest.mark.parametrize("kind", [opentelemetry.trace.SpanKind.SERVER, opentelemetry.trace.SpanKind.INTERNAL])
@pytest.mark.parametrize("attribute", ["client", ("client", "producer"), (), []])
def test_otel_creation_span_kind(oteltracer, semantics_enabled, kind, attribute):
    attributes = {"span.kind": attribute}
    expected_kind = attribute if isinstance(attribute, str) else kind.name.lower()
    expected_tag = (
        expected_kind if isinstance(attribute, str) or kind is not opentelemetry.trace.SpanKind.INTERNAL else None
    )
    observed = []
    processor = mock.Mock(spec=SpanProcessor)
    processor.on_span_start.side_effect = lambda span: observed.append(span.get_tag("span.kind"))
    with (
        mock.patch.object(config, "_otel_trace_semantics_enabled", semantics_enabled),
        mock.patch.object(SpanProcessor, "__processors__", [processor]),
    ):
        with oteltracer.start_span("operation", kind=kind, attributes=attributes) as span:
            assert span.kind == expected_kind
            assert observed == [expected_tag]
            assert span._ddspan.get_tag("span.kind") == expected_tag
            if not isinstance(attribute, str):
                for index, value in enumerate(attribute):
                    assert span._ddspan.get_tag(f"span.kind.{index}") == value
    assert span._ddspan.name == expected_kind
    assert attributes == {"span.kind": attribute}


@pytest.mark.parametrize("semantics_enabled", [False, True])
@pytest.mark.parametrize("with_parent", [False, True])
def test_otel_creation_attribute_conversion_before_processors(oteltracer, semantics_enabled, with_parent):
    attributes = {
        "service.name": "creation-service",
        "resource.name": "creation-resource",
        "span.type": "web",
        "http.response.status_code": 201,
        "names": ("first", "second"),
        "counts": (1, 2),
        "flags": (True, False),
        "ratio": 0.5,
        "empty": (),
        "flag": True,
    }
    original_attributes = dict(attributes)
    keys = (set(attributes) - {"service.name"}) | {
        "http.status_code",
        "names.0",
        "names.1",
        "counts.0",
        "counts.1",
        "flags.0",
        "flags.1",
        "span.kind",
    }

    def state(span):
        return (
            span.service,
            span.resource,
            span.span_type,
            {key: span.get_tag(key) for key in keys},
            {key: span.get_metric(key) for key in keys},
        )

    parent = oteltracer.start_span("parent") if with_parent else None
    context = set_span_in_context(parent) if parent else None
    try:
        with (
            mock.patch.object(config, "_otel_trace_semantics_enabled", semantics_enabled),
            mock.patch.dict(config.service_mapping, {"creation-service": "mapped-service"}),
        ):
            with oteltracer.start_span(
                "operation", context=context, kind=opentelemetry.trace.SpanKind.SERVER
            ) as reference:
                reference.set_attributes(attributes)
                expected = state(reference._ddspan)

            observed = []
            processor = mock.Mock(spec=SpanProcessor)
            processor.on_span_start.side_effect = lambda span: observed.append(state(span))
            with mock.patch.object(SpanProcessor, "__processors__", [processor]):
                with oteltracer.start_span(
                    "operation", context=context, kind=opentelemetry.trace.SpanKind.SERVER, attributes=attributes
                ) as span:
                    processor.on_span_start.assert_called_once_with(span._ddspan)
                    assert observed == [expected]
                    assert state(span._ddspan) == expected
                    assert span._ddspan.get_tag("service.name") == "creation-service"
                    assert span._ddspan.get_tag("names.0") == "first"
                    assert span._ddspan.get_metric("counts.1") == 2
                    assert span._ddspan.get_metric("flag") == 1
                    assert span._ddspan.get_tag("flag") is None
                    assert span._ddspan.get_tag("flags.0") == "True"
                    assert span._ddspan.get_tag("flags.1") == "False"
                    assert span._ddspan.get_metric("flags.0") is None
                    if not semantics_enabled:
                        assert span._ddspan.service == "creation-service"
                        assert span._ddspan.resource == "creation-resource"
                        assert span._ddspan.span_type == "web"
                        assert span._ddspan.get_tag("http.status_code") == "201"
    finally:
        if parent:
            parent.end()
    assert attributes == original_attributes


def test_otel_creation_attributes_preserve_processor_updates(oteltracer):
    processor = mock.Mock(spec=SpanProcessor)
    processor.on_span_start.side_effect = lambda span: span.set_tag("initial", "processed")
    with mock.patch.object(SpanProcessor, "__processors__", [processor]):
        with oteltracer.start_span("operation", attributes={"initial": "created"}) as span:
            assert span._ddspan.get_tag("initial") == "processed"


@pytest.mark.parametrize("semantics_enabled", [False, True])
@pytest.mark.parametrize(
    "attributes",
    [
        {"manual.drop": False},
        {"manual.keep": True},
        {"manual.drop": 2},
        {"manual.keep": 2.5},
        {"manual.drop": ""},
        {"manual.keep": ""},
        {"_dd.measured": 2},
        {"net.target.port": 12.5},
        {"service.version": 2},
        {"service.version": "first", "version": 2},
        {"version": 2, "service.version": "last"},
    ],
)
def test_otel_creation_numeric_attribute_compatibility(oteltracer, semantics_enabled, attributes):
    keys = set(attributes) | {"version"}

    def state(span):
        return (
            span.context.sampling_priority,
            {key: span.get_tag(key) for key in keys},
            {key: span.get_metric(key) for key in keys},
        )

    with mock.patch.object(config, "_otel_trace_semantics_enabled", semantics_enabled):
        with oteltracer.start_span("parent") as parent:
            context = set_span_in_context(parent)
            parent._ddspan.context.sampling_priority = AUTO_KEEP
            with oteltracer.start_span("reference", context=context) as reference:
                reference.set_attributes(attributes)
                expected = state(reference._ddspan)

            parent._ddspan.context.sampling_priority = AUTO_KEEP
            observed = []
            processor = mock.Mock(spec=SpanProcessor)
            processor.on_span_start.side_effect = lambda span: observed.append(state(span))
            with mock.patch.object(SpanProcessor, "__processors__", [processor]):
                with oteltracer.start_span("operation", context=context, attributes=attributes) as span:
                    assert observed == [expected]
                    assert state(span._ddspan) == expected
            assert parent._ddspan.context.sampling_priority == expected[0]


@pytest.mark.parametrize("semantics_enabled", [False, True])
def test_otel_creation_service_entry_before_processors(oteltracer, semantics_enabled):
    with mock.patch.object(config, "_otel_trace_semantics_enabled", semantics_enabled):
        with oteltracer.start_span("parent") as parent:
            observed = []
            processor = mock.Mock(spec=SpanProcessor)
            processor.on_span_start.side_effect = lambda span: observed.append(span._service_entry_span)
            with mock.patch.object(SpanProcessor, "__processors__", [processor]):
                with oteltracer.start_span(
                    "child",
                    context=set_span_in_context(parent),
                    attributes={"service.name": "child-service", "span.type": "web"},
                ) as child:
                    assert child._ddspan.service == "child-service"
                    assert child._ddspan._service_entry_span is child._ddspan
                    assert observed == [child._ddspan]
                    assert child._ddspan._parent is parent._ddspan
                    assert child._ddspan._local_root is parent._ddspan
                    if not semantics_enabled:
                        assert child._ddspan.span_type == "web"


def test_datadog_creation_attributes_keep_tag_semantics(tracer):
    attributes = {"resource.name": "tagged-resource", "span.type": "web", "flag": True}
    with tracer.start_span("operation", attributes=attributes) as span:
        assert span.resource == "operation"
        assert span.span_type is None
        assert span.get_tag("resource.name") == "tagged-resource"
        assert span.get_tag("span.type") == "web"
        assert span.get_tag("flag") == "True"
        assert span.get_metric("flag") is None


@pytest.mark.snapshot(wait_for_num_traces=2, ignores=["meta.error.stack"])
def test_otel_start_span_record_exception(oteltracer):
    # Avoid mocking time_ns when Span is created. This is a workaround to resolve a rate limit bug.
    raised_span = oteltracer.start_span("test-raised-exception")
    with pytest.raises(Exception, match="Sorry Otel Span, I failed you"):
        # Mock _add_event (Python-level) to inject a static timestamp when none is provided.
        # wall_clock_ns() is in Rust and cannot be reached via mock.patch on Time.time_ns.
        from ddtrace._trace.span import Span as DDSpan

        _original_add_event = DDSpan._add_event

        def _add_event_with_fixed_ts(self, name, attributes=None, time_unix_nano=None):
            if time_unix_nano is None:
                time_unix_nano = 1716560261227739000
            return _original_add_event(self, name, attributes, time_unix_nano)

        with mock.patch.object(DDSpan, "_add_event", _add_event_with_fixed_ts):
            with raised_span:
                raised_span.record_exception(ValueError("Invalid Operation 1"))
                raise Exception("Sorry Otel Span, I failed you")

    with oteltracer.start_span("test-recorded-exception") as not_raised_span:
        not_raised_span.record_exception(
            IndexError("Invalid Operation 2"), {"exception.stuff": "thing 2"}, 1716560281337739
        )
        not_raised_span.record_exception(
            Exception("Real Exception"),
            {
                "exception.type": "RandoException",
                "exception.message": "MoonEar Fire!!!",
                "exception.stacktrace": "Fake traceback",
                "exception.details": "This is FAKE, I overwrote the real exception details",
            },
            1716560271237812,
        )


@pytest.mark.snapshot(wait_for_num_traces=1)
def test_otel_start_span_without_default_args(oteltracer):
    root = oteltracer.start_span("root-span")
    otel_span = oteltracer.start_span(
        "test-start-span",
        context=set_span_in_context(root),
        kind=opentelemetry.trace.SpanKind.CLIENT,
        attributes={"start_span_tag": "start_span_val"},
        links=None,
        start_time=0,
        record_exception=False,
        set_status_on_exception=False,
    )
    assert otel_span._ddspan.start_ns == 0
    with pytest.raises(Exception, match="Sorry Otel Span, I failed you"):
        with otel_span:
            otel_span.update_name("rename-start-span")
            raise Exception("Sorry Otel Span, I failed you")

    # set_status_on_exception is False
    assert otel_span._ddspan.error == 0
    assert otel_span.is_recording() is False
    assert root.is_recording()
    otel_span.end()
    root.end()


def test_otel_start_span_with_span_links(oteltracer):
    # create a span and generate an otel link object
    span1 = oteltracer.start_span("span-1")
    span2 = oteltracer.start_span("span-2")

    try:
        span1_context = span1.get_span_context()
        attributes1 = {"attr1": 1, "link.name": "moon"}
        link_from_span_1 = opentelemetry.trace.Link(span1_context, attributes1)
        span2_context = span2.get_span_context()
        attributes2 = {"attr2": 2, "link.name": "tree"}
        link_from_span_2 = opentelemetry.trace.Link(span2_context, attributes2)

        # create an otel span that links to span1 and span2
        with oteltracer.start_as_current_span("span-3", links=[link_from_span_1, link_from_span_2]) as span3:
            pass

        # assert that span3 has the expected links
        # DEV: link attributes are stored as strings (pre-encoding to wire format)
        ddspan3 = span3._ddspan
        expected_attrs = [{"attr1": "1", "link.name": "moon"}, {"attr2": "2", "link.name": "tree"}]
        for span_context, expected in zip((span1_context, span2_context), expected_attrs):
            [link, *others] = [link for link in ddspan3._get_links() if link.span_id == span_context.span_id]
            assert not others
            assert link.trace_id == span_context.trace_id
            assert link.span_id == span_context.span_id
            assert link.tracestate == span_context.trace_state.to_header()
            assert link.flags == span_context.trace_flags
            assert link.attributes == expected
    finally:
        span1.end()
        span2.end()


@pytest.mark.snapshot(wait_for_num_traces=1, ignores=["meta.error.stack"])
def test_otel_start_span_ignore_exceptions(caplog, oteltracer):
    with pytest.raises(Exception, match="Sorry Otel Span, I failed you"):
        with oteltracer.start_span("otel-error-span", record_exception=False, set_status_on_exception=False):
            raise Exception("Sorry Otel Span, I failed you")


@pytest.mark.snapshot(wait_for_num_traces=1)
def test_otel_start_current_span_with_default_args(oteltracer):
    with oteltracer.start_as_current_span("test-start-current-span-defaults") as otel_span:
        assert otel_span.is_recording()
        otel_span.update_name("rename-start-current-span")


@pytest.mark.snapshot(wait_for_num_traces=1)
def test_otel_start_current_span_without_default_args(oteltracer):
    with oteltracer.start_as_current_span("root-span") as root:
        with oteltracer.start_as_current_span(
            "test-start-current-span-no-defualts",
            context=set_span_in_context(root),
            kind=opentelemetry.trace.SpanKind.SERVER,
            attributes={"start_current_span_tag": "start_cspan_val"},
            links=[],
            start_time=0,
            record_exception=False,
            set_status_on_exception=False,
            end_on_exit=False,
        ) as otel_span:
            assert otel_span.is_recording()
            otel_span.update_name("rename-start-current-span")
            with pytest.raises(Exception, match="Exception message and stacktrace should not be set"):
                raise Exception("Exception message and stacktrace should not be set")

    # set_status_on_exception is False
    assert otel_span._ddspan.error == 0
    # Since end_on_exit=False start_as_current_span should not call Span.end()
    assert otel_span.is_recording()
    otel_span.end()


def test_otel_get_span_context_sets_sampling_decision(oteltracer):
    with oteltracer.start_span("otel-server") as otelspan:
        # Sampling priority is not set on span creation
        assert otelspan._ddspan.context.sampling_priority is None
        # Ensure the sampling priority is always consistent with traceflags
        span_context = otelspan.get_span_context()
        # Sampling priority is evaluated when the SpanContext is first accessed
        sp = otelspan._ddspan.context.sampling_priority
        assert sp is not None
        if sp > 0:
            assert span_context.trace_flags == 1
        else:
            assert span_context.trace_flags == 0
        # Ensure the sampling priority is always consistent
        for _ in range(1000):
            otelspan.get_span_context()
            assert otelspan._ddspan.context.sampling_priority == sp


def test_distributed_trace_inject(oteltracer):  # noqa:F811
    with oteltracer.start_as_current_span("test-otel-distributed-trace") as span:
        headers = {}
        TraceContextTextMapPropagator().inject(headers, set_span_in_context(span))
        sp = span.get_span_context()
        assert headers["traceparent"] == f"00-{sp.trace_id:032x}-{sp.span_id:016x}-{sp.trace_flags:02x}"
        assert headers["tracestate"] == sp.trace_state.to_header()


def test_distributed_trace_extract(oteltracer):  # noqa:F811
    headers = {
        "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
        "tracestate": "congo=t61rcWkgMzE,dd=s:2",
    }
    context = TraceContextTextMapPropagator().extract(headers)
    with oteltracer.start_as_current_span("test-otel-distributed-trace", context=context) as span:
        sp = span.get_span_context()
        assert sp.trace_id == int("0af7651916cd43dd8448eb211c80319c", 16)
        assert span._ddspan.parent_id == int("b7ad6b7169203331", 16)
        assert sp.trace_flags == 1
        assert sp.trace_state.get("congo") == "t61rcWkgMzE"
        assert "s:2" in sp.trace_state.get("dd")
        assert sp.is_remote is False


def otel_flask_app_env(flask_wsgi_application):
    env = flask_default_env(flask_wsgi_application)
    env.update({"DD_TRACE_OTEL_ENABLED": "true"})
    return env


@pytest.mark.parametrize(
    "flask_wsgi_application,flask_env_arg,flask_port,flask_command",
    [
        (
            "tests.opentelemetry.flask_app:app",
            otel_flask_app_env,
            str(worker_port(8010)),
            ["ddtrace-run", "flask", "run", "--without-threads", "-h", "0.0.0.0", "-p", str(worker_port(8010))],
        ),
        pytest.param(
            "tests.opentelemetry.flask_app:app",
            otel_flask_app_env,
            str(worker_port(8011)),
            [
                "opentelemetry-instrument",
                "flask",
                "run",
                "--without-threads",
                "-h",
                "0.0.0.0",
                "-p",
                str(worker_port(8011)),
            ],
            marks=pytest.mark.skipif(
                OTEL_VERSION < (1, 28) or find_spec("opentelemetry.instrumentation") is None,
                reason="Flask instrumentation without pkg_resources requires OpenTelemetry API >= 1.28",
            ),
        ),
    ],
    ids=[
        "with_ddtrace_run",
        "with_opentelemetry_instrument",
    ],
)
# Flask 2.2 removed the before_first_request hook and its corresponding integration span.
@pytest.mark.snapshot(
    wait_for_num_traces=1,
    # The flask app listens on a per-xdist-worker port, which shows up in these tags.
    ignores=[
        "metrics.net.peer.port",
        "metrics.net.host.port",
        "meta.http.url",
        "meta.http.host",
        "meta.net.host.name",
        "meta.traceparent",
        "meta.tracestate",
        "meta.flask.version",
    ],
    variants={"220": flask_version >= (2, 2, 0), "": flask_version < (2, 2, 0)},
)
def test_distributed_trace_with_flask_app(flask_client, oteltracer):  # noqa:F811
    with oteltracer.start_as_current_span("test-otel-distributed-trace") as span:
        headers = {}
        TraceContextTextMapPropagator().inject(headers, set_span_in_context(span))
        resp = flask_client.get("/otel", headers=headers)

    assert resp.text == "otel"
    assert resp.status_code == 200


@pytest.mark.snapshot(wait_for_num_traces=1)
def test_otel_start_as_current_span_decorator(oteltracer):
    """Test that the tracer.start_as_current_span decorator works as expected"""

    @oteltracer.start_as_current_span("required-resource-name")
    def tracer_wrap_with_resource_name():
        pass

    @oteltracer.start_as_current_span("with-operation-name", attributes={"operation.name": "my-operation"})
    def tracer_wrap_with_operation_name():
        pass

    @oteltracer.start_as_current_span("with-service-name", attributes={"service.name": "my-service"})
    def tracer_wrap_with_service():
        pass

    @oteltracer.start_as_current_span("with-manual-keep", attributes={"manual.keep": None})
    def tracer_wrap_dd_keep_sampling():
        pass

    @oteltracer.start_as_current_span("with-child-spans")
    def tracer_wrap_outer_no_args():
        tracer_wrap_with_resource_name()
        tracer_wrap_with_operation_name()
        tracer_wrap_with_service()
        tracer_wrap_dd_keep_sampling()

    tracer_wrap_outer_no_args()
