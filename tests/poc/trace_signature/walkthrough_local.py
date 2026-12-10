"""Generate walkthrough_local.html: script-free walkthrough of the DiversityKey for ONE process's trace (13 spans, 4 levels).

Hashes come from signature.py (the Go port). Run: python walkthrough_local.py > walkthrough_local.html
"""
import html
import random
import struct
import sys

sys.path.insert(0, ".")
from fixtures import span  # noqa: E402
from signature import INFERRED, DependencyTree, _best_tag, base_service, resolution_keys  # noqa: E402

e = html.escape
H = lambda n: f"{n:016x}"  # noqa: E731
P = "peer.hostname"


def trace():
    return [
        span(1, 0, "shop", "server", "GET /checkout"),
        span(2, 1, "shop", "internal", "auth.verify"),
        span(3, 2, "shop", "client", "GET session", P, "redis-1.internal"),
        span(4, 1, "shop", "internal", "cart.load"),
        span(5, 4, "shop", "internal", "cart.price"),
        span(6, 5, "shop", "client", "SELECT prices", P, "pg-1.internal"),
        span(7, 5, "shop", "client", "SELECT prices", P, "pg-1.internal"),
        span(8, 4, "shop", "client", "SELECT cart", P, "pg-1.internal"),
        span(9, 1, "shop", "internal", "order.submit"),
        span(10, 9, "shop", "internal", "order.validate"),
        span(11, 10, "shop", "client", "GET stock", P, "redis-1.internal"),
        span(12, 9, "shop", "client", "PRODUCE orders", P, "kafka-1.internal"),
        span(13, 9, "shop", "client", "POST /notify", P, "notify.internal"),
    ]


def key_of(s):
    t = DependencyTree(s)
    return t, t.diversity_key()


T, KEY = key_of(trace())
ROOT = T.nodes[1]
LEAVES = [n for nid, n in T.nodes.items() if nid != 1]
INTERNAL = {2, 4, 5, 9, 10}
KIND_COL = {"server": "#4c78a8", "internal": "#9aa5b1", "client": "#f58518"}

# ---- layout of the span tree: x by leaf order, y by depth ----
sp = {r.span_id: r for r in trace()}
kids = {}
for r in trace():
    kids.setdefault(r.parent_id, []).append(r.span_id)
pos, nxt = {}, [0]


def lay(i, d):
    cs = kids.get(i, [])
    if not cs:
        pos[i] = (nxt[0], d)
        nxt[0] += 1
    else:
        for c in cs:
            lay(c, d + 1)
        pos[i] = (sum(pos[c][0] for c in cs) / len(cs), d)


lay(1, 0)
W, HGT = 1000, 380
X = lambda x: 70 + x * (W - 140) / (nxt[0] - 1)  # noqa: E731
Y = lambda d: 36 + d * 84  # noqa: E731


def svg_spans(hl=(), dim=(), labels=None):
    o = [f'<svg viewBox="0 0 {W} {HGT}" class="tree">']
    for r in trace():
        if r.parent_id:
            o.append(
                f'<line x1="{X(pos[r.parent_id][0]):.0f}" y1="{Y(pos[r.parent_id][1])+18}" '
                f'x2="{X(pos[r.span_id][0]):.0f}" y2="{Y(pos[r.span_id][1])-18}" class="edge"/>'
            )
    for r in trace():
        x, y = X(pos[r.span_id][0]), Y(pos[r.span_id][1])
        kind = r.meta["span.kind"]
        ring = ' stroke="#111" stroke-width="3"' if r.span_id in hl else ""
        op = ".25" if r.span_id in dim else "1"
        tag = (labels or {}).get(r.span_id, "")
        o.append(
            f'<g opacity="{op}"><rect x="{x-58:.0f}" y="{y-18}" width="116" height="36" rx="6" fill="{KIND_COL[kind]}"{ring}/>'
            f'<text x="{x:.0f}" y="{y-3}" class="t1">#{r.span_id} {kind}</text>'
            f'<text x="{x:.0f}" y="{y+10}" class="t2">{e(r.resource)}</text></g>'
        )
        if tag:
            o.append(f'<text x="{x:.0f}" y="{y+32}" class="t4">{e(tag)}</text>')
    o.append("</svg>")
    return "".join(o)


def svg_nodes(t, computed=True, changed=(), hash_only=None):
    ids = list(t.nodes)
    leaves = [i for i in ids if i != 1]
    n = len(leaves)
    o = ['<svg viewBox="0 0 1000 300" class="tree">']
    root_x = 500
    xs = {i: 60 + k * (880 / max(n - 1, 1)) for k, i in enumerate(leaves)}
    for i in leaves:
        o.append(f'<line x1="{root_x}" y1="62" x2="{xs[i]:.0f}" y2="170" class="edge"/>')
    o.append(
        f'<g><rect x="{root_x-90}" y="20" width="180" height="46" rx="8" fill="{KIND_COL["server"]}" stroke="{"#d62728" if 1 in changed else "#111"}" stroke-width="3"/>'
        f'<text x="{root_x}" y="40" class="t1">shop · service entry</text>'
        f'<text x="{root_x}" y="55" class="t3">{H(t.nodes[1].hash)[:12]}…</text></g>'
    )
    for i in leaves:
        nd = t.nodes[i]
        best = _best_tag(nd.caller_tags)
        svc = best.display if best else "?"
        o.append(
            f'<g><rect x="{xs[i]-62:.0f}" y="170" width="124" height="78" rx="8" fill="#b279a2" stroke="#111" stroke-width="2"/>'
            f'<text x="{xs[i]:.0f}" y="188" class="t1">inferred</text>'
            f'<text x="{xs[i]:.0f}" y="203" class="t2">{e(svc.split(":")[-1])}</text>'
            f'<text x="{xs[i]:.0f}" y="218" class="t2">{e(nd.ref.resource)}</text>'
            f'<text x="{xs[i]:.0f}" y="238" class="t3">{H(nd.hash)[:12]}…</text></g>'
        )
    o.append("</svg>")
    return "".join(o)


def node_fields(n):
    best = _best_tag(n.caller_tags) if n.kind == INFERRED else None
    service = (best.display if best else "?") if n.kind == INFERRED else base_service(n.ref)
    keys = resolution_keys(n)
    kidh = sorted({T.nodes[c].hash for c in n.children}) if n is ROOT else []
    return service, keys, kidh


def fields_table(n):
    service, keys, kidh = node_fields(n)
    rows = [
        ("env", n.ref.meta["env"]),
        ("primary tags", "(none in this fixture)"),
        ("kind", "inferred" if n.kind == INFERRED else "service entry"),
        ("service", service),
        ("resource hash", n.ref.resource_hash + "  (stand-in)"),
        ("span name", n.ref.name),
        ("view.name", "(empty)"),
        ("resolution keys", "; ".join("/".join(p for p in k) for k in keys) or "(none)"),
        ("child hashes, sorted + de-duplicated", " ".join(H(k) for k in kidh) or "(no children)"),
    ]
    return "<table class='f'>" + "".join(f"<tr><th>{e(a)}</th><td>{e(b)}</td></tr>" for a, b in rows) + "</table>"


steps = []
steps.append((
    "1 · One process, 13 finished spans, 4 levels deep",
    "A single service, <code>shop</code>, handling <code>GET /checkout</code>. Blue = the server root, grey = internal spans (business logic), "
    "orange = client spans that carry <code>peer.hostname</code> (redis, postgres, kafka and an HTTP call). No downstream service reported spans for this trace. "
    "Note the two identical <code>SELECT prices</code> calls (#6, #7).",
    svg_spans(),
    "",
))
cls_rows = []
for r in trace():
    if r.span_id == 1:
        c = "<b>service-entry node</b>: root"
    elif r.span_id in INTERNAL:
        c = "folded in: same service as its parent, no peer tags, so no node"
    else:
        c = "<b>inferred node</b>: client leaf with <code>peer.*</code>, nothing below it"
    cls_rows.append(f"<tr><td>#{r.span_id} {e(r.resource)}</td><td>{c}</td></tr>")
steps.append((
    "2 · Which spans become dependency nodes?",
    "The rules: a span is a <b>service-entry</b> node if it is the root or its base service differs from its parent's "
    "(<code>isServiceEntrySpan</code>). A client leaf with <code>peer.*</code> tags becomes an <b>inferred</b> node (<code>markUsefulSpans</code>, <code>createSubtree</code>). "
    "Everything else, including all five internal spans, is only walked through. In one process every span has the same service, so only the root qualifies as an entry.",
    svg_spans(hl={1, 3, 6, 7, 8, 11, 12, 13}, dim=INTERNAL),
    "<table class='f'><tr><th>span</th><th>role</th></tr>" + "".join(cls_rows) + "</table>",
))
steps.append((
    "3 · The dependency tree is flat",
    "Inferred nodes attach to the <i>nearest service-entry node above them</i>, not to their span parent. All the nesting (auth → redis, cart → price → postgres, "
    "order → validate → redis) disappears: the tree is the root with seven children. Seven leaves, not six distinct ones, because #6 and #7 are identical.",
    "",
    "<p>Depth of the span tree: <b>4</b>. Depth of the dependency tree: <b>1</b>.</p>"
    "<p>This is the single most important property for a one-process view: <b>the order and nesting of internal spans never reach the hash.</b></p>",
))
leaf_rows = ""
for n in LEAVES:
    best = _best_tag(n.caller_tags)
    leaf_rows += (
        f"<tr><td>#{n.node_id}</td><td>{e(best.display)}</td><td>{e(n.ref.resource)}</td><td>{e(n.ref.name)}</td>"
        f"<td><b>{H(n.hash)}</b></td></tr>"
    )
steps.append((
    "4 · Bottom-up: hash every leaf first",
    "Leaves have no children, so each hashes from its own fields: env, kind (inferred), the peer's display name, resource hash, span name, view name and its resolution keys. "
    "#6 and #7 have identical inputs, so they produce <b>the same hash</b>. The same redis server called with a different resource (<code>GET session</code> vs <code>GET stock</code>) gives different hashes.",
    "",
    "<table class='f'><tr><th>leaf</th><th>peer</th><th>resource</th><th>name</th><th>hash</th></tr>" + leaf_rows + "</table>"
    "<h4>Example: inferred node #8 (postgres SELECT cart)</h4>" + fields_table(T.nodes[8]) + f"<p class='res'>xxhash64(fields) = <b>{H(T.nodes[8].hash)}</b></p>",
))
allh = [T.nodes[c].hash for c in ROOT.children]
uniq = sorted(set(allh))
steps.append((
    "5 · The parent collects, de-duplicates and sorts the child hashes",
    f"The root has {len(allh)} child hashes in span-arrival order. They are put in a set (the duplicate #6/#7 collapses, leaving {len(uniq)}) and sorted as unsigned 64-bit integers. "
    "Each is written as 8 little-endian bytes after a count. This is why sibling order and repeated identical calls (an N+1 query loop, say) don't change the hash. "
    "<i>Note the cost:</i> 5 calls and 500 calls to the same query look identical.",
    "",
    "<table class='f'><tr><th>as arrived</th><th>sorted, de-duplicated</th></tr><tr><td class='m'>"
    + "<br>".join(f"#{c}: {H(T.nodes[c].hash)}" for c in ROOT.children)
    + "</td><td class='m'>" + "<br>".join(f"{i+1}. {H(h)}" for i, h in enumerate(uniq))
    + f"</td></tr></table><p class='res'>count = {len(uniq)}, then {len(uniq)} × 8 bytes little-endian</p>",
))
steps.append((
    "6 · The root hash",
    "The root hashes its own fields (service entry, <code>shop</code>, <code>GET /checkout</code>, no resolution keys because nothing called it) followed by the sorted child list. "
    "Because the child hashes are inside it, a change to any leaf changes the root.",
    "",
    fields_table(ROOT) + f"<p class='res'>xxhash64(fields + {len(uniq)} child hashes) = <b>{H(ROOT.hash)}</b></p>",
))
buf = struct.pack("<Q", ROOT.hash)
steps.append((
    "7 · DiversityKey",
    "One root, so DiversityKey = xxhash64(root hash as 8 little-endian bytes). "
    "A broken trace with several roots would hash the sorted, de-duplicated list of them (<code>buildTraceSignature</code> → <code>computeDiversityKey</code>).",
    "",
    f"<p class='res'>root = {H(ROOT.hash)}<br>bytes = {buf.hex()}<br>DiversityKey = <b>{KEY}</b> (0x{KEY:016x})</p>",
))


# ---- what-ifs ----
def variant(f):
    s = trace()
    r = f(s)
    s = r if r is not None else s
    return key_of(s)[1]


def v_reparent(s):
    s[7].parent_id = 9


def v_flat(s):
    for i in (3, 6, 7, 8, 11, 12, 13):
        sp_ = next(x for x in s if x.span_id == i)
        sp_.parent_id = 1


def v_dup(s):
    s.append(span(14, 5, "shop", "client", "SELECT prices", P, "pg-1.internal"))


def v_shuffle(s):
    random.Random(7).shuffle(s)


def v_res(s):
    s[7].resource, s[7].resource_hash = "SELECT cart_items", "rh-SELECT cart_items"


def v_new(s):
    s.append(span(14, 10, "shop", "client", "GET stock", P, "redis-2.internal"))


def v_drop(s):
    return [x for x in s if x.span_id != 12]


def v_internal_rename(s):
    s[4].resource = "cart.compute_price"


def v_root(s):
    s[0].resource, s[0].resource_hash = "POST /checkout", "rh-POST /checkout"


WHAT = [
    ("Re-parent #8 (SELECT cart) from cart.load to order.submit", v_reparent, "Internal nesting is not hashed"),
    ("Flatten: attach every client span directly to the root", v_flat, "Same reason"),
    ("Call SELECT prices a third time (N+1 loop)", v_dup, "Identical children are de-duplicated"),
    ("Shuffle the span arrival order", v_shuffle, "Children are sorted"),
    ("Rename an internal span (cart.price)", v_internal_rename, "Internal spans are not hashed"),
    ("Change SELECT cart's resource to SELECT cart_items", v_res, "Leaf hash changes, so root changes"),
    ("Also read stock from redis-2", v_new, "A new distinct child"),
    ("Drop the kafka produce span", v_drop, "A child is missing"),
    ("Change the root resource to POST /checkout", v_root, "The root's own fields are hashed"),
]
rows = ""
for lbl, f, why in WHAT:
    k2 = variant(f)
    same = k2 == KEY
    rows += (
        f"<tr class='{'same' if same else 'diff'}'><td>{e(lbl)}</td><td>{'unchanged' if same else 'changed'}</td>"
        f"<td class='m'>{k2}</td><td>{e(why)}</td></tr>"
    )
steps.append((
    "8 · What changes the key, and what doesn't (computed)",
    f"Each row perturbs the 13-span trace and recomputes the key with the same code. Baseline: <b>{KEY}</b>.",
    "",
    "<table class='f wide'><tr><th>perturbation</th><th>result</th><th>key</th><th>why</th></tr>" + rows + "</table>",
))

# downstream example
s7 = trace() + [span(14, 13, "notify", "server", "POST /notify"), span(15, 14, "notify", "client", "INSERT", P, "notifydb.internal")]
T7, K7 = key_of(s7)
n_se = [n for n in T7.nodes.values() if n.kind != INFERRED and n.node_id != 1][0]
steps.append((
    "9 · Where deeper nesting comes from, and why hashes must travel",
    "The tree only gets deep when a <i>different service</i> reports spans below one of ours. Suppose <code>notify</code> were traced: the inferred node for #13 is replaced "
    "by <code>notify</code>'s service-entry node, which has its own child (its database). Two things now cross the process boundary: "
    "<b>up</b>, notify's subtree hash must reach shop to go into shop's child list; <b>down</b>, notify's own hash includes <i>shop's</i> client span as a resolution key "
    f"(<code>{e('/'.join(resolution_keys(n_se)[0]))}</code>), which notify cannot see. That is the part the earlier POC carried in a <code>_dd.p.*</code> tag.",
    "<table class='f'><tr><th></th><th>local only</th><th>with traced notify</th></tr>"
    f"<tr><td>shop root hash</td><td class='m'>{H(ROOT.hash)}</td><td class='m'>{H(T7.nodes[1].hash)}</td></tr>"
    f"<tr><td>DiversityKey</td><td class='m'>{KEY}</td><td class='m'>{K7}</td></tr>"
    f"<tr><td>nodes under root</td><td>7 inferred</td><td>6 inferred + 1 service entry (with 1 child)</td></tr></table>",
    "<p>A process that only sees its own spans can compute every hash in steps 1–8 but not this one: "
    "it would produce the <i>local only</i> key even though the real trace has the deeper tree.</p>",
))

css = """
body{font:15px/1.5 system-ui,sans-serif;margin:0;background:#fafafa;color:#222}
header{padding:14px 24px;background:#1f2937;color:#fff}header h1{margin:0;font-size:18px}header p{margin:4px 0 0;color:#cbd5e1;font-size:13px}
.nav{padding:10px 24px;background:#fff;border-bottom:1px solid #ddd;position:sticky;top:0;z-index:2}
.nav label{display:inline-block;padding:4px 12px;margin:2px;border:1px solid #bbb;border-radius:14px;cursor:pointer;font-size:13px}
input.r{position:absolute;opacity:0;pointer-events:none}
.panel{display:none;padding:18px 24px;max-width:1150px}
.stack>*{margin-bottom:14px}
svg.tree{width:100%;background:#fff;border:1px solid #ddd;border-radius:8px}
.edge{stroke:#888;stroke-width:1.6}.t1{fill:#fff;font-size:11px;font-weight:600;text-anchor:middle}.t2{fill:#fff;font-size:10px;text-anchor:middle}.t3{fill:#fff;font:9px monospace;text-anchor:middle}.t4{fill:#333;font-size:10px;text-anchor:middle}
table.f{border-collapse:collapse;width:100%;font-size:12px;background:#fff}table.f th,table.f td{border:1px solid #ddd;padding:3px 6px;text-align:left;vertical-align:top}table.f th{background:#f1f5f9}
.m{font:11px monospace;word-break:break-all}tr.same td{background:#ecfdf5}tr.diff td{background:#fef2f2}
.res{font:12px monospace;background:#eef2ff;padding:8px;border-radius:6px;word-break:break-all}h2{margin:0 0 6px}h4{margin:10px 0 4px}code{background:#eee;padding:0 3px;border-radius:3px}
.foot{padding:12px 24px;color:#666;font-size:12px;max-width:1150px}
"""
N = len(steps)
sel = ".sh{display:none;padding:18px 24px 0;max-width:1150px}" + "".join(f"#s{i}:checked~.sh{{display:block}}" for i in range(2, 7)) + "".join(f"#s{i}:checked~.panels #p{i}{{display:block}}#s{i}:checked~.nav label[for=s{i}]{{background:#1f2937;color:#fff}}" for i in range(N))
inputs = "".join(f'<input class="r" type="radio" name="s" id="s{i}"{" checked" if i==0 else ""}>' for i in range(N))
nav = "".join(f'<label for="s{i}">{i+1}</label>' for i in range(N))
panels = "".join(f'<div class="panel stack" id="p{i}"><h2>{e(s[0])}</h2><p>{s[1]}</p>{s[2]}<div>{s[3]}</div></div>' for i, s in enumerate(steps))
print(
    f"<!doctype html><html><head><meta charset=utf-8><title>Local trace signature walkthrough</title><style>{css}{sel}</style></head><body>"
    "<header><h1>One process, one trace: how the DiversityKey is built bottom-up</h1>"
    "<p>13 spans, 4 levels, 7 client leaves, no downstream services. Click a step number. Real xxhash64 values from the Python port of the dd-go algorithm; no scripts.</p></header>"
    f"{inputs}<div class=nav>{nav}</div><div class=sh>{svg_nodes(T)}</div><div class=panels>{panels}</div>"
    "<div class=foot>Source: dd-go trace/apps/trace-router model/dependency_tree.go (markUsefulSpans, createSubtree, ComputeTreeHashes, writeNodeHash), model/tree.go (isServiceEntrySpan), "
    "processors/signature/processor.go (computeDiversityKey). Resource hash is the stand-in <code>rh-&lt;resource&gt;</code>; subservice nodes, IP normalisation and limits are not modelled.</div></body></html>"
)
