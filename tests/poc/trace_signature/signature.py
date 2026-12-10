"""POC: pure-Python port of the trace-router DiversityKey computation.

Test-only. Not imported by ddtrace. Ports, from ddoghq/dd-go (branch ``prod``):

* ``trace/apps/trace-router/model/dependency_tree.go``
  (``NewDependencyTree``, ``markUsefulSpans``, ``createSubtree``, ``getPeerTagInfo``,
  ``ComputeTreeHashes``, ``writeNodeHash``)
* ``trace/apps/trace-router/model/tree.go`` (``isServiceEntrySpan``, ``NewTraceTree``)
* ``trace/apps/trace-router/processors/signature/processor.go`` (``computeDiversityKey``,
  ``computeSignatureHash``)
* ``trace/peer-services/keys.go`` (``PeerTagsResolutionKey``)
* ``dd-source/domains/apm/shared/libs/entities/entities.go`` (display-name tag ranking)

Deliberate omissions (each would need a fixture before it can be claimed equal):
subservice / custom-service-override nodes (feature flagged off in Go), IP quantization of
peer tag values, UTF-8 normalisation, and the span-count / depth skip limits.

The inputs that the tracer does NOT produce are explicit fields on ``Rec``:
``resource_hash`` (set by intake) and ``host_groups`` (chunk host groups, set by the agent/intake).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from dataclasses import field
import struct
from typing import Optional

import xxhash


# --- inputs -------------------------------------------------------------------------------------


@dataclass
class Rec:
    """The completed-span fields the Go hash reads."""

    span_id: int
    parent_id: int
    service: str
    name: str
    resource: str = ""
    resource_hash: str = ""  # intake-computed in production; NOT available in the SDK
    type: str = ""
    meta: dict = field(default_factory=dict)
    host_groups: tuple = ()  # chunk-level, agent/intake-computed; NOT available in the SDK


# --- peer tags ----------------------------------------------------------------------------------

PEER_PREFIX = "peer."
PEER_SERVICE = "peer.service"
RESOLVED_FROM = "_dd.peer.service.resolved_from"
SERVICE_SOURCE = "_dd.peer.service.source"
BASE_SERVICE = "_dd.base_service"

# peerservices.resolutionKeys
VALID_RESOLUTION_KEYS = {"peer.hostname", "peer.rpc.service", "peer.rpc.system", "peer.service", "resource"}

# entities.allEntityIDTagKeysPrioritized = [ServiceKey] + InferredEntityIDTagKeysPrioritized
DISPLAY_RANK = {
    k: i
    for i, k in enumerate(
        [
            "service",
            "peer.service",
            "peer.db.name",
            "peer.db.instance",
            "peer.messaging.destination",
            "peer.cluster.name",
            "peer.kafka.bootstrap.servers",
            "peer.aws.s3.bucket",
            "peer.aws.sqs.queue",
            "peer.aws.kinesis.stream",
            "peer.aws.dynamodb.table",
            "peer.rpc.service",
            "peer.cassandra.contact.points",
            "peer.couchbase.seed.nodes",
            "peer.hostname",
            "peer.rpc.system",
            "peer.db.system",
            "peer.messaging.system",
        ]
    )
}


def _kv(key: str, value: str):
    # peerTag.tagKeyValue: strings.Cut(key+":"+value, ":")
    s = key + ":" + value
    k, _, v = s.partition(":")
    return k, v


@dataclass
class PeerTagInfo:
    display: str
    resolution_key: str  # ResolutionKeyWithoutResourceHash
    legacy: bool
    ref: Rec
    from_client: bool
    weight: int = 0


def is_client(r: Rec) -> bool:
    return r.meta.get("span.kind", "").lower() in ("client", "producer", "publisher")


def is_server(r: Rec) -> bool:
    return r.meta.get("span.kind", "").lower() in ("server", "consumer")


def base_service(r: Rec) -> str:
    return r.meta.get(BASE_SERVICE) or r.service


def _resolution_key(tags) -> str:
    out = []
    for k, v in tags:
        kk, vv = _kv(k, v)
        if kk in VALID_RESOLUTION_KEYS:
            out.append(kk + ":" + vv)
    return ",".join(sorted(out))


def _pick_display(tags, last) -> Optional[str]:
    best_k, best_v, best_rank = "", "", len(DISPLAY_RANK) + 1
    for t in [*tags, last]:
        k, v = _kv(*t)
        if k == "" or v == "":
            continue
        rank = DISPLAY_RANK.get(k)
        if rank is not None and rank <= best_rank:
            best_k, best_v, best_rank = k, v, rank
    return f"{best_k}:{best_v}" if best_k else None


def peer_tag_info(r: Rec) -> list:
    """getPeerTags + getPeerTagInfo."""
    tags = []
    peer_service = resolved_from = source = ""
    for k, v in r.meta.items():
        if len(k) <= len(PEER_PREFIX) or k[0] not in "p_":
            continue
        if k == RESOLVED_FROM:
            resolved_from = v
        elif k == SERVICE_SOURCE:
            source = v
        elif k == PEER_SERVICE:
            peer_service = v
        elif k.startswith(PEER_PREFIX):
            tags.append((k, v))
    legacy_key = ""
    legacy = False
    if peer_service:
        if resolved_from == "":
            tags.append((PEER_SERVICE, peer_service))
        elif not resolved_from.startswith(PEER_PREFIX):
            peer_service = resolved_from
            tags.append((PEER_SERVICE, peer_service))
        if source and source != PEER_SERVICE:
            legacy, legacy_key = True, peer_service
    client = is_client(r)
    results = []
    if legacy:
        results.append(PeerTagInfo(peer_service, legacy_key, True, r, client))
    rkey = _resolution_key(tags)
    if len(rkey) == 0 and (not client or len(tags) == 0):
        return results
    display = _pick_display(tags, (PEER_SERVICE, peer_service))
    if len(rkey) > 0 or display is not None:
        results.append(PeerTagInfo(display or "", rkey, False, r, client))
    return results


# --- dependency tree ----------------------------------------------------------------------------

SERVICE_ENTRY, INFERRED = 0, 1


@dataclass
class DNode:
    node_id: int
    ref: Rec
    kind: int
    parent_id: int
    children: list = field(default_factory=list)
    caller_tags: list = field(default_factory=list)  # list[PeerTagInfo]
    view_name: str = ""
    hash: int = 0
    forked: bool = False  # created below a multi-branch fork (POC bookkeeping, not in Go)


class TreeError(Exception):
    pass


def _best_tag(tags) -> Optional[PeerTagInfo]:
    best = None
    for t in tags:
        if not t.from_client:
            continue
        if best is None or t.weight > best.weight:
            best = t
    return best


def resolution_keys(node: DNode) -> list:
    keys = set()
    for t in node.caller_tags:
        if not t.resolution_key:
            continue
        rh = "" if t.legacy else t.ref.resource_hash
        keys.add((t.resolution_key, rh, t.ref.name, t.ref.resource, t.ref.type))
    return sorted(keys)  # PeerServiceResolutionKey.LessThan is field-lexicographic


class _Acc:
    __slots__ = ("res", "inf")

    def __init__(self, res=None, inf=None):
        self.res = list(res or [])
        self.inf = list(inf or [])

    def reset(self):
        self.res, self.inf = [], []

    def add(self, infos):
        for p in infos:
            if p.resolution_key:
                self.res.append(dataclasses.replace(p, weight=len(self.res) + 1))
            self.inf.append(dataclasses.replace(p, weight=len(self.inf) + 1))

    def should_infer(self):
        return any(p.from_client for p in self.inf)

    def fork(self, children_have_downstream):
        return _Acc(self.res, [] if children_have_downstream else self.inf)


class DependencyTree:
    def __init__(self, recs: list, remote_roots: frozenset = frozenset()):
        """``remote_roots``: orphan spans whose parent lives in another process. Kept even when childless
        (in the full tree they are children of a dependency node, not roots).
        """
        by_id = {}
        for r in recs:
            if r.span_id in by_id:
                raise TreeError("span is duplicated")
            by_id[r.span_id] = r
        if 0 in by_id:
            raise TreeError("span with ID 0 already exists")
        self.by_id = by_id
        self.children = {i: [] for i in by_id}
        real_roots, self.roots_trace = [], []
        for r in recs:
            if r.parent_id == 0:
                real_roots.append(r.span_id)
            elif r.parent_id in by_id:
                self.children[r.parent_id].append(r.span_id)
            else:
                self.roots_trace.append(r.span_id)  # orphan => broken trace, extra root
        if len(real_roots) > 1:
            raise TreeError("trace has more than one root span")
        self.real_root = real_roots[0] if real_roots else None
        self.roots_trace = real_roots + self.roots_trace
        self._check_cycles()
        self.nodes: dict = {}
        self.roots: list = []
        self._useful: dict = {}
        self._peer: dict = {}
        self._next_id = 1 << 63
        for rid in self.roots_trace:
            self._mark(rid)
        for rid in self.roots_trace:
            self._create(rid, 0, _Acc())
            if not self.nodes[rid].children and rid not in remote_roots:
                del self.nodes[rid]  # childless roots record no dependency
                continue
            self.roots.append(rid)
        self._hash_all()

    def _check_cycles(self):
        # A cycle is unreachable from any root; every span must be reachable.
        seen, stack = set(), list(self.roots_trace)
        while stack:
            i = stack.pop()
            seen.add(i)
            stack.extend(self.children[i])
        if len(seen) != len(self.by_id):
            raise TreeError("trace has a cycle")

    def _pinfo(self, r):
        if r.span_id not in self._peer:
            self._peer[r.span_id] = peer_tag_info(r)
        return self._peer[r.span_id]

    def is_service_entry(self, sid) -> bool:
        r = self.by_id[sid]
        if r.parent_id == 0 or r.parent_id not in self.by_id:
            return True
        return base_service(r) != base_service(self.by_id[r.parent_id])

    # reasons: 1 = downstream service entry, 2 = inferred only (subservice reason omitted)
    def _mark(self, sid) -> int:
        has_child = child_se = False
        for c in self.children[sid]:
            reason = self._mark(c)
            if reason == 1:
                has_child = child_se = True
            elif reason == 2:
                has_child = True
        if self.is_service_entry(sid) or child_se:
            reason = 1
        elif has_child:
            reason = 2
        else:
            reason = 2 if self._pinfo(self.by_id[sid]) else 0
        if reason:
            self._useful[sid] = reason
        return reason

    def _create(self, sid, parent_node, acc: _Acc, forked=False):
        r = self.by_id[sid]
        peer = self._pinfo(r)
        if self.is_service_entry(sid):
            node = DNode(
                sid, r, SERVICE_ENTRY, parent_node, caller_tags=list(acc.res), view_name=r.meta.get("view.name", "")
            )
            self.nodes[sid] = node
            if parent_node != 0:
                self.nodes[parent_node].children.append(sid)
            acc.reset()
            acc.add(peer)
            current = sid
        else:
            if is_server(r):
                acc.reset()
            acc.add(peer)
            current = parent_node
        useful = [c for c in self.children[sid] if c in self._useful]
        if not useful:
            if acc.should_infer():
                self._create_inferred(r, current, acc.inf, forked)
        elif len(useful) == 1:
            self._create(useful[0], current, acc, forked)
        else:
            downstream = any(self._useful.get(c) == 1 for c in self.children[sid])
            for c in useful:
                self._create(c, current, acc.fork(downstream), True)

    def _create_inferred(self, leaf: Rec, parent_node, tags, forked=False):
        if parent_node == 0 or not tags:
            return
        node = DNode(0, leaf, INFERRED, parent_node, caller_tags=list(tags), forked=forked)
        best = _best_tag(node.caller_tags)
        sel = best.ref if best else leaf
        nid = sel.span_id
        if nid in self.nodes:
            nid = self._next_id
            self._next_id += 1
        node.node_id, node.ref = nid, sel
        self.nodes[nid] = node
        self.nodes[parent_node].children.append(nid)

    def _hash_all(self):
        memo = set()

        def go(nid) -> int:
            n = self.nodes[nid]
            if nid in memo:
                return n.hash
            memo.add(nid)
            child_hashes = [h for h in (go(c) for c in n.children) if h != 0]
            if n.kind == INFERRED:
                best = _best_tag(n.caller_tags)
                service = best.display if best else "unknown"
            else:
                service = base_service(n.ref)
            hg = tuple(sorted({g for g in n.ref_host_groups() if not g.startswith("env:")}))
            n.hash = write_node_hash(
                env=n.ref.meta.get("env", ""),
                primary_tags=hg,
                kind=n.kind,
                service=service,
                resource_hash=n.ref.resource_hash,
                operation=n.ref.name,
                view_name=n.view_name,
                keys=resolution_keys(n),
                children=child_hashes,
            )
            return n.hash

        for rid in self.roots:
            go(rid)

    def root_hashes(self) -> list:
        return [self.nodes[r].hash for r in self.roots if self.nodes[r].hash != 0]

    def diversity_key(self) -> int:
        return compute_diversity_key(self.root_hashes())


DNode.ref_host_groups = lambda self: self.ref.host_groups  # type: ignore[attr-defined]


# --- hashing (verbatim layouts) -----------------------------------------------------------------


def _uvarint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _field(h, s: str):
    b = s.encode("utf-8")
    h.update(_uvarint(len(b)))
    h.update(b)


def write_node_hash(*, env, primary_tags, kind, service, resource_hash, operation, view_name, keys, children) -> int:
    """writeNodeHash. ``keys`` is a sorted list of 5-tuples."""
    h = xxhash.xxh64()
    _field(h, env)
    h.update(_uvarint(len(primary_tags)))
    for t in primary_tags:
        _field(h, t)
    h.update(_uvarint(kind))
    _field(h, service)
    _field(h, resource_hash)
    _field(h, operation)
    _field(h, view_name)
    h.update(_uvarint(len(keys)))
    for k in keys:
        for part in k:
            _field(h, part)
    kids = sorted(set(children))
    h.update(_uvarint(len(kids)))
    for c in kids:
        h.update(struct.pack("<Q", c))
    return h.intdigest()


def compute_diversity_key(root_hashes) -> int:
    """computeDiversityKey: sort+compact is done by the caller in Go (buildTraceSignature)."""
    h = xxhash.xxh64()
    for r in sorted(set(root_hashes)):
        h.update(struct.pack("<Q", r))
    return h.intdigest()


def compute_signature_hash(parent: int, subtree: int) -> int:
    if parent == 0:
        return subtree
    return xxhash.xxh64(struct.pack("<QQ", parent, subtree)).intdigest()


def export_nodes(tree: DependencyTree) -> list:
    """Nested node specs (hash inputs, no hashes) for the Go oracle."""

    def spec(nid):
        n = tree.nodes[nid]
        if n.kind == INFERRED:
            best = _best_tag(n.caller_tags)
            service = best.display if best else "unknown"
        else:
            service = base_service(n.ref)
        return {
            "env": n.ref.meta.get("env", ""),
            "primary_tags": sorted({g for g in n.ref.host_groups if not g.startswith("env:")}),
            "kind": n.kind,
            "service": service,
            "resource_hash": n.ref.resource_hash,
            "operation": n.ref.name,
            "view_name": n.view_name,
            "keys": [list(k) for k in resolution_keys(n)],
            "children": [spec(c) for c in n.children],
            "py_hash": str(n.hash),
        }

    return [spec(r) for r in tree.roots]
