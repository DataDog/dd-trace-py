from dataclasses import dataclass
from dataclasses import field
import typing as t


FULL = "full"
SAMPLE = "sample"
COLLAPSE = "collapse"
METRICS_ONLY = "metrics_only"
OFF = "off"
MODES = (FULL, SAMPLE, COLLAPSE, METRICS_ONLY, OFF)

DEFAULT_OUTLIER_MS = 250.0


@dataclass(frozen=True)
class Rule:
    """What to do with the spans of one integration (or one operation of it) that are not pinned.

    full          send every span
    sample        send a deterministic ``rate`` share of spans (hash of trace and span id)
    collapse      per parent and resource, send the first span as an exemplar carrying the group's count,
                  total and longest duration, and drop its siblings
    metrics_only  send no span; request, error and latency stats still include it
    off           send no span and leave it out of client-side stats
    """

    mode: str = FULL
    rate: float = 1.0
    min_group: int = 2


FULL_RULE = Rule()


@dataclass(frozen=True)
class Policy:
    version: str
    default: Rule = FULL_RULE
    integrations: dict[str, Rule] = field(default_factory=dict)
    operations: dict[tuple[str, str], Rule] = field(default_factory=dict)
    outlier_ms: dict[str, float] = field(default_factory=dict)  # per integration, "*" is the default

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
            integrations[comp] = rule(body, "integrations.%s" % comp)
            for op, op_body in ((body or {}).get("operations") or {}).items():
                operations[(comp, op)] = rule(op_body, "integrations.%s.operations.%s" % (comp, op))
        outliers = doc.get("outlier_ms") or {}
        if not isinstance(outliers, dict) or not all(isinstance(v, (int, float)) and v >= 0 for v in outliers.values()):
            raise ValueError("outlier_ms must map integration names to non-negative numbers")
        return cls(
            version=version,
            default=rule(doc.get("default") or {}, "default"),
            integrations=integrations,
            operations=operations,
            outlier_ms={k: float(v) for k, v in outliers.items()},
        )
