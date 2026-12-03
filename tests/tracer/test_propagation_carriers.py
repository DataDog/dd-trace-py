"""Integration specific extractors must return exactly what ``HTTPPropagator.extract`` returns."""

import pytest

from ddtrace.propagation._utils import get_wsgi_header
from ddtrace.propagation.http import HTTPPropagator

from ..utils import override_global_config


TRACE_ID_128 = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = "00-%s-00f067aa0ba902b7-01" % TRACE_ID_128

HEADER_SETS = {
    "none": {},
    "unrelated": {"user-agent": "curl/8", "accept": "*/*", "x-forwarded-for": "1.2.3.4"},
    "datadog": {
        "x-datadog-trace-id": "123456789",
        "x-datadog-parent-id": "987654321",
        "x-datadog-sampling-priority": "2",
        "x-datadog-origin": "synthetics",
        "x-datadog-tags": "_dd.p.dm=-4,_dd.p.tid=4bf92f3577b34da6",
    },
    "datadog-bad": {"x-datadog-trace-id": "not-a-number", "x-datadog-parent-id": "1"},
    "w3c": {"traceparent": TRACEPARENT, "tracestate": "dd=s:2;p:00f067aa0ba902b7,other=1"},
    "w3c-bad": {"traceparent": "garbage"},
    "b3-multi": {
        "x-b3-traceid": "463ac35c9f6413ad48485a3953bb6124",
        "x-b3-spanid": "0020000000000001",
        "x-b3-sampled": "1",
    },
    "b3-single": {"b3": "463ac35c9f6413ad48485a3953bb6124-0020000000000001-1"},
    "baggage": {"baggage": "user.id=alice,session=xyz"},
    "baggage-bad": {"baggage": "no-equals"},
    "all": {
        "x-datadog-trace-id": "123456789",
        "x-datadog-parent-id": "987654321",
        "traceparent": TRACEPARENT,
        "tracestate": "dd=s:1;p:00f067aa0ba902b7",
        "b3": "463ac35c9f6413ad48485a3953bb6124-0020000000000001-1",
        "baggage": "k=v",
        "x-test-header": "1",
    },
    "ot-baggage": {"x-datadog-trace-id": "1", "x-datadog-parent-id": "2", "ot-baggage-foo": "bar"},
}

STYLE_SETS = [
    ["datadog", "tracecontext", "baggage"],
    ["datadog"],
    ["tracecontext", "datadog"],
    ["b3multi", "b3 single header", "datadog", "tracecontext"],
    ["baggage"],
]


def _snapshot(context):
    return (
        context.trace_id,
        context.span_id,
        context.sampling_priority,
        context.dd_origin,
        dict(context._meta),
        context.get_all_baggage_items(),
        [(link.trace_id, link.span_id, link.tracestate, link.attributes) for link in context._span_links],
    )


def _environ(headers):
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/",
        "wsgi.version": (1, 0),
        "SERVER_PORT": "8000",
        "CONTENT_TYPE": "text/plain",
    }
    for name, value in headers.items():
        environ[get_wsgi_header(name)] = value
    return environ


def _asgi_headers(headers):
    # ASGI names are lower case, decoded the way the asgi integration does
    return dict(headers)


CARRIERS = {
    "environ": (_environ, HTTPPropagator._extract_environ),
    "lowercase": (_asgi_headers, HTTPPropagator._extract_lowercase),
}


@pytest.mark.parametrize("carrier", sorted(CARRIERS))
@pytest.mark.parametrize("http_baggage", [False, True])
@pytest.mark.parametrize("extract_first", [False, True])
@pytest.mark.parametrize("styles", STYLE_SETS, ids=lambda s: ",".join(s))
@pytest.mark.parametrize("name", sorted(HEADER_SETS))
def test_specialized_extract_matches_generic(name, styles, extract_first, http_baggage, carrier):
    build, extract = CARRIERS[carrier]
    headers = HEADER_SETS[name]
    overrides = dict(
        _propagation_style_extract=styles,
        _propagation_extract_first=extract_first,
        _propagation_http_baggage_enabled=http_baggage,
    )
    with override_global_config(overrides):
        expected = _snapshot(HTTPPropagator.extract(dict(headers)))
        carrier_obj = build(headers)
        assert _snapshot(extract(carrier_obj)) == expected
        # generic extraction over the same carrier is the ground truth for the environ format too
        if carrier == "environ":
            assert _snapshot(HTTPPropagator.extract(carrier_obj)) == expected


@pytest.mark.parametrize("extract", [HTTPPropagator._extract_environ, HTTPPropagator._extract_lowercase])
def test_specialized_extract_empty_and_disabled(extract):
    assert extract({}).trace_id is None
    assert extract(None).trace_id is None
    with override_global_config(dict(_propagation_style_extract=[])):
        assert extract({"x-datadog-trace-id": "1", "HTTP_X_DATADOG_TRACE_ID": "1"}).trace_id is None


def test_environ_extract_ignores_non_string_environ_values():
    environ = _environ(HEADER_SETS["datadog"])
    environ["wsgi.input"] = object()
    environ["wsgi.errors"] = object()
    assert HTTPPropagator._extract_environ(environ).trace_id is not None


def test_environ_extract_bytes_values_are_decoded():
    environ = {"HTTP_X_DATADOG_TRACE_ID": b"42", "HTTP_X_DATADOG_PARENT_ID": b"7"}
    context = HTTPPropagator._extract_environ(environ)
    assert (context.trace_id, context.span_id) == (42, 7)
