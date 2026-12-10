"""What the hook sees under partial flush, a not-yet-sampled trace, and a user-dropped trace."""

import json
import os
import sys


os.environ.setdefault("DD_SERVICE", "A")
os.environ.setdefault("DD_ENV", "prod")
os.environ.setdefault("DD_TRACE_AGENT_URL", "http://127.0.0.1:1")
os.environ.setdefault("DD_INSTRUMENTATION_TELEMETRY_ENABLED", "false")
os.environ.setdefault("DD_REMOTE_CONFIGURATION_ENABLED", "false")
sys.path.insert(0, os.path.dirname(__file__))

from hook import CompletedSpanCollector  # noqa: E402
from signature import DependencyTree  # noqa: E402

from ddtrace.constants import MANUAL_DROP_KEY  # noqa: E402
from ddtrace.trace import tracer  # noqa: E402


c = CompletedSpanCollector()
tracer.configure(trace_processors=[c])
tracer._span_aggregator.partial_flush_enabled = True
tracer._span_aggregator.partial_flush_min_spans = 2


def build(drop=False):
    root = tracer.start_span("A.op", service="A", resource="GET /a")
    root._set_attribute("span.kind", "server")
    kids = []
    for i in range(3):
        k = tracer.start_span("A.op", service="A", resource=f"q{i}", child_of=root)
        k._set_attribute("span.kind", "client")
        k._set_attribute("peer.hostname", f"db{i}.internal")
        kids.append(k)
    if drop:
        root.set_tag(MANUAL_DROP_KEY, True)
    for k in kids:
        k.finish()
    root.finish()


build()
full_chunks = list(c.chunks)
c.chunks.clear()
build(drop=True)
dropped_seen = len(c.chunks) > 0

partial = [ch for ch in full_chunks if ch.partial_flush]
complete = [ch for ch in full_chunks if not ch.partial_flush]
all_recs = [r for ch in full_chunks for r in ch.recs]
full_key = DependencyTree(all_recs).diversity_key()
partial_keys = set()
for ch in partial + complete:
    try:
        partial_keys.add(DependencyTree(ch.recs).diversity_key())
    except Exception:
        pass
print(
    json.dumps(
        {
            "partial_chunks": len(partial),
            "complete_chunks": len(complete),
            "chunk_sizes": [len(ch.recs) for ch in full_chunks],
            "first_chunk_priority_seen_by_hook": full_chunks[0].sampling_priority_seen_by_hook,
            "later_chunks_priority_seen_by_hook": sorted(
                {ch.sampling_priority_seen_by_hook for ch in full_chunks[1:]}, key=str
            ),
            "dropped_trace_still_seen": dropped_seen,
            "partial_hashes_differ_from_full": full_key not in partial_keys,
        }
    )
)
