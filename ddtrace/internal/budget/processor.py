"""Trace processor that applies a budget policy to a finished trace chunk.

It runs after the sampling processor has decided the chunk's priority, so it only ever shrinks traces
that would be sent; a trace the head sampler dropped is left alone and is not counted as cost. Spans it
removes are handed to ``stats_sink`` as a chunk of priority 0: the native exporter counts every chunk in
client-side stats and then drops priority 0 chunks, so the request, error and latency stats that exist
without a policy (service entry and measured spans) are unchanged while the spans never leave the process.

What it knows and what it cannot know. The decision is made per process when the chunk is finished, so
it sees everything that happened in this process for this request and nothing that happens later or
elsewhere. Three rules follow from that:

* Always sent: the chunk's entry spans (a span whose parent is not in the chunk, except a lone span that
  starts its own trace), error spans, spans slower than the integration's outlier threshold, spans whose
  context was injected into an outgoing request or message or written into a database comment, and spans
  kept by a span sampling rule. The skeleton of a distributed trace is therefore complete in every service.
* Local late decision (``keep_whole``): a chunk that contains an error, or whose entry span is slower
  than 1.5 times this process's running 99th percentile for that endpoint, is sent untouched, up to a ceiling per
  second. A caller sees a callee's failure when it comes back as an error, so every service on a failing
  synchronous path keeps its detail. A service that finished without error before another one failed
  cannot know, and its detail follows the ordinary rules.
* Trace-coherent sampling: ``sample`` keeps an operation's spans in a share of traces chosen by a hash of
  the trace id alone. Every process makes the same choice, and a trace kept at a low rate is kept at
  every higher rate, so the traces below the lowest rate in force are complete in all services. The hash
  is independent of the one used for head sampling. Each span sent under ``sample`` carries its rate, and
  a collapsed group's exemplar carries the group's count, so span counts can be scaled back.

A policy may also name a share of traces that no rule reduces, in any mode (``whole_trace_share``), chosen
by the same hash. Those traces are complete in every service that has the policy: an unbiased sub-sample
of the traces the head sampler kept, which also gives every mode a known rate to scale counts back by.

A policy may set a ``level`` for every span that has no rule of its own: ``integration`` skips a span whose
parent belongs to the same integration (unless it is measured, or is where the integration hands over to other
work), ``service`` skips a span whose parent has the same service (unless it leaves the process). Spans the
application made by hand have no ``component`` and are never skipped by a level. Everything above still applies.

A policy also says how a reduced span leaves the picture (``route``). With ``remove`` it is taken out here, as
described below. With ``mark`` it is only tagged ``_dd.budget.skip`` and sent: the receiver computes stats on the
whole chunk and may then strip tagged spans down to their ids and name. Nothing is re-parented, no id that a log
line or a database comment carries disappears, and the parts of a trace flushed early can be marked too. The
bytes between this process and the receiver do not shrink.

Children of a removed span are re-parented to its nearest kept ancestor, so no span is left without a
parent that exists. That holds for a span that finishes after its parent's chunk was sent too: the
processor remembers, for a bounded number of removed spans, which kept span took their place.

Left alone entirely: traces kept or dropped by hand or by a security product (a keep made by a sampling rule
is treated like one made by the default sampler), every chunk of a trace that was flushed
in parts, and everything when client-side stats are off or traces are exported over OTLP (the removed
spans could then not be counted).

Known limits. A span removed here is also absent for whatever refers to it by id from outside the trace
(a log line, a profile sample, or a span link from another trace). A removed span's time is no longer attributed to
an operation of its own in a flame graph: it shows as time of the span that took its place. The state
below is shared between threads and relies on the interpreter lock for the small bounded collections.
"""

from collections import deque
import threading
import time
from typing import Callable
from typing import Optional

from ddtrace._trace.processor import TraceProcessor
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.internal import core
from ddtrace.internal.budget.policy import COLLAPSE
from ddtrace.internal.budget.policy import DEFAULT_OUTLIER_MS
from ddtrace.internal.budget.policy import FULL
from ddtrace.internal.budget.policy import LEVEL_FULL
from ddtrace.internal.budget.policy import LEVEL_SERVICE
from ddtrace.internal.budget.policy import METRICS_ONLY
from ddtrace.internal.budget.policy import OFF
from ddtrace.internal.budget.policy import ROUTE_MARK
from ddtrace.internal.budget.policy import SAMPLE
from ddtrace.internal.budget.policy import Policy
from ddtrace.internal.budget.policy import Rule
from ddtrace.internal.logger import get_logger
from ddtrace.trace import Span


log = get_logger(__name__)

TOP_LEVEL_KEY = "_dd.top_level"
SPAN_SAMPLING_KEY = "_dd.span_sampling.mechanism"
DBM_INJECTED_KEY = "_dd.dbm_trace_injected"
POLICY_TAG = "_dd.budget.v"
LEFT_OUT_TAG = "_dd.budget.left_out"
FOLD_TAG = "_dd.budget.inner"  # on a sent span: "name=resource" of spans a level skipped beneath it
FOLD_MAX = 3
FOLD_CHARS = 80
GROUP_COUNT = "_dd.budget.group_count"
GROUP_TOTAL_MS = "_dd.budget.group_total_ms"
GROUP_MAX_MS = "_dd.budget.group_max_ms"
RATE_TAG = "_dd.budget.rate"  # on a span sent under ``sample``: the share of traces in which it is sent
SKIP_TAG = "_dd.budget.skip"  # route "mark": the receiver may strip this span once it has computed stats
LEVEL_RULE = Rule(METRICS_ONLY)
# a span of one of these kinds or types leaves the process; the service level keeps it
EXIT_KINDS = frozenset(("client", "producer", "consumer"))
EXIT_TYPES = frozenset(("sql", "redis", "valkey", "cache", "memcached", "mongodb", "cassandra", "elasticsearch"))
WHOLE_TAG = "_dd.budget.whole"  # on the first span of a chunk sent untouched: "error", "slow" or "share"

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
    WHOLE,
    WHOLE_B,
    SELF_NS,
    N_SLOTS,
) = range(20)
# Pre-reduction request stats per (service, operation): hits, errors, duration in ns
HITS, STAT_ERRORS, STAT_DUR = range(3)

SLOT_NAMES = (
    "spans_seen", "bytes_seen", "spans_pinned", "bytes_pinned", "spans_repeat", "bytes_repeat", "spans_kept",
    "bytes_kept", "spans_collapsed", "spans_dropped", "bytes_removed", "errors", "outliers", "duration_ns",
    "spans_propagated", "root_duration_ns", "spans_kept_whole", "bytes_kept_whole", "self_ns",
)  # fmt: skip
_PROPAGATED_MAX = 65536
_PARTIAL_MAX = 4096
_MOVED_MAX = 32768
_COUNTER_KEYS_MAX = 2000
_OVERFLOW_KEY = ("other", "other")


class _Recent:
    """A bounded set of ids; the oldest are forgotten first."""

    def __init__(self, size: int) -> None:
        self._ids: set[int] = set()
        self._order: deque[int] = deque()
        self._size = size

    def add(self, an_id: int) -> bool:
        """Remember an id. True when an id that was still remembered had to be forgotten to make room."""
        if an_id in self._ids:
            return False
        self._ids.add(an_id)
        self._order.append(an_id)
        if len(self._order) > self._size:
            oldest = self._order.popleft()
            if oldest in self._ids:
                self._ids.discard(oldest)
                return True
        return False

    def discard(self, an_id: int) -> None:
        self._ids.discard(an_id)

    def __contains__(self, an_id: int) -> bool:
        return an_id in self._ids


class _Moved:
    """For removed spans: the id of the kept span that took their place. Bounded; oldest forgotten first."""

    def __init__(self) -> None:
        self.to: dict[int, int] = {}
        self._order: deque[int] = deque()

    def add(self, removed_id: int, kept_id: int) -> None:
        self.to[removed_id] = kept_id
        self._order.append(removed_id)
        if len(self._order) > _MOVED_MAX:
            self.to.pop(self._order.popleft(), None)


_MASK = 0xFFFFFFFFFFFFFFFF
_DECISION_KEY = "_dd.p.dm"
# how a keep with priority 2 came about: a local sampling rule, or one set remotely (by a person, or adaptively)
_RULE_DECISIONS = frozenset(("-3", "-11", "-12"))


def trace_unit(trace_id: int) -> float:
    """A number in [0, 1) that depends only on the low 64 bits of the trace id (the part every propagation
    style carries), so every process places a trace at the same point. The mixing is not the multiplicative
    hash used for head sampling: a trace that the head sampler kept is still spread evenly here.
    """
    x = trace_id & _MASK
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & _MASK
    x ^= x >> 31
    return (x >> 11) / 9007199254740992.0


_SLOW_KEYS_MAX = 2000
_SLOW_WARM_UP = 30
_SLOW_STEP = 0.1
_SLOW_FACTOR = 1.5  # "slow" is this many times the running 99th percentile, so a steady endpoint never qualifies
_SLOW_WINDOW_S = 60.0
_SLOW_GROWTH = 1.25  # the estimate rises by at most this factor per window, so a lasting slowdown stays "slow"


class _SlowEntries:
    """Running 99th percentile of the entry span's duration per endpoint (span name and resource).

    One number per endpoint, moved up by a step when a request is slower and down by a hundredth of that
    step when it is not; it settles where one request in a hundred is slower. The estimate may rise by at
    most a quarter per minute, so an endpoint that turns slow and stays slow keeps qualifying for minutes
    rather than for a dozen requests. Bounded in size.
    """

    def __init__(self) -> None:
        self._q: dict[tuple[str, str], list] = {}

    def is_slow(self, key: tuple[str, str], dur: int, now: float) -> bool:
        e = self._q.get(key)
        if e is None:
            if len(self._q) < _SLOW_KEYS_MAX:
                self._q[key] = [1, dur, now, 0.0]
            return False
        n, q, since, ceiling = e
        e[0] = n + 1
        if n < _SLOW_WARM_UP:
            if dur > q:
                e[1] = dur
            return False
        if not ceiling or now - since >= _SLOW_WINDOW_S:
            e[2] = now
            e[3] = ceiling = q * _SLOW_GROWTH
        if dur > q:
            e[1] = min(ceiling, q * (1.0 + 0.99 * _SLOW_STEP))
            return dur > q * _SLOW_FACTOR
        e[1] = q * (1.0 - 0.01 * _SLOW_STEP)
        return False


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
        # ids of unfinished spans whose context left the process; an id is forgotten when its span is seen
        self._propagated = _Recent(_PROPAGATED_MAX)
        # if an id ever had to be forgotten early, every span started before that moment is treated as pinned
        self._pin_started_before_ns = 0
        self._partial = _Recent(_PARTIAL_MAX)  # trace ids of which a part was flushed early
        self._moved = _Moved()
        self._slow = _SlowEntries()
        self._whole_tokens = 0.0
        self._whole_at = 0.0
        self.stats_sink: Optional[Callable[[list[Span]], None]] = None
        self.client_side_stats = False
        self.otlp_export = False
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
        if span_id and self._propagated.add(span_id):
            self._pin_started_before_ns = time.time_ns()

    def _take_whole_token(self, per_s: float) -> bool:
        """At most ``per_s`` chunks a second are sent untouched (a burst of two seconds' worth is allowed)."""
        now = time.monotonic()
        tokens = min(2.0 * per_s, self._whole_tokens + (now - self._whole_at) * per_s)
        self._whole_at = now
        if tokens < 1.0:
            self._whole_tokens = tokens
            return False
        self._whole_tokens = tokens - 1.0
        return True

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
        sent = priority is None or priority > 0  # what the head sampler dropped costs nothing
        # a trace flushed in parts is left alone in all its parts: a later part may hold children of a span
        # that would have been removed from an earlier one, and the other way round
        in_parts = chunk_root._has_attribute("_dd.py.partial_flush")
        if in_parts:
            self._partial.add(chunk_root.trace_id)
        elif self._partial._ids:
            in_parts = chunk_root.trace_id in self._partial
        mark = policy is not None and policy.route == ROUTE_MARK
        active = (
            policy is not None
            # removing: otherwise the agent would count only what is sent. Marking removes nothing here.
            and (mark or self.client_side_stats)
            and not self.otlp_export
            # kept by the sampler or by a sampling rule; a keep someone asked for by hand, or one made by a security
            # product, is a request for the whole trace
            and (priority == 1 or (priority == 2 and chunk_root.context._meta.get(_DECISION_KEY) in _RULE_DECISIONS))
            # a mark needs no re-parenting, so the parts of a trace flushed early can carry it
            and (mark or not in_parts)
        )

        ids = {s.span_id: s for s in trace}
        level = policy.level if active else LEVEL_FULL  # type: ignore[union-attr]
        handover: set = set()  # ids of spans with a child of another integration, or one made by hand
        if level != LEVEL_FULL and level != LEVEL_SERVICE:
            for span in trace:
                parent = ids.get(span.parent_id)  # type: ignore[arg-type]
                if parent is not None and span._get_str_attribute("component") != parent._get_str_attribute(
                    "component"
                ):
                    handover.add(parent.span_id)
        propagated = self._propagated
        pin_before = self._pin_started_before_ns
        moved = self._moved.to
        outlier_default = int(DEFAULT_OUTLIER_MS * 1e6)
        child_ns: dict = {}
        for span in trace:
            pid = span.parent_id
            child_ns[pid] = child_ns.get(pid, 0) + (span.duration_ns or 0)
        counters: dict[tuple[str, str], list[int]] = {}
        req: dict[tuple[str, str], list[int]] = {}
        groups: dict[tuple, list] = {}
        infos = []

        # the local late decision: is there evidence in this chunk that the request went wrong?
        whole = ""
        unit = -1.0  # where this trace sits in [0, 1); computed once, when first needed
        share = 0.0
        if active:
            share = policy.whole_trace_share  # type: ignore[union-attr]
            if share:
                unit = trace_unit(chunk_root.trace_id)
        floor = unit >= 0.0 and unit < share
        if len(trace) > 1:
            slow = self._slow.is_slow(
                (chunk_root.name, chunk_root.resource), chunk_root.duration_ns or 0, time.monotonic()
            )
            if active and not floor:
                kw = policy.keep_whole  # type: ignore[union-attr]
                if kw.errors and any(s.error for s in trace):
                    whole = "error"
                elif kw.slow and slow:
                    whole = "slow"
                if whole and not self._take_whole_token(kw.max_per_s):
                    whole = ""

        for span in trace:
            name = span.name
            resource = span.resource
            made_by = span._get_str_attribute("component")
            comp = made_by or name.split(".", 1)[0]
            dur = span.duration_ns or 0
            err = span.error
            counted = span._get_numeric_attribute(TOP_LEVEL_KEY) or span._get_numeric_attribute(_SPAN_MEASURED_KEY)
            if counted:
                r = req.get((span.service or "", name))
                if r is None:
                    r = req[(span.service or "", name)] = [0, 0, 0]
                r[HITS] += 1
                r[STAT_ERRORS] += 1 if err else 0
                r[STAT_DUR] += dur
            if moved and span.parent_id not in ids:
                # the parent was removed from a chunk sent earlier: attach to the span that took its place
                new_parent = moved.get(span.parent_id)  # type: ignore[arg-type]
                if new_parent is not None:
                    span.parent_id = new_parent
            if not sent:
                continue
            c = counters.get((comp, name))
            if c is None:
                c = counters[(comp, name)] = [0] * N_SLOTS
            size = estimate_bytes(span, name, resource)
            c[SEEN] += 1
            c[SEEN_B] += size
            c[DUR_NS] += dur
            own = dur - child_ns.get(span.span_id, 0)
            if own > 0:
                c[SELF_NS] += own
            if err:
                c[ERRORS] += 1
            rule = None
            if active:
                rule = policy.explicit_rule(comp, name)  # type: ignore[union-attr]
                if rule is None:
                    rule = policy.default  # type: ignore[union-attr]
                    parent = ids.get(span.parent_id) if level != LEVEL_FULL and made_by else None  # type: ignore[arg-type]
                    if parent is None:
                        pass
                    elif level == LEVEL_SERVICE:
                        if (
                            parent.service == span.service
                            and span._get_str_attribute("span.kind") not in EXIT_KINDS
                            and span.span_type not in EXIT_TYPES
                        ):
                            rule = LEVEL_RULE
                    elif (
                        parent._get_str_attribute("component") == made_by
                        and not counted
                        and span.span_id not in handover
                    ):
                        rule = LEVEL_RULE
            if floor and rule is not None:
                # the whole-trace share: no rule applies, in any mode. What a rule would have removed says at
                # which rate it was sent, so counts can be scaled back.
                mode = rule.mode
                if mode == SAMPLE:
                    span._set_attribute(RATE_TAG, max(rule.rate, share))
                elif mode == METRICS_ONLY or mode == OFF:
                    span._set_attribute(RATE_TAG, share)
                rule = None
            pin = False
            # a lone span that starts its own trace (a poller's query, a health check) has no children to
            # orphan and nothing downstream to link to: it follows its integration's rule like any other span
            lone = len(trace) == 1 and not span.parent_id
            if lone:
                c[ROOT_NS] += dur
            if span.parent_id not in ids and not lone:  # the chunk's entry: a request, or the far end of a context
                pin = True
                c[ROOT_NS] += dur
            elif err or span._has_attribute(SPAN_SAMPLING_KEY):
                pin = True
            elif span._has_links() or span._has_events():  # a stub or a missing span cannot carry them
                pin = True
            elif span.span_id in propagated or (pin_before and span.start_ns <= pin_before):
                pin = True
                c[PROPAGATED] += 1
                propagated.discard(span.span_id)
            elif span._has_attribute(DBM_INJECTED_KEY):  # the database side links to this span by id
                pin = True
                c[PROPAGATED] += 1
            elif dur >= (policy.outlier_ns(comp) if policy is not None else outlier_default):
                pin = True
                c[OUTLIERS] += 1
            elif whole and rule.mode != OFF:  # type: ignore[union-attr]  # what was turned off by hand stays off
                pin = True
                c[WHOLE] += 1
                c[WHOLE_B] += size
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
            infos.append((span, c, size, gkey, rule))

        kept: list[Span] = []
        dropped: list[Span] = []  # removed, still counted in client-side stats
        discarded: list[Span] = []  # removed, mode "off"
        by_level: list[Span] = []  # removed because the level says so, not a rule of their own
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
                    if unit < 0.0:
                        unit = trace_unit(span.trace_id)
                    keep = unit < rule.rate
                    if keep:
                        span._set_attribute(RATE_TAG, max(rule.rate, share))
                    else:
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
                    if rule is LEVEL_RULE:
                        by_level.append(span)
                    c[DROPPED_B] += size
            if keep:
                kept.append(span)
                c[KEPT] += 1
                c[KEPT_B] += size

        with self._lock:
            for key, vals in counters.items():
                tot = self._counters.get(key)
                if tot is None and len(self._counters) >= _COUNTER_KEYS_MAX:
                    # span names made from unbounded values must not grow memory or telemetry without limit
                    tot = self._counters.setdefault(_OVERFLOW_KEY, [0] * N_SLOTS)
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
        if by_level:
            # what names a skipped span (a handler's resource, say) and is not on the span that stays above it
            # is written there, so the level does not lose which handler or which inner operation ran
            gone_now = {s.span_id for s in dropped}
            notes: dict[int, list[str]] = {}
            for s in by_level:
                res = s.resource
                if not res or res == s.name:
                    continue
                pid = s.parent_id
                while pid in gone_now:
                    pid = ids[pid].parent_id
                above = ids.get(pid)  # type: ignore[arg-type]
                if above is None or above.resource == res:
                    continue
                entry = "%s=%s" % (s.name, res[:FOLD_CHARS])
                held = notes.setdefault(pid, [])  # type: ignore[arg-type]
                if len(held) < FOLD_MAX and entry not in held:
                    held.append(entry)
            for pid, held in notes.items():
                ids[pid]._set_attribute(FOLD_TAG, "; ".join(held))
        if mark and removed:
            # nothing leaves the chunk and nothing is re-parented: the receiver strips what is tagged
            for s in dropped:
                s._set_attribute(SKIP_TAG, 1)
            for s in discarded:
                s._set_attribute(SKIP_TAG, 1)
            chunk_root._set_attribute(POLICY_TAG, policy.version)  # type: ignore[union-attr]
            chunk_root._set_attribute(LEFT_OUT_TAG, removed)
            removed = 0
        if whole or (floor and len(trace) > 1):
            chunk_root._set_attribute(POLICY_TAG, policy.version)  # type: ignore[union-attr]
            chunk_root._set_attribute(WHOLE_TAG, whole or "share")
        if not removed:
            return trace
        if not kept:  # the whole chunk was a lone span that the policy removes
            sink = self.stats_sink
            if dropped and sink is not None:
                for s in dropped:
                    s._set_attribute(_SAMPLING_PRIORITY_KEY, -1)
                try:
                    sink(dropped)
                except Exception:
                    log.debug("could not hand removed spans to client-side stats", exc_info=True)
            return None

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
        remember = self._moved.add
        for sid in gone:  # for a span that finishes later and names a removed span as its parent
            pid = parent_of[sid]
            while pid in gone:
                pid = parent_of[pid]
            if pid:
                remember(sid, pid)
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
