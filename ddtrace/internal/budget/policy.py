from dataclasses import dataclass
from dataclasses import field
import typing as t


FULL = "full"
SAMPLE = "sample"
COLLAPSE = "collapse"
METRICS_ONLY = "metrics_only"
OFF = "off"
MODES = (FULL, SAMPLE, COLLAPSE, METRICS_ONLY, OFF)

LEVEL_FULL = "full"
LEVEL_INTEGRATION = "integration"
LEVEL_SERVICE = "service"
LEVELS = (LEVEL_FULL, LEVEL_INTEGRATION, LEVEL_SERVICE)

ROUTE_REMOVE = "remove"
ROUTE_MARK = "mark"
ROUTES = (ROUTE_REMOVE, ROUTE_MARK)

DEFAULT_OUTLIER_MS = 250.0


@dataclass(frozen=True)
class Rule:
    """What to do with the spans of one integration (or one operation of it) that are not pinned.

    full          send every span
    sample        send the operation's spans in a ``rate`` share of traces, chosen by a hash of the trace id alone, so
                  every process makes the same choice for a trace and a lower rate keeps a subset of a higher one;
                  each span sent carries the rate so counts can be scaled back
    collapse      per parent and resource, send the first span as an exemplar carrying the group's count,
                  total and longest duration, and drop its siblings
    metrics_only  send no span. If the span is one that client-side stats count (a service entry span or a
                  measured span) the request, error and latency stats still include it; any other span had no
                  such stats to begin with and leaves nothing behind
    off           send no span and leave it out of client-side stats
    """

    mode: str = FULL
    rate: float = 1.0
    min_group: int = 2


FULL_RULE = Rule()


@dataclass(frozen=True)
class KeepWhole:
    """Local late decision: send a finished chunk untouched when it holds evidence that the request went wrong.

    errors     the chunk contains an error span
    slow       the chunk's entry span ran longer than 1.5 times this process's running 99th percentile for that
               endpoint
    max_per_s  ceiling on chunks kept this way per second and process, so an incident cannot spend without limit;
               above it the ordinary rules apply (error and outlier spans are still always sent)
    """

    errors: bool = True
    slow: bool = True
    max_per_s: float = 5.0


KEEP_WHOLE = KeepWhole()


@dataclass(frozen=True)
class Policy:
    version: str
    default: Rule = FULL_RULE
    integrations: dict[str, Rule] = field(default_factory=dict)
    operations: dict[tuple[str, str], Rule] = field(default_factory=dict)
    outlier_ms: dict[str, float] = field(default_factory=dict)  # per integration, "*" is the default
    keep_whole: KeepWhole = KEEP_WHOLE
    # Share of traces, chosen by the trace id alone, in which no rule removes anything, whatever its mode. These
    # traces are complete in every service that has the policy, and the share is a known rate to scale counts
    # back by for every mode.
    whole_trace_share: float = 0.0
    # A preset for every span that has no rule of its own. A span without a ``component`` (one the application
    # made by hand) is never skipped by a level.
    #   integration  skip a span whose parent in the chunk belongs to the same integration, unless it is a measured
    #                span or the span from which the integration hands over to other work (it has a child of
    #                another integration, or one made by hand): a framework's inner steps go, its entry and the
    #                handler that does the work stay
    #   service      skip a span whose parent in the chunk has the same service, unless it leaves the process
    #                (a client, producer or consumer span, or a datastore span)
    level: str = LEVEL_FULL
    # How a span that a rule or the level reduces leaves the picture.
    #   remove  the tracer takes it out of the chunk, re-parents its children and hands it to client-side stats
    #   mark    the tracer only tags it; whoever receives the chunk computes stats on all of it and then strips the
    #           tagged spans. Nothing is re-parented and no span id disappears.
    route: str = ROUTE_REMOVE

    def explicit_rule(self, component: str, name: str) -> t.Optional[Rule]:
        return self.operations.get((component, name)) or self.integrations.get(component)

    def rule_for(self, component: str, name: str) -> Rule:
        return self.operations.get((component, name)) or self.integrations.get(component) or self.default

    def outlier_ns(self, component: str) -> int:
        return int(self.outlier_ms.get(component, self.outlier_ms.get("*", DEFAULT_OUTLIER_MS)) * 1e6)

    @classmethod
    def from_dict(cls, doc: t.Any) -> "Policy":
        """Parse and validate a ``tracing_budget`` document; raise ``ValueError`` on anything unexpected."""
        if not isinstance(doc, dict):
            raise ValueError("tracing_budget must be an object")
        version = doc.get("version")
        if not isinstance(version, str) or not version:
            raise ValueError("tracing_budget.version must be a non-empty string")

        def rule(d: t.Any, where: str) -> Rule:
            if not isinstance(d, dict):
                raise ValueError("%s must be an object" % where)
            mode = d.get("mode", FULL)
            if mode not in MODES:
                raise ValueError("%s: unknown mode %r" % (where, mode))
            rate = d.get("rate", 1.0)
            if not isinstance(rate, (int, float)) or isinstance(rate, bool) or not 0.0 <= rate <= 1.0:
                raise ValueError("%s: rate must be between 0 and 1" % where)
            group = d.get("min_group", 2)
            if not isinstance(group, int) or isinstance(group, bool) or group < 2:
                raise ValueError("%s: min_group must be an integer of at least 2" % where)
            return Rule(mode, float(rate), group)

        integrations: dict[str, Rule] = {}
        operations: dict[tuple[str, str], Rule] = {}
        for comp, body in (doc.get("integrations") or {}).items():
            checked = rule(body, "integrations.%s" % comp)
            if "mode" in body:  # without one the entry only holds operations, and the level or default applies
                integrations[comp] = checked
            for op, op_body in ((body or {}).get("operations") or {}).items():
                operations[(comp, op)] = rule(op_body, "integrations.%s.operations.%s" % (comp, op))
        outliers = doc.get("outlier_ms") or {}
        if not isinstance(outliers, dict) or not all(isinstance(v, (int, float)) and v >= 0 for v in outliers.values()):
            raise ValueError("outlier_ms must map integration names to non-negative numbers")
        kw = doc.get("keep_whole")
        if kw is None:
            keep_whole = KEEP_WHOLE
        else:
            if not isinstance(kw, dict):
                raise ValueError("keep_whole must be an object")
            per_s = kw.get("max_per_s", KEEP_WHOLE.max_per_s)
            if not isinstance(per_s, (int, float)) or isinstance(per_s, bool) or per_s < 0:
                raise ValueError("keep_whole.max_per_s must be a non-negative number")
            keep_whole = KeepWhole(bool(kw.get("errors", True)), bool(kw.get("slow", True)), float(per_s))
        share = doc.get("whole_trace_share", 0.0)
        if not isinstance(share, (int, float)) or isinstance(share, bool) or not 0.0 <= share <= 1.0:
            raise ValueError("whole_trace_share must be between 0 and 1")
        level = doc.get("level", LEVEL_FULL)
        if level not in LEVELS:
            raise ValueError("level: unknown level %r" % (level,))
        route = doc.get("route", ROUTE_REMOVE)
        if route not in ROUTES:
            raise ValueError("route: unknown route %r" % (route,))
        return cls(
            level=level,
            route=route,
            whole_trace_share=float(share),
            keep_whole=keep_whole,
            version=version,
            default=rule(doc.get("default") or {}, "default"),
            integrations=integrations,
            operations=operations,
            outlier_ms={k: float(v) for k, v in outliers.items()},
        )
