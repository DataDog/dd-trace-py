"""What an upstream OpenTelemetry ``SpanProcessor`` can feed the hash.

Uses only the OTel SDK (no ddtrace). Services are Resource attributes (one per TracerProvider, i.e.
per process), so the A->B call uses two providers linked by context, standing in for two processes.
"""

import os
import sys

import pytest


sys.path.insert(0, os.path.dirname(__file__))
pytest.importorskip("opentelemetry.sdk.trace")

import fixtures as fx  # noqa: E402
from opentelemetry.sdk.resources import Resource  # noqa: E402
from opentelemetry.sdk.trace import SpanProcessor  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.trace import SpanKind  # noqa: E402
from signature import DependencyTree  # noqa: E402
from signature import Rec  # noqa: E402


KIND = {
    SpanKind.SERVER: "server",
    SpanKind.CLIENT: "client",
    SpanKind.PRODUCER: "producer",
    SpanKind.CONSUMER: "consumer",
    SpanKind.INTERNAL: "",
}


class Collect(SpanProcessor):
    """on_end is per span: there is no trace/chunk-complete callback and no partial-flush notion."""

    def __init__(self):
        self.recs = []
        self.unavailable = set()

    def on_end(self, span):
        attrs = dict(span.attributes or {})
        res = span.resource.attributes
        meta = {k: str(v) for k, v in attrs.items()}
        meta["env"] = str(res.get("deployment.environment.name", ""))
        if KIND[span.kind]:
            meta["span.kind"] = KIND[span.kind]  # enum -> DD string
        service = res["service.name"]
        # not derivable from OTel data: _dd.base_service (service override bookkeeping), the intake
        # resource_hash, and host groups. Resource name only exists if the instrumentation sets it.
        self.unavailable |= {"_dd.base_service", "resource_hash", "host_groups"}
        self.recs.append(
            Rec(
                span_id=span.context.span_id,
                parent_id=span.parent.span_id if span.parent else 0,
                service=service,
                name=span.name,
                resource=attrs.get("resource.name", span.name),
                resource_hash=f"rh-{attrs.get('resource.name', span.name)}",
                meta=meta,
            )
        )


def test_otel_fields_reproduce_go_golden_for_service_to_service():
    c = Collect()
    pa, pb = (
        TracerProvider(resource=Resource({"service.name": "A", "deployment.environment.name": "prod"})),
        TracerProvider(resource=Resource({"service.name": "B", "deployment.environment.name": "prod"})),
    )
    pa.add_span_processor(c)
    pb.add_span_processor(c)
    ta, tb = pa.get_tracer("t"), pb.get_tracer("t")
    with ta.start_as_current_span("A.op", kind=SpanKind.SERVER, attributes={"resource.name": "GET /a"}):
        with ta.start_as_current_span(
            "A.op", kind=SpanKind.CLIENT, attributes={"resource.name": "GET /b", "peer.hostname": "b.internal"}
        ):
            with tb.start_as_current_span("B.op", kind=SpanKind.SERVER, attributes={"resource.name": "GET /b"}):
                pass
    want = fx.GOLDEN["service to service"][1]
    assert DependencyTree(c.recs).root_hashes() == want
    assert "_dd.base_service" in c.unavailable
