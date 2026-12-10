"""One simulated process of a distributed trace. ``python worker.py <scenario> <role> [headers-json]``.

Prints JSON: {"summary": local_summary, "headers": outgoing headers (role A only), "recs": local span recs}.
"""

import json
import os
import sys


os.environ["DD_SERVICE"] = sys.argv[2]  # each process has its own DD_SERVICE, as in production
os.environ.setdefault("DD_ENV", "prod")
os.environ.setdefault("DD_TRACE_AGENT_URL", "http://127.0.0.1:1")
os.environ.setdefault("DD_TRACE_STARTUP_LOGS", "0")
os.environ.setdefault("DD_INSTRUMENTATION_TELEMETRY_ENABLED", "false")
os.environ.setdefault("DD_REMOTE_CONFIGURATION_ENABLED", "false")

sys.path.insert(0, os.path.dirname(__file__))

import distributed as d  # noqa: E402
from hook import CompletedSpanCollector  # noqa: E402
from hook import to_rec  # noqa: E402

from ddtrace.propagation.http import HTTPPropagator  # noqa: E402
from ddtrace.trace import tracer  # noqa: E402


collector = CompletedSpanCollector()
tracer.configure(trace_processors=[collector])


def server(name, service, resource, child_of=None):
    s = tracer.start_span(name, service=service, resource=resource, child_of=child_of)
    s._set_attribute("span.kind", "server")
    return s


def client(name, service, resource, parent, **tags):
    c = tracer.start_span(name, service=service, resource=resource, child_of=parent)
    c._set_attribute("span.kind", "client")
    for k, v in tags.items():
        c._set_attribute(k.replace("_", "."), v)
    return c


def role_a(scenario):
    root = server("A.op", "A", "GET /a")
    wrapper = None
    parent = root
    if scenario == "wrapped_sibling":
        wrapper = client("A.op", "A", "W", root, peer_hostname="w.internal")
        parent = wrapper
    cb = client("A.op", "A", "GET /b", parent, peer_hostname="b.internal")
    chain = [to_rec(s) for s in ([root] + ([wrapper] if wrapper else []) + [cb])]
    headers = {}
    ctx = cb.context
    ctx._meta[d.PROPAGATED_TAG] = d.encode_tag(d.caller_keys(chain))
    HTTPPropagator.inject(ctx, headers)
    if scenario == "wrapped_sibling":
        # a wrapping client span (peer.hostname) forks into the remote call and a local DB call
        db = client("A.op", "A", "SELECT", wrapper, peer_hostname="db.internal")
        db.finish()
    cb.finish()
    if wrapper:
        wrapper.finish()
    root.finish()
    return headers


def role_b(scenario, headers):
    ctx = HTTPPropagator.extract(headers)
    keys = d.decode_tag(ctx._meta[d.PROPAGATED_TAG])
    srv = server("B.op", "B", "GET /b", child_of=ctx)
    if scenario in ("a_b_db",):
        db = client("B.op", "B", "SELECT", srv, peer_hostname="bdb.internal")
        db.finish()
    srv.finish()
    return {srv.span_id: keys}


if __name__ == "__main__":
    scenario, role = sys.argv[1], sys.argv[2]
    headers = {}
    remote_keys = {}
    if role == "A":
        headers = role_a(scenario)
    else:
        remote_keys = role_b(scenario, json.loads(sys.argv[3]))
    recs = collector.all_recs()
    summary = d.local_summary(recs, remote_keys)
    import dataclasses

    print(json.dumps({"summary": summary, "headers": headers, "recs": [dataclasses.asdict(r) for r in recs]}))
