import abc
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from dataclasses import fields
from enum import Enum
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union

from ddtrace.debugging._budget import BudgetSpec
from ddtrace.debugging._budget import ProbeBudget
from ddtrace.debugging._expressions import DDExpression
from ddtrace.debugging._redaction import DDRedactedExpression
from ddtrace.internal.compat import maybe_stringify
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import _resolve
from ddtrace.internal.rate_limiter import BudgetRateLimiterWithJitter as RateLimiter
from ddtrace.internal.safety import _isinstance
from ddtrace.internal.utils.cache import cached


log = get_logger(__name__)

DEFAULT_PROBE_RATE = 5000.0
DEFAULT_SNAPSHOT_PROBE_RATE = 1.0
DEFAULT_TRIGGER_PROBE_RATE = 1.0 / 60.0  # 1 per minute
DEFAULT_PROBE_CONDITION_ERROR_RATE = 1.0 / 60 / 5


@cached()
def _resolve_source_file(_path: str) -> Optional[Path]:
    """Resolve the source path for the given path.

    This recursively strips parent directories until it finds a file that
    exists according to sys.path.
    """
    # Probe paths can come from remote-config with Windows-style backslash
    # separators (e.g. from a Windows client) even when running on a POSIX
    # system, where pathlib does not treat "\\" as a separator.
    path = Path(_path.replace("\\", "/"))
    if path.is_file():
        return path.resolve()

    # Stripping successive leading components is just successive suffixes of the
    # parts, and avoids building a path object per ancestor. The anchor is never a
    # candidate, which is why an absolute path starts one component in.
    parts = path.parts
    for start in range(1 if path.anchor else 0, len(parts)):
        if (resolved_path := _resolve(Path(*parts[start:]))) is not None:
            return resolved_path

    return None


MAXLEVEL = 2
MAXSIZE = 100
MAXLEN = 255
MAXFIELDS = 20


_CAPTURE_LIMITS_KEY_MAP = {
    "maxReferenceDepth": "max_level",
    "maxCollectionSize": "max_size",
    "maxLength": "max_len",
    "maxFieldCount": "max_fields",
}


@dataclass
class CaptureLimits:
    max_level: int = MAXLEVEL
    max_size: int = MAXSIZE
    max_len: int = MAXLEN
    max_fields: int = MAXFIELDS

    @classmethod
    def parse(cls, data: dict[str, Any]) -> "CaptureLimits":
        return cls(**{_CAPTURE_LIMITS_KEY_MAP.get(k, k): v for k, v in data.items()})


DEFAULT_CAPTURE_LIMITS = CaptureLimits()


# NOTE: Probe dataclasses are mutable, but have an identity, so can be hashed.
# When defining a probe class, the `eq` parameter of the `dataclass` decorator
# should be set to `False` to allow the `__hash__` method from the base Probe
# class to be used.


@dataclass
class Probe(abc.ABC):
    __context_creator__ = False

    probe_id: str
    version: int
    tags: dict[str, Any] = field(compare=False)

    def update(self, other: "Probe") -> None:
        """Update the mutable fields from another probe."""
        if self.probe_id != other.probe_id:
            log.error("Probe ID mismatch when updating mutable fields")
            return

        if self.version == other.version:
            return

        for attrib in (f.name for f in fields(self) if f.compare):
            setattr(self, attrib, getattr(other, attrib))

        # The runtime state was accrued by the previous version, so a new one
        # starts afresh.
        probe: Probe = self
        if isinstance(probe, AbstractProbeMixIn):
            probe._reset_runtime_state()

    def is_sampled(self) -> bool:
        """Whether this probe takes part in coordinated sampling."""
        return False

    def __hash__(self) -> int:
        return hash(self.probe_id)


class AbstractProbeMixIn(abc.ABC):
    def __post_init__(self) -> None: ...

    def _reset_runtime_state(self) -> None:
        """Reset the state accrued at runtime, when the probe is updated to a new version.

        Mixins that hold such state extend this and call super(), so that every
        mixin of a probe resets its own.
        """


@dataclass
class RateLimitMixin(AbstractProbeMixIn):
    rate: float
    limiter: RateLimiter = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.limiter = RateLimiter(
            limit_rate=self.rate,
            tau=1.0 / self.rate if self.rate else 1.0,
            on_exceed=lambda: log.debug("Rate limit exceeded for %r", self),
            call_once=True,
            raise_on_exceed=False,
        )


@dataclass
class BudgetMixin(AbstractProbeMixIn):
    """Probe with an event budget.

    If the budget spec is None, then the probe has no budget.
    """

    budget_spec: Optional[BudgetSpec]
    budget: Optional[ProbeBudget] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.reset_budget()

    def _reset_runtime_state(self) -> None:
        super()._reset_runtime_state()
        # A new version starts with a full budget.
        self.reset_budget()

    def reset_budget(self) -> None:
        """Give the probe a full budget."""
        self.budget = self.budget_spec.create() if self.budget_spec is not None else None


def get_budget(probe: Probe) -> Optional[ProbeBudget]:
    """The event budget of the probe, if it has one."""
    return getattr(probe, "budget", None)


@dataclass
class ProbeConditionMixin(AbstractProbeMixIn):
    """Conditional probe.

    If the condition is ``None``, then this is equivalent to a non-conditional
    probe.
    """

    condition: Optional[DDExpression]
    condition_error_rate: float = field(compare=False)
    condition_error_limiter: RateLimiter = field(init=False, repr=False, compare=False)
    # monotonic timestamp before which evaluation should be skipped at probe entry (RFC: probe-entry skip)
    _error_throttled_until: float = field(default=0.0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self._reset_error_throttle()

    def _reset_runtime_state(self) -> None:
        super()._reset_runtime_state()
        # A new version may fix the expression that tripped the error throttle.
        self._reset_error_throttle()

    def _reset_error_throttle(self) -> None:
        self.condition_error_limiter = RateLimiter(
            limit_rate=self.condition_error_rate,
            tau=1.0 / self.condition_error_rate if self.condition_error_rate else 1.0,
            on_exceed=lambda: log.debug("Condition error rate limit exceeded for %r", self),
            call_once=True,
            raise_on_exceed=False,
        )
        self._error_throttled_until = 0.0


@dataclass
class ProbeLocationMixin(AbstractProbeMixIn):
    def location(self) -> tuple[Optional[str], Optional[Union[str, int]]]:
        """Return a tuple of (location, sublocation) for the probe.
        For example, line probe returns the (file, line) and method probe return (module, method)
        """
        return (None, None)


@dataclass
class LineLocationMixin(ProbeLocationMixin):
    source_file: str = field(compare=False)
    line: int = field(compare=False)
    resolved_source_file: Optional[Path] = field(init=False, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.resolved_source_file = _resolve_source_file(self.source_file)

    def location(self) -> tuple[Optional[str], int]:
        return (maybe_stringify(self.resolved_source_file), self.line)


class ProbeEvalTiming(str, Enum):
    DEFAULT = "DEFAULT"
    ENTRY = "ENTRY"
    EXIT = "EXIT"


@dataclass
class FunctionLocationMixin(ProbeLocationMixin):
    module: str = field(compare=False)
    func_qname: str = field(compare=False)

    def location(self) -> tuple[str, str]:
        return (self.module, self.func_qname)


@dataclass
class TimingMixin(AbstractProbeMixIn):
    evaluate_at: ProbeEvalTiming


class MetricProbeKind(str, Enum):
    COUNTER = "COUNT"
    GAUGE = "GAUGE"
    HISTOGRAM = "HISTOGRAM"
    DISTRIBUTION = "DISTRIBUTION"


@dataclass
class MetricProbeMixin(AbstractProbeMixIn):
    kind: str
    name: str
    value: Optional[DDExpression]


@dataclass(eq=False)
class MetricLineProbe(Probe, LineLocationMixin, MetricProbeMixin, ProbeConditionMixin):
    pass


@dataclass(eq=False)
class MetricFunctionProbe(Probe, FunctionLocationMixin, TimingMixin, MetricProbeMixin, ProbeConditionMixin):
    pass


@dataclass
class TemplateSegment(abc.ABC):
    @abc.abstractmethod
    def eval(self, scope: Mapping[str, Any]) -> str:
        pass


@dataclass
class LiteralTemplateSegment(TemplateSegment):
    str_value: str

    def eval(self, scope: Mapping[str, Any]) -> str:
        return self.str_value


@dataclass
class ExpressionTemplateSegment(TemplateSegment):
    expr: DDRedactedExpression

    def eval(self, scope: Mapping[str, Any]) -> Any:
        return self.expr.eval(scope)


@dataclass
class StringTemplate:
    template: str
    segments: list[TemplateSegment]

    def render(self, scope: Mapping[str, Any], serializer: Callable[[Any], str]) -> str:
        def _to_str(value: Any) -> str:
            return value if _isinstance(value, str) else serializer(value)

        return "".join([_to_str(s.eval(scope)) for s in self.segments])


@dataclass
class CaptureExpression:
    name: str
    expr: DDExpression
    capture: CaptureLimits = field(compare=False)

    @classmethod
    def parse(cls, data: dict[str, Any]) -> "CaptureExpression":
        return cls(
            name=data["name"],
            expr=DDRedactedExpression.compile(data["expr"]),
            capture=CaptureLimits.parse(data["capture"]) if "capture" in data else DEFAULT_CAPTURE_LIMITS,
        )


@dataclass
class LogProbeMixin(AbstractProbeMixIn):
    template: str
    segments: list[TemplateSegment]
    take_snapshot: bool
    capture_expressions: list[CaptureExpression]
    limits: CaptureLimits = field(compare=False)

    @property
    def __session_budget__(self) -> int:
        return 10 if self.take_snapshot or self.capture_expressions else 100


@dataclass(eq=False)
class LogLineProbe(Probe, LineLocationMixin, LogProbeMixin, ProbeConditionMixin, RateLimitMixin, BudgetMixin):
    def is_sampled(self) -> bool:
        return self.take_snapshot or bool(self.capture_expressions)


@dataclass(eq=False)
class LogFunctionProbe(
    Probe, FunctionLocationMixin, TimingMixin, LogProbeMixin, ProbeConditionMixin, RateLimitMixin, BudgetMixin
):
    def is_sampled(self) -> bool:
        return self.take_snapshot or bool(self.capture_expressions)


@dataclass
class SpanProbeMixin:
    pass


@dataclass(eq=False)
class SpanFunctionProbe(Probe, FunctionLocationMixin, SpanProbeMixin, ProbeConditionMixin):
    __context_creator__: bool = field(default=True, init=False, repr=False, compare=False)


class SpanDecorationTargetSpan(str, Enum):
    ROOT = "ROOT"
    ACTIVE = "ACTIVE"


@dataclass
class SpanDecorationTag:
    name: str
    value: StringTemplate


@dataclass
class SpanDecoration:
    when: Optional[DDExpression]
    tags: list[SpanDecorationTag]


@dataclass
class SpanDecorationMixin:
    target_span: SpanDecorationTargetSpan
    decorations: list[SpanDecoration]


@dataclass(eq=False)
class SpanDecorationLineProbe(Probe, LineLocationMixin, SpanDecorationMixin):
    pass


@dataclass(eq=False)
class SpanDecorationFunctionProbe(Probe, FunctionLocationMixin, TimingMixin, SpanDecorationMixin):
    pass


@dataclass
class SessionMixin:
    session_id: str
    level: int


@dataclass(eq=False)
class TriggerLineProbe(Probe, LineLocationMixin, SessionMixin, ProbeConditionMixin, RateLimitMixin):
    pass


@dataclass(eq=False)
class TriggerFunctionProbe(Probe, FunctionLocationMixin, SessionMixin, ProbeConditionMixin, RateLimitMixin):
    pass


LineProbe = Union[LogLineProbe, MetricLineProbe, SpanDecorationLineProbe, TriggerLineProbe]
FunctionProbe = Union[
    LogFunctionProbe, MetricFunctionProbe, SpanFunctionProbe, SpanDecorationFunctionProbe, TriggerFunctionProbe
]


class ProbeType(str, Enum):
    LOG_PROBE = "LOG_PROBE"
    METRIC_PROBE = "METRIC_PROBE"
    SPAN_PROBE = "SPAN_PROBE"
    SPAN_DECORATION_PROBE = "SPAN_DECORATION_PROBE"
    TRIGGER_PROBE = "TRIGGER_PROBE"
