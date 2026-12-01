"""Trace processor that applies a budget policy to a finished trace chunk.

It runs after the sampling processor has decided the chunk's priority, so it only ever shrinks traces
that would be sent. Spans it removes are handed to ``stats_sink`` as a chunk of priority 0: the native
exporter counts every chunk in client-side stats and then drops priority 0 chunks, so request, error
and latency stats stay exact while the spans never leave the process.

Always kept (pinned): the chunk's root spans (spans whose parent is not in the chunk), error spans,
spans slower than the integration's outlier threshold, spans whose context was injected into an
outgoing request or message, and spans kept by a span sampling rule. Everything else follows the rule
of its integration (``component`` tag) and operation (span name). Children of a removed span are
re-parented to its nearest kept ancestor, so no span is left without a parent that exists.
"""
from collections import deque
import threading
from typing import Callable
from typing import Optional

from ddtrace._trace.processor import TraceProcessor
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.internal import core
from ddtrace.internal.budget.policy import COLLAPSE
from ddtrace.internal.budget.policy import FULL
from ddtrace.internal.budget.policy import METRICS_ONLY
from ddtrace.internal.budget.policy import OFF
from ddtrace.internal.budget.policy import SAMPLE
from ddtrace.internal.budget.policy import Policy
from ddtrace.internal.logger import get_logger
from ddtrace.trace import Span


log = get_logger(__name__)

TOP_LEVEL_KEY = "_dd.top_level"
SPAN_SAMPLING_KEY = "_dd.span_sampling.mechanism"
POLICY_TAG = "_dd.budget.v"
LEFT_OUT_TAG = "_dd.budget.left_out"
GROUP_COUNT = "_dd.budget.group_count"
GROUP_TOTAL_MS = "_dd.budget.group_total_ms"
GROUP_MAX_MS = "_dd.budget.group_max_ms"

# Counter slots per (integration, operation)
(
    SEEN,
    SEEN_B,
    PINNED,
    PINNED_B,
    REPEAT,
    REPEAT_B,
    KEPT,
    KEPT_B,
    COLLAPSED,
    DROPPED,
    DROPPED_B,
    ERRORS,
    OUTLIERS,
    DUR_NS,
    PROPAGATED,
    ROOT_NS,
    N_SLOTS,
) = range(17)
# Pre-reduction request stats per (service, operation): hits, errors, duration in ns
HITS, STAT_ERRORS, STAT_DUR = range(3)

SLOT_NAMES = (
    "spans_seen", "bytes_seen", "spans_pinned", "bytes_pinned", "spans_repeat", "bytes_repeat", "spans_kept",
    "bytes_kept", "spans_collapsed", "spans_dropped", "bytes_removed", "errors", "outliers", "duration_ns",
    "spans_propagated", "root_duration_ns",
)  # fmt: skip
_PROPAGATED_MAX = 65536


class _Propagated:
    """Ids of spans whose context left the process. Bounded; oldest ids are forgotten first."""

    def __init__(self) -> None:
        self._ids: set[int] = set()
        self._order: deque[int] = deque()

    def add(self, span_id: int) -> None:
        if span_id in self._ids:
            return
        self._ids.add(span_id)
        self._order.append(span_id)
        if len(self._order) > _PROPAGATED_MAX:
            self._ids.discard(self._order.popleft())

    def __contains__(self, span_id: int) -> bool:
        return span_id in self._ids


def _unit_hash(trace_id: int, span_id: int) -> float:
    """A number in [0, 1) that depends only on the two ids, so every process makes the same sampling choice."""
    x = ((span_id ^ (trace_id * 0x9E3779B97F4A7C15)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    return (x >> 32) / 4294967296.0


def estimate_bytes(span: Span, name: str, resource: str) -> int:
    """Cheap size estimate of the encoded span, calibrated against what the agent receives."""
    sa = span._get_str_attributes()
    na = span._get_numeric_attributes()
    return (
        96
        + len(name)
        + len(resource)
        + len(span.service or "")
        + sum(map(len, sa.values()))
        + sum(map(len, sa))
        + 6 * len(sa)
        + sum(map(len, na))
        + 11 * len(na)
    )


class BudgetTraceProcessor(TraceProcessor):
    def __init__(self) -> None:
        super().__init__()
        self._policy: Optional[Policy] = None
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, str], list[int]] = {}
        self._request_stats: dict[tuple[str, str], list[int]] = {}
        self._propagated = _Propagated()
        self.stats_sink: Optional[Callable[[list[Span]], None]] = None
        self.client_side_stats = False
        self.observe = False  # collect counters even without a policy
        core.on("http.span_inject", self._on_inject, "budget")

    # -- configuration -------------------------------------------------------------------------
    @property
    def policy(self) -> Optional[Policy]:
        return self._policy

    def set_policy(self, policy: Optional[Policy]) -> None:
        self._policy = policy

    def _on_inject(self, span_context, _headers) -> None:
        span_id = span_context.span_id
        if span_id:
            self._propagated.add(span_id)

    # -- reporting -----------------------------------------------------------------------------
    def snapshot(self) -> tuple[dict, dict]:
        with self._lock:
            return (
                {k: list(v) for k, v in self._counters.items()},
                {k: list(v) for k, v in self._request_stats.items()},
            )

    # -- the processor -------------------------------------------------------------------------
    def process_trace(self, trace: list[Span]) -> Optional[list[Span]]:
        policy = self._policy
        if not trace or not (self.observe or policy is not None):
            return trace
        chunk_root = trace[0]
        priority = chunk_root.context.sampling_priority
        active = (
            policy is not None
            and self.client_side_stats  # otherwise the agent would count only what is sent
            and priority is not None
            and priority > 0  # a trace that is not sent costs nothing, leave it alone
            # a later chunk of a partially flushed trace may hold children of a span removed here
            and not chunk_root._has_attribute("_dd.py.partial_flush")
        )

        ids = {s.span_id for s in trace}
        propagated = self._propagated
        counters: dict[tuple[str, str], list[int]] = {}
        req: dict[tuple[str, str], list[int]] = {}
        groups: dict[tuple, list] = {}
        infos = []

        for span in trace:
            name = span.name
            resource = span.resource
            comp = span._get_str_attribute("component") or name.split(".", 1)[0]
            dur = span.duration_ns or 0
            err = span.error
            c = counters.get((comp, name))
            if c is None:
                c = counters[(comp, name)] = [0] * N_SLOTS
            size = estimate_bytes(span, name, resource)
            c[SEEN] += 1
            c[SEEN_B] += size
            c[DUR_NS] += dur
            if span._get_numeric_attribute(TOP_LEVEL_KEY) or span._get_numeric_attribute(_SPAN_MEASURED_KEY):
                r = req.get((span.service or "", name))
                if r is None:
                    r = req[(span.service or "", name)] = [0, 0, 0]
                r[HITS] += 1
                r[STAT_ERRORS] += 1 if err else 0
                r[STAT_DUR] += dur
            if err:
                c[ERRORS] += 1
            pin = False
            if span.parent_id not in ids:  # the chunk's entry: a request root, or the far end of a propagated context
                pin = True
                c[ROOT_NS] += dur
            elif err or span._has_attribute(SPAN_SAMPLING_KEY):
                pin = True
            elif span.span_id in propagated:
                pin = True
                c[PROPAGATED] += 1
            elif policy is not None and dur >= policy.outlier_ns(comp):
                pin = True
                c[OUTLIERS] += 1
            gkey = None
            if pin:
                c[PINNED] += 1
                c[PINNED_B] += size
            else:
                gkey = (span.parent_id, comp, name, resource)
                g = groups.get(gkey)
                if g is None:
                    groups[gkey] = [1, dur, dur, False]
                else:
                    g[0] += 1
                    g[1] += dur
                    g[2] = max(g[2], dur)
            infos.append((span, c, size, gkey, policy.rule_for(comp, name) if active else None))

        kept: list[Span] = []
        dropped: list[Span] = []  # removed, still counted in client-side stats
        discarded: list[Span] = []  # removed, mode "off"
        seen_groups: set = set()
        for span, c, size, gkey, rule in infos:
            keep = True
            group = groups[gkey] if gkey is not None else None
            if group is not None and group[0] > 1:
                if gkey in seen_groups:  # a repeat of a sibling seen before, whatever the mode
                    c[REPEAT] += 1
                    c[REPEAT_B] += size
                else:
                    seen_groups.add(gkey)
            if rule is not None and gkey is not None and rule.mode != FULL:
                mode = rule.mode
                if mode == SAMPLE:
                    keep = _unit_hash(span.trace_id, span.span_id) < rule.rate
                    if not keep:
                        c[DROPPED] += 1
                elif mode == COLLAPSE:
                    if group[0] >= rule.min_group:
                        if group[3]:  # the exemplar was already chosen
                            keep = False
                            c[COLLAPSED] += 1
                        else:
                            group[3] = True
                            span._set_attribute(GROUP_COUNT, group[0])
                            span._set_attribute(GROUP_TOTAL_MS, round(group[1] / 1e6, 3))
                            span._set_attribute(GROUP_MAX_MS, round(group[2] / 1e6, 3))
                else:
                    keep = False
                    c[DROPPED] += 1
                if not keep:
                    (discarded if mode == OFF else dropped).append(span)
                    c[DROPPED_B] += size
            if keep:
                kept.append(span)
                c[KEPT] += 1
                c[KEPT_B] += size

        with self._lock:
            for key, vals in counters.items():
                tot = self._counters.get(key)
                if tot is None:
                    self._counters[key] = vals
                else:
                    for i in range(N_SLOTS):
                        tot[i] += vals[i]
            for key, vals in req.items():
                tot = self._request_stats.get(key)
                if tot is None:
                    self._request_stats[key] = vals
                else:
                    tot[HITS] += vals[HITS]
                    tot[STAT_ERRORS] += vals[STAT_ERRORS]
                    tot[STAT_DUR] += vals[STAT_DUR]

        removed = len(dropped) + len(discarded)
        if not removed:
            return trace

        # children of a removed span go to its nearest kept ancestor, so every kept span has a kept parent
        gone = {s.span_id for s in dropped}
        gone.update(s.span_id for s in discarded)
        parent_of = {s.span_id: s.parent_id for s in trace}
        for span in kept:
            pid = span.parent_id
            if pid in gone:
                while pid in gone:
                    pid = parent_of[pid]
                span.parent_id = pid
        kept[0]._set_attribute(POLICY_TAG, policy.version)  # type: ignore[union-attr]
        kept[0]._set_attribute(LEFT_OUT_TAG, removed)
        sink = self.stats_sink
        if dropped and sink is not None:
            for s in dropped:
                s._set_attribute(_SAMPLING_PRIORITY_KEY, -1)
            try:
                sink(dropped)
            except Exception:
                log.debug("could not hand removed spans to client-side stats", exc_info=True)
        return kept


_processor: Optional[BudgetTraceProcessor] = None


def get_processor() -> BudgetTraceProcessor:
    """The one processor of this process; it outlives the tracer's span aggregator being rebuilt."""
    global _processor
    if _processor is None:
        _processor = BudgetTraceProcessor()
    return _processor
