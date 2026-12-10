"""Fixtures. The ``GOLDEN`` cases replicate ``hashGoldenCases`` in
dd-go ``trace/apps/trace-router/model/dependency_tree_hash_encoding_test.go`` (spans built by
``hashTestSpan``); ``want`` are the root hashes pinned there from the production Go tree builder.
"""

from signature import Rec


def span(sid, parent, service, kind, resource, *extra, host_groups=()):
    """Mirror of Go ``hashTestSpan`` (no base/override variants)."""
    meta = {"env": "prod"}
    if kind:
        meta["span.kind"] = kind
    for i in range(0, len(extra), 2):
        meta[extra[i]] = extra[i + 1]
    return Rec(
        span_id=sid,
        parent_id=parent,
        service=service,
        name=f"{service}.op",
        resource=resource,
        resource_hash=f"rh-{resource}",
        meta=meta,
        host_groups=tuple(host_groups),
    )


def single_service():
    return [span(1, 0, "A", "server", "GET /a"), span(2, 1, "B", "server", "GET /b")]


def primary_tags_and_view():
    hg = ["env:prod", "datacenter:us1"]
    return [
        span(1, 0, "A", "server", "GET /a", "view.name", "/checkout", host_groups=hg),
        span(2, 1, "B", "server", "GET /b", host_groups=hg),
    ]


def inferred_leaf():
    return [
        span(1, 0, "A", "server", "GET /a"),
        span(2, 1, "A", "client", "SELECT", "peer.hostname", "db.internal"),
    ]


def service_to_service():
    return [
        span(1, 0, "A", "server", "GET /a"),
        span(2, 1, "A", "client", "GET /b", "peer.hostname", "b.internal"),
        span(3, 2, "B", "server", "GET /b"),
    ]


GOLDEN = {
    "single service": (single_service, [2089571165530808316]),
    "primary tags and view name": (primary_tags_and_view, [17419722310094335426]),
    "inferred leaf": (inferred_leaf, [12614227755141151487]),
    "service to service": (service_to_service, [6282350575014856880]),
}


# --- cases with no Go golden: checked against the Go oracle (encoding) and by invariants ---------


def a_calls_b_then_c():
    """Topology change vs ``service_to_service``: B additionally calls C."""
    return [
        span(1, 0, "A", "server", "GET /a"),
        span(2, 1, "A", "client", "GET /b", "peer.hostname", "b.internal"),
        span(3, 2, "B", "server", "GET /b"),
        span(4, 3, "B", "client", "GET /c", "peer.hostname", "c.internal"),
        span(5, 4, "C", "server", "GET /c"),
    ]


def fan_out(order):
    """A calls B and C (siblings); ``order`` permutes the sibling spans."""
    spans = {
        "root": span(1, 0, "A", "server", "GET /a"),
        "cb": span(2, 1, "A", "client", "GET /b", "peer.hostname", "b.internal"),
        "b": span(3, 2, "B", "server", "GET /b"),
        "cc": span(4, 1, "A", "client", "GET /c", "peer.hostname", "c.internal"),
        "c": span(5, 4, "C", "server", "GET /c"),
    }
    return [spans[k] for k in order]


def broken_two_roots():
    """Parent span 99 never arrives: Go treats this as a broken trace with two roots."""
    return [
        span(1, 0, "A", "server", "GET /a"),
        span(2, 1, "A", "client", "SELECT", "peer.hostname", "db.internal"),
        span(10, 99, "B", "server", "GET /b"),
        span(11, 10, "B", "client", "SELECT", "peer.hostname", "db2.internal"),
    ]


CASES_FOR_ORACLE = {
    **{k: v[0] for k, v in GOLDEN.items()},
    "a_calls_b_then_c": a_calls_b_then_c,
    "broken_two_roots": broken_two_roots,
    "fan_out": lambda: fan_out(["root", "cb", "b", "cc", "c"]),
}
