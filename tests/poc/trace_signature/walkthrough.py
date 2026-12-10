"""Generate walkthrough.html: a script-free (CSS-only) step-through of how the DiversityKey is built bottom-up.

All hashes are computed with the POC port in signature.py (validated against the Go goldens), so the numbers shown
are the real xxhash64 values for the fixture, with the stand-in ResourceHash ``rh-<resource>``.
Run: python walkthrough.py > walkthrough.html
"""
import html
import struct
import sys

sys.path.insert(0, ".")
from fixtures import span  # noqa: E402
from signature import (  # noqa: E402
    INFERRED,
    DependencyTree,
    _best_tag,
    base_service,
    compute_diversity_key,
    resolution_keys,
)


def spans(extra=False):
    s = [
        span(1, 0, "web", "server", "GET /checkout"),
        span(2, 1, "web", "client", "GET /pay", "peer.hostname", "pay.internal"),
        span(3, 2, "pay", "server", "POST /pay"),
        span(4, 3, "pay", "client", "SELECT", "peer.hostname", "db.internal"),
        span(5, 1, "web", "client", "GET /cart", "peer.hostname", "cart.internal"),
        span(6, 5, "cart", "server", "GET /cart"),
    ]
    if extra:
        s.append(span(7, 6, "cart", "client", "GET", "peer.hostname", "redis.internal"))
    return s


COL = {"web": "#4c78a8", "pay": "#f58518", "cart": "#54a24b", "db": "#b279a2", "redis": "#b279a2"}
H = lambda n: f"{n:016x}"  # noqa: E731
e = html.escape


def node_info(t, nid):
    n = t.nodes[nid]
    best = _best_tag(n.caller_tags) if n.kind == INFERRED else None
    service = (best.display if best else "unknown") if n.kind == INFERRED else base_service(n.ref)
    keys = resolution_keys(n)
    kids = sorted({t.nodes[c].hash for c in n.children})
    return n, service, keys, kids


def svg_spans(extra, highlight=None, dim=(), note=None):
    """Span tree. Layout is fixed per fixture."""
    pos = {1: (260, 40), 2: (130, 110), 3: (130, 180), 4: (130, 250), 5: (390, 110), 6: (390, 180), 7: (390, 250)}
    sp = spans(extra)
    out = ['<svg viewBox="0 0 520 300" class="tree">']
    for r in sp:
        if r.parent_id:
            (x1, y1), (x2, y2) = pos[r.parent_id], pos[r.span_id]
            out.append(f'<line x1="{x1}" y1="{y1+16}" x2="{x2}" y2="{y2-16}" class="edge"/>')
    for r in sp:
        x, y = pos[r.span_id]
        c = COL[r.service]
        op = ".25" if r.span_id in dim else "1"
        ring = ' stroke="#111" stroke-width="3"' if highlight and r.span_id in highlight else ""
        out.append(
            f'<g opacity="{op}"><rect x="{x-82}" y="{y-16}" width="164" height="32" rx="6" fill="{c}"{ring}/>'
            f'<text x="{x}" y="{y-2}" class="t1">#{r.span_id} {e(r.service)} ({e(r.meta.get("span.kind",""))})</text>'
            f'<text x="{x}" y="{y+11}" class="t2">{e(r.resource)}</text></g>'
        )
    out.append("</svg>")
    return "".join(out)


def svg_deps(t, shown, changed=(), label=None):
    """Dependency-node tree. ``shown`` = node ids whose hash is already computed."""
    extra = 6 in t.nodes and bool(t.nodes[6].children)
    pos = {1: (260, 40), 3: (130, 130), 4: (130, 220), 6: (390, 130), 7: (390, 220)}
    out = ['<svg viewBox="0 0 520 270" class="tree">']
    for nid, n in t.nodes.items():
        if n.parent_id:
            (x1, y1), (x2, y2) = pos[n.parent_id], pos[nid]
            out.append(f'<line x1="{x1}" y1="{y1+22}" x2="{x2}" y2="{y2-22}" class="edge"/>')
    for nid, n in t.nodes.items():
        x, y = pos[nid]
        _, service, _, _ = node_info(t, nid)
        c = COL.get(service.split(".")[0], "#999")
        done = nid in shown
        stroke = ' stroke="#d62728" stroke-width="4"' if nid in changed else (' stroke="#111" stroke-width="2"' if done else "")
        kind = "inferred" if n.kind == INFERRED else "service entry"
        out.append(
            f'<g opacity="{1 if done else .3}"><rect x="{x-92}" y="{y-24}" width="184" height="48" rx="8" fill="{c}"{stroke}/>'
            f'<text x="{x}" y="{y-8}" class="t1">{e(service)} · {kind}</text>'
            f'<text x="{x}" y="{y+8}" class="t2">{e(n.ref.name)}</text>'
            f'<text x="{x}" y="{y+19}" class="t3">{H(n.hash)[:12]}…</text>'
            if done
            else f'<g opacity=".3"><rect x="{x-92}" y="{y-24}" width="184" height="48" rx="8" fill="{c}"/>'
            f'<text x="{x}" y="{y-6}" class="t1">{e(service)} · {"inferred" if n.kind == INFERRED else "service entry"}</text>'
            f'<text x="{x}" y="{y+10}" class="t2">hash = ?</text>'
        )
        out.append("</g>")
    out.append("</svg>")
    return "".join(out)


def fields_table(t, nid, highlight_children=True):
    n, service, keys, kids = node_info(t, nid)
    rows = [
        ("env", n.ref.meta.get("env", "")),
        ("primary tags", "(none in this fixture)"),
        ("kind", "inferred" if n.kind == INFERRED else "service entry"),
        ("service", service),
        ("resource hash", n.ref.resource_hash + "  (stand-in; intake-computed in production)"),
        ("span name", n.ref.name),
        ("view.name", n.view_name or "(empty)"),
        ("resolution keys (from the caller's client span)", "; ".join("/".join(p for p in k) for k in keys) or "(none)"),
        ("child hashes, sorted + de-duplicated", "  ".join(H(k) for k in kids) or "(no children)"),
    ]
    body = "".join(f"<tr><th>{e(a)}</th><td>{e(b)}</td></tr>" for a, b in rows)
    return (
        f'<table class="f">{body}</table><p class="res">xxhash64(length-prefixed fields…, child hashes as 8-byte little-endian) '
        f'= <b>{H(n.hash)}</b></p>'
    )


base, chg = DependencyTree(spans(False)), DependencyTree(spans(True))
assert 4 in base.nodes and 3 in base.nodes and 6 in base.nodes
key_b, key_c = base.diversity_key(), chg.diversity_key()
r_b, r_c = base.root_hashes()[0], chg.root_hashes()[0]

steps = []
steps.append((
    "1 · The spans we have",
    "Six finished spans from three services. Each has a span id, parent id, service, resource and <code>span.kind</code>. "
    "Client spans carry <code>peer.hostname</code>. This flat list (plus env) is all the hash reads.",
    svg_spans(False),
    "",
))
steps.append((
    "2 · Decide which spans become dependency nodes",
    "A span becomes a <b>service-entry node</b> if it is the root, an orphan, or its (base) service differs from its parent's: #1, #3, #6. "
    "A client leaf with <code>peer.*</code> tags becomes an <b>inferred node</b> standing in for the service we cannot see: #4 (the database). "
    "The client spans #2 and #5 are not nodes; they only donate their <i>resolution keys</i> to the service-entry node below them. "
    "(<code>isServiceEntrySpan</code>, <code>markUsefulSpans</code>, <code>createSubtree</code>)",
    svg_spans(False, highlight={1, 3, 6, 4}, dim={2, 5}),
    "",
))
steps.append((
    "3 · Start at the leaves",
    "Hashing is bottom-up (<code>ComputeTreeHashes</code> recurses into children first). Leaves have no child hashes, so they hash from their own fields only. "
    "Left: the inferred <b>db</b> node under pay. Right: the <b>cart</b> service entry, which has no children.",
    svg_deps(base, {4, 6}),
    "<h4>inferred db node (#4)</h4>" + fields_table(base, 4) + "<h4>cart node (#6)</h4>" + fields_table(base, 6),
))
steps.append((
    "4 · A parent folds in its children's hashes",
    "The pay node's field list is the same shape, but now the child list contains the db hash. The parent's hash therefore depends on everything below it.",
    svg_deps(base, {4, 6, 3}),
    "<h4>pay node (#3)</h4>" + fields_table(base, 3),
))
kids_root = sorted({base.nodes[3].hash, base.nodes[6].hash})
steps.append((
    "5 · The root: sort the children, then hash",
    "web's children are pay and cart. Their hashes are sorted numerically (and de-duplicated) before hashing, "
    "so the order the spans arrived in, or the order the calls were made in, cannot matter. "
    f"Here the order becomes {H(kids_root[0])[:8]}… then {H(kids_root[1])[:8]}….",
    svg_deps(base, {4, 6, 3, 1}),
    "<h4>web root (#1)</h4>" + fields_table(base, 1),
))
buf = b"".join(struct.pack("<Q", r) for r in sorted(set(base.root_hashes())))
steps.append((
    "6 · DiversityKey = hash of the root hashes",
    "A normal trace has one root, so DiversityKey = xxhash64(8-byte little-endian root hash). "
    "A broken trace (a missing parent) has several roots; they are sorted and de-duplicated first "
    "(<code>buildTraceSignature</code> → <code>computeDiversityKey</code>).",
    svg_deps(base, {4, 6, 3, 1}),
    f'<p class="res">roots = [{H(r_b)}]<br>bytes = {buf.hex()}<br>DiversityKey = <b>{key_b}</b> (0x{key_b:016x})</p>',
))
steps.append((
    "7 · Change the topology: the change bubbles up",
    "Now cart also calls redis. A new inferred node appears under cart, so cart's child list changes, so cart's hash changes, "
    "so web's hash changes, so the key changes. The pay subtree is untouched and keeps its hash. Red outlines = hashes that changed.",
    svg_deps(chg, {1, 3, 4, 6, 7}, changed={1, 6, 7}),
    f'<table class="f"><tr><th>node</th><th>before</th><th>after</th></tr>'
    f'<tr><td>pay</td><td>{H(base.nodes[3].hash)}</td><td>{H(chg.nodes[3].hash)} (same)</td></tr>'
    f'<tr><td>cart</td><td>{H(base.nodes[6].hash)}</td><td>{H(chg.nodes[6].hash)}</td></tr>'
    f'<tr><td>web (root)</td><td>{H(r_b)}</td><td>{H(r_c)}</td></tr>'
    f'<tr><td>DiversityKey</td><td>{key_b}</td><td>{key_c}</td></tr></table>',
))
shuf = DependencyTree(list(reversed(spans(False))))
dup = DependencyTree(spans(False))
steps.append((
    "8 · Order and duplicates do not matter",
    "Feeding the same spans in reverse order gives the same key, because children are sorted and de-duplicated before hashing "
    "(<code>TestHashEncoding_StableUnderSpanShuffle</code> in Go). Two identical sibling subtrees collapse to one entry in the child list.",
    svg_deps(shuf, {1, 3, 4, 6}),
    f'<p class="res">original order: {key_b}<br>reversed order: {shuf.diversity_key()}<br>equal: <b>{key_b == shuf.diversity_key()}</b></p>',
))
assert shuf.diversity_key() == key_b and key_b != key_c

css = """
body{font:15px/1.5 system-ui,sans-serif;margin:0;background:#fafafa;color:#222}
header{padding:14px 24px;background:#1f2937;color:#fff}header h1{margin:0;font-size:18px}header p{margin:4px 0 0;color:#cbd5e1;font-size:13px}
.nav{padding:10px 24px;background:#fff;border-bottom:1px solid #ddd;position:sticky;top:0}
.nav label{display:inline-block;padding:4px 10px;margin:2px;border:1px solid #bbb;border-radius:14px;cursor:pointer;font-size:13px}
input.r{position:absolute;opacity:0;pointer-events:none}
.panel{display:none;padding:18px 24px;max-width:1100px}
.grid{display:flex;flex-wrap:wrap;gap:24px}.grid>div{flex:1 1 440px}
svg.tree{width:100%;max-width:560px;background:#fff;border:1px solid #ddd;border-radius:8px}
.edge{stroke:#888;stroke-width:2}.t1{fill:#fff;font-size:11px;font-weight:600;text-anchor:middle}.t2{fill:#fff;font-size:10px;text-anchor:middle}.t3{fill:#fff;font:9px monospace;text-anchor:middle}
table.f{border-collapse:collapse;width:100%;font-size:12px;background:#fff}table.f th,table.f td{border:1px solid #ddd;padding:3px 6px;text-align:left;vertical-align:top;word-break:break-all}table.f th{background:#f1f5f9;width:34%}
.res{font:12px monospace;background:#eef2ff;padding:8px;border-radius:6px;word-break:break-all}h2{margin:0 0 6px}h4{margin:10px 0 4px}code{background:#eee;padding:0 3px;border-radius:3px}
.foot{padding:12px 24px;color:#666;font-size:12px;max-width:1100px}
"""
sel = "".join(f"#s{i}:checked~.panels #p{i}{{display:block}}#s{i}:checked~.nav label[for=s{i}]{{background:#1f2937;color:#fff}}" for i in range(len(steps)))
inputs = "".join(f'<input class="r" type="radio" name="s" id="s{i}"{" checked" if i==0 else ""}>' for i in range(len(steps)))
nav = "".join(f'<label for="s{i}">{e(s[0].split(" · ")[0])}</label>' for i, s in enumerate(steps))
panels = "".join(
    f'<div class="panel" id="p{i}"><h2>{e(s[0])}</h2><p>{s[1]}</p><div class="grid"><div>{s[2]}</div><div>{s[3]}</div></div></div>'
    for i, s in enumerate(steps)
)
print(
    f"<!doctype html><html><head><meta charset=utf-8><title>Trace signature walkthrough</title><style>{css}{sel}</style></head><body>"
    "<header><h1>How a trace signature (DiversityKey) is computed, bottom-up</h1>"
    "<p>Click a step number. Values are real xxhash64 outputs of the Python port checked against the dd-go goldens; "
    "no scripts are used, so this works in a restricted preview.</p></header>"
    f"{inputs}<div class=nav>{nav}</div><div class=panels>{panels}</div>"
    "<div class=foot>Source: dd-go trace/apps/trace-router model/dependency_tree.go (ComputeTreeHashes, writeNodeHash), model/tree.go, "
    "processors/signature/processor.go (computeDiversityKey). Resource hash is the stand-in <code>rh-&lt;resource&gt;</code>; "
    "subservice nodes, IP normalisation and size limits are not modelled.</div></body></html>"
)
