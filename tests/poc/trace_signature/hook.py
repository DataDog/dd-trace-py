"""Earliest viable dd-trace-py hook for the POC: a ``TraceProcessor`` registered through
``tracer.configure(trace_processors=[...])``.

``SpanAggregator.on_span_finish`` (ddtrace/_trace/processor/__init__.py) runs
``dd_processors`` (PeerServiceProcessor, BaseServiceProcessor), then ``user_processors`` (this hook),
then ``TraceSamplingProcessor``, per *chunk* of finished spans of one trace in this process.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field

from signature import Rec

from ddtrace._trace.processor import TraceProcessor


def to_rec(span) -> Rec:
    """The smallest completed-span field set the Go hash reads.

    ``resource_hash`` and ``host_groups`` are NOT tracer data: the stand-in below is only so the
    POC can run; production values come from intake / the agent.
    """
    resource = span.resource or ""
    return Rec(
        span_id=span.span_id,
        parent_id=span.parent_id or 0,
        service=span.service or "",
        name=span.name,
        resource=resource,
        resource_hash=f"rh-{resource}",
        type=span.span_type or "",
        meta=dict(span.get_tags()),
    )


@dataclass
class Chunk:
    recs: list
    partial_flush: bool
    sampling_priority_seen_by_hook: object  # None = sampling not yet decided for this chunk
    complete_local_trace: bool = False
    top_level: list = field(default_factory=list)


class CompletedSpanCollector(TraceProcessor):
    def __init__(self):
        super().__init__()
        self.chunks: list = []

    def process_trace(self, trace):
        root = trace[0]._local_root
        self.chunks.append(
            Chunk(
                recs=[to_rec(s) for s in trace],
                # SpanAggregator stamps _dd.py.partial_flush on finished[0] before running processors
                partial_flush=trace[0].get_metric("_dd.py.partial_flush") is not None,
                sampling_priority_seen_by_hook=root.context.sampling_priority,
                top_level=[s.span_id for s in trace if s._is_top_level],
            )
        )
        return trace

    def all_recs(self) -> list:
        return [r for c in self.chunks for r in c.recs]
