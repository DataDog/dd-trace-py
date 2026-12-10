"""POC: compact per-process summaries that can be assembled into the Go DiversityKey.

Each process summarises its *local* dependency forest (one record per dependency node, not per
span). Two facts the Go algorithm needs from outside the process:

* the caller's resolution keys for a service-entry node (``forResolution``): path-dependent only,
  so the caller can compute them at inject time and ship them in a ``_dd.p.*`` propagated tag;
* whether a client leaf became an inferred node: that depends on whether a remote service entry
  hangs below it, which the calling process cannot know. Inferred nodes are therefore emitted as
  *provisional* (with ``leaf_span_id``) and resolved at assembly from the callee's remote parent id.
"""

from __future__ import annotations

import base64
import json

from signature import INFERRED
from signature import SERVICE_ENTRY
from signature import DependencyTree
from signature import DNode
from signature import _Acc
from signature import base_service
from signature import compute_diversity_key
from signature import is_server
from signature import peer_tag_info
from signature import resolution_keys
from signature import write_node_hash


PROPAGATED_TAG = "_dd.p.sig"


class NeedRawSpans(Exception):
    """The remote parent is not a provisional leaf or a service-entry span: node summaries are not enough."""


def caller_keys(chain: list) -> list:
    """forResolution keys at the end of ``chain`` (root-first list of Rec of in-flight spans)."""
    by_id = {r.span_id: r for r in chain}
    acc = _Acc()
    for r in chain:
        parent = by_id.get(r.parent_id)
        se = r.parent_id == 0 or parent is None or base_service(r) != base_service(parent)
        if se:
            acc.reset()
        elif is_server(r):
            acc.reset()
        acc.add(peer_tag_info(r))
    n = DNode(0, chain[-1], SERVICE_ENTRY, 0, caller_tags=acc.res)
    return [list(k) for k in resolution_keys(n)]


def encode_tag(keys: list) -> str:
    return base64.urlsafe_b64encode(json.dumps(keys, separators=(",", ":")).encode()).decode().rstrip("=")


def decode_tag(v: str) -> list:
    return json.loads(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)))


def local_summary(recs: list, remote_keys: dict | None = None) -> dict:
    """``remote_keys``: {local root span_id -> keys decoded from the propagated tag}."""
    remote_keys = remote_keys or {}
    ids = {r.span_id for r in recs}
    remote_roots = frozenset(r.span_id for r in recs if r.parent_id != 0 and r.parent_id not in ids)
    tree = DependencyTree(recs, remote_roots=remote_roots)
    nodes = []
    for nid, n in tree.nodes.items():
        if n.kind == INFERRED:
            from signature import _best_tag

            best = _best_tag(n.caller_tags)
            service = best.display if best else "unknown"
        else:
            service = base_service(n.ref)
        keys = [list(k) for k in resolution_keys(n)]
        remote_parent = None
        if n.kind == SERVICE_ENTRY and nid in remote_roots:
            remote_parent = n.ref.parent_id
            keys = remote_keys.get(nid, [])
        nodes.append(
            {
                "nid": nid,
                "parent": n.parent_id,
                "kind": n.kind,
                "leaf_span_id": n.ref.span_id if n.kind == INFERRED else None,
                "forked": n.forked,
                "span_id": n.ref.span_id,
                "remote_parent": remote_parent,
                "env": n.ref.meta.get("env", ""),
                "service": service,
                "resource_hash": n.ref.resource_hash,
                "operation": n.ref.name,
                "view_name": n.view_name,
                "keys": keys,
            }
        )
    return {"nodes": nodes, "span_count": len(recs)}


def assemble(summaries: list, strict: bool = True) -> tuple:
    """Returns (root_hashes, diversity_key). Raises NeedRawSpans for unsupported attachment."""
    nodes = {}
    for si, s in enumerate(summaries):
        for n in s["nodes"]:
            n = dict(n, key=(si, n["nid"]), pkey=(si, n["parent"]) if n["parent"] else None, attach=None)
            nodes[n["key"]] = n
    for n in list(nodes.values()):
        p = n["remote_parent"]
        if p is None:
            continue
        found = None
        for m in nodes.values():
            if m["key"][0] == n["key"][0]:
                continue
            if m["kind"] == INFERRED and m["leaf_span_id"] == p and m["key"] in nodes:
                found = ("inferred", m)
                break
            if m["kind"] == SERVICE_ENTRY and m["span_id"] == p:
                found = ("se", m)
                break
        if not found:
            raise NeedRawSpans(f"remote parent span {p} is neither a provisional leaf nor a service-entry span")
        kind, m = found
        if kind == "inferred":
            if strict and m["forked"]:
                raise NeedRawSpans(
                    "remote call sits below a local multi-branch fork: Go clears the forked siblings' inherited "
                    "peer tags when a downstream service entry exists, so their nodes cannot be finalised locally"
                )
            n["pkey"] = m["pkey"]
            del nodes[m["key"]]  # a downstream service entry exists: no inferred node for this call
        else:
            n["pkey"] = m["key"]
    children = {k: [] for k in nodes}
    roots = []
    for k, n in nodes.items():
        if n["pkey"] is None:
            roots.append(k)
        else:
            children[n["pkey"]].append(k)

    def h(k):
        n = nodes[k]
        kids = [h(c) for c in children[k]]
        return write_node_hash(
            env=n["env"],
            primary_tags=(),
            kind=n["kind"],
            service=n["service"],
            resource_hash=n["resource_hash"],
            operation=n["operation"],
            view_name=n["view_name"],
            keys=[tuple(x) for x in n["keys"]],
            children=kids,
        )

    hashes = [h(r) for r in roots if children[r]]  # childless roots record no dependency
    return sorted(hashes), compute_diversity_key(hashes)
