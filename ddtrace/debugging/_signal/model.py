import abc
from collections import ChainMap
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from enum import Enum
import time
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import Optional
from typing import Protocol
from typing import cast

from ddtrace.debugging._expressions import DDExpressionEvaluationError
from ddtrace.debugging._expressions import EvalBudget
from ddtrace.debugging._expressions import EvaluationTimeoutError
from ddtrace.debugging._probe.model import Probe
from ddtrace.debugging._probe.model import ProbeConditionMixin
from ddtrace.debugging._probe.model import ProbeEvalTiming
from ddtrace.debugging._probe.model import TimingMixin
from ddtrace.debugging._safety import get_args
from ddtrace.debugging._sampling import DebuggerSampler
from ddtrace.debugging._sampling import Decision
from ddtrace.debugging._session import Session
from ddtrace.internal.compat import ExcInfoType
from ddtrace.internal.metrics import Metrics
from ddtrace.internal.native import uuid4
from ddtrace.internal.rate_limiter import RateLimitExceeded
from ddtrace.internal.settings.dynamic_instrumentation import config as di_config
from ddtrace.internal.utils.time import Time


if TYPE_CHECKING:
    from threading import Thread


class TraceContextProtocol(Protocol):
    """Structural stand-in for ddtrace.trace.Span or ddtrace.trace.Context, so this module does not need to
    import from the tracing product.
    """

    trace_id: Optional[int]
    span_id: Optional[int]
    _meta: dict[str, str]


@dataclass
class EvaluationError:
    expr: str
    message: str


class SignalState(str, Enum):
    NONE = "NONE"
    SKIP_COND = "SKIP_COND"
    SKIP_COND_ERROR = "SKIP_COND_ERROR"
    SKIP_RATE_GLOBAL = "SKIP_RATE_GLOBAL"
    SKIP_RATE_PROBE = "SKIP_RATE_PROBE"
    SKIP_REJECTED = "SKIP_REJECTED"
    SKIP_BUDGET = "SKIP_BUDGET"
    SKIP_CAPPED = "SKIP_CAPPED"
    COND_ERROR = "COND_ERROR"
    COND_TIMEOUT = "COND_TIMEOUT"
    EVAL_ERROR = "EVAL_ERROR"
    EVAL_TIMEOUT = "EVAL_TIMEOUT"
    DONE = "DONE"


# How a firing the sampler turned away, at the gate or at admission, is recorded
# on its signal, so that the collector reports why it was skipped.
_SAMPLING_SKIP_STATES = {
    Decision.DROP_SAMPLED: SignalState.SKIP_RATE_GLOBAL,
    Decision.DROP_CAPPED: SignalState.SKIP_CAPPED,
    Decision.DROP_RATE: SignalState.SKIP_RATE_PROBE,
    Decision.DROP_REJECTED: SignalState.SKIP_REJECTED,
}


class SignalTrack(str, Enum):
    DEFAULT = "default"
    LOGS = "logs"
    SNAPSHOT = "snapshot"


# Probe type -> signal class that the probe emits. Signal subclasses register
# themselves with the probes class keyword when their module is imported.
_PROBE_SIGNALS: dict[type[Probe], type["Signal"]] = {}


@dataclass
class Signal(abc.ABC):
    """Debugger signal base class.

    Used to model the data carried by the signal emitted by a probe when it is
    triggered.

    A signal holds the evaluation budget of its probe invocation and passes
    it to every expression it evaluates, at entry and at exit alike, so that
    evaluation_timeout_ms bounds them all together. Only evaluations are
    charged, not the work in between, such as serializing a snapshot, which
    capture_timeout_ms bounds separately.

    Probes with an evaluation timing will trigger the following logic:

    - If the timing is on ENTRY, the probe will trigger on entry and on exit,
      but the sampling checks and the condition will only be evaluated on entry.

    - If the timing is on EXIT, the probe will trigger on exit only, and the
      sampling checks and the condition will be evaluated on exit.

    - IF the timing is DEFAULT, the probe will trigger on the default timing for
      the signal.

    - If the probe has no timing, it defaults to the ENTRY timing.
    """

    __default_timing__: ClassVar[ProbeEvalTiming] = ProbeEvalTiming.EXIT
    __track__: ClassVar[SignalTrack] = SignalTrack.DEFAULT

    probe: Probe
    frame: FrameType
    thread: "Thread"
    trace_context: Optional[TraceContextProtocol] = None
    state: str = SignalState.NONE
    errors: list[EvaluationError] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)
    uuid: str = field(default_factory=uuid4, init=False)
    _eval_duration_ms: Optional[float] = field(default=None, init=False, repr=False)
    _eval_budget: EvalBudget = field(
        default_factory=lambda: EvalBudget(int(di_config.evaluation_timeout_ms * 1_000_000)),
        init=False,
        repr=False,
    )

    def __init_subclass__(cls, probes: tuple[type[Probe], ...] = (), **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        # Only the class that names the probe types handles them; subclasses do
        # not inherit the registration. A class re-created by a module reload
        # replaces its previous version.
        for probe_type in probes:
            other = _PROBE_SIGNALS.get(probe_type)
            if other is not None and (other.__module__, other.__qualname__) != (cls.__module__, cls.__qualname__):
                msg = f"{probe_type.__name__} is already handled by {other.__module__}.{other.__qualname__}"
                raise TypeError(msg)
            _PROBE_SIGNALS[probe_type] = cls

    def __post_init__(self) -> None:
        probe = self.probe
        if isinstance(probe, TimingMixin):
            eval_at = probe.evaluate_at
            self._timing = self.__default_timing__ if eval_at is ProbeEvalTiming.DEFAULT else eval_at
        else:
            self._timing = ProbeEvalTiming.ENTRY

    def _eval_condition(self, scope: Mapping[str, Any]) -> bool:
        """Evaluate the probe condition against the collected frame."""
        probe = self.probe
        if not isinstance(probe, ProbeConditionMixin):
            # The probe has no condition, so it should always trigger.
            return True

        # RFC: skip at probe entry when error rate has been exceeded previously
        if Time.monotonic() < probe._error_throttled_until:
            self.state = SignalState.SKIP_COND_ERROR
            return False

        condition = probe.condition
        if condition is None:
            return True

        t_start = Time.monotonic()
        eval_timeout_ms = di_config.evaluation_timeout_ms
        error: Optional[tuple[str, str]] = None
        error_state = SignalState.COND_ERROR
        try:
            result = bool(condition.eval(scope, self._eval_budget))
        except EvaluationTimeoutError:
            error = (condition.dsl, f"Condition evaluation timed out after {eval_timeout_ms}ms")
            error_state = SignalState.COND_TIMEOUT
        except DDExpressionEvaluationError as e:
            error = (e.dsl, e.error)
        finally:
            self._eval_duration_ms = (Time.monotonic() - t_start) * 1000

        if error is not None:
            # Timeouts feed the same throttle as evaluation errors
            self._record_evaluation_error(*error, error_state)
            return False

        # RFC: treat evaluation overruns as guardrail input — feed into the error throttle
        if self._eval_duration_ms > eval_timeout_ms:
            self._record_evaluation_error(
                condition.dsl,
                f"Condition evaluation exceeded budget: {self._eval_duration_ms:.1f}ms > {eval_timeout_ms}ms",
            )
            return False

        if result:
            return True

        self.state = SignalState.SKIP_COND
        return False

    def _record_evaluation_error(self, expr: str, message: str, state: SignalState = SignalState.COND_ERROR) -> None:
        probe = cast(ProbeConditionMixin, self.probe)
        self.errors.append(EvaluationError(expr=expr, message=message))
        if probe.condition_error_limiter.limit() is RateLimitExceeded:
            probe._error_throttled_until = Time.monotonic() + probe.condition_error_limiter.tau
            self.state = SignalState.SKIP_COND_ERROR
        else:
            self.state = state

    def _session_check(self) -> bool:
        # Check that we emit signals from probes with a session ID only if the
        # session is active. If the probe has no session ID, or the session ID
        # is active, we can proceed with the signal emission.
        session_id = self.probe.tags.get("session_id")
        if session_id is not None:
            session = Session.lookup(session_id)
            return session is not None and session.level >= 1
        return True

    def _budget_exceeded(self) -> bool:
        session = self.session
        if session is not None:
            probe = self.probe
            session.count_probe(probe.probe_id)
            if session.get_probe_count(probe.probe_id) > getattr(probe, "__budget__", float("inf")):
                self.state = SignalState.SKIP_BUDGET
                return True
        return False

    def _skipped_by(self, decision: Decision) -> bool:
        if decision is Decision.FIRE:
            return False

        self.state = _SAMPLING_SKIP_STATES[decision]
        return True

    def _gated_out(self) -> bool:
        """Ask the sampler's gate, before any work towards evaluating the probe."""
        return self._skipped_by(DebuggerSampler.evaluate(self.probe))

    def _sampled_out(self) -> bool:
        """Ask the sampler for admission, right before capturing."""
        return self._skipped_by(DebuggerSampler.admit(self.probe))

    @property
    def __type__(self) -> Optional[str]:
        """debugger.events.*/debugger.capture.incomplete's event_type tag,
        and (for LogSignal) the backend wire payload's
        debugger.snapshot.type field. None here means "no defined
        event_type yet" (e.g. span probes) -- subclasses override as
        needed; see LogSignal and Snapshot.
        """
        return None

    @property
    def session(self) -> Optional[Session]:
        session_id = self.probe.tags.get("session_id")
        return Session.lookup(session_id) if session_id is not None else None

    @property
    def args(self) -> dict[str, Any]:
        return dict(get_args(self.frame))

    @abc.abstractmethod
    def enter(self, scope: Mapping[str, Any]) -> None:
        pass

    @abc.abstractmethod
    def exit(self, retval: Any, exc_info: ExcInfoType, duration: int, scope: Mapping[str, Any]) -> None:
        pass

    @abc.abstractmethod
    def line(self, scope: Mapping[str, Any]) -> None:
        pass

    def do_enter(self) -> None:
        if not self._session_check():
            return

        if self._timing is not ProbeEvalTiming.ENTRY:
            return

        if self._gated_out():
            return

        scope = ChainMap(self.args, self.frame.f_globals)
        if not self._eval_condition(scope):
            return

        if self._sampled_out():
            return

        if self._budget_exceeded():
            return

        self.enter(scope)

    def do_exit(self, retval: Any, exc_info: ExcInfoType, duration: int) -> None:
        if not self._session_check():
            return

        if self.state is not SignalState.NONE:
            # The signal has already been handled and move to a final state
            return

        if self._timing is ProbeEvalTiming.EXIT and self._gated_out():
            return

        frame = self.frame
        extra: dict[str, Any] = {"@duration": duration / 1e6}  # milliseconds

        if (exc := exc_info[1]) is not None:
            extra["@exception"] = exc
        else:
            extra["@return"] = retval

        scope = ChainMap(extra, frame.f_locals, frame.f_globals)

        if self._timing is ProbeEvalTiming.EXIT:
            # We only evaluate the condition and admit the capture on exit if it
            # is a probe with timing on exit
            if not self._eval_condition(scope):
                return

            if self._sampled_out():
                return

            if self._budget_exceeded():
                return

        self.exit(retval, cast(ExcInfoType, exc_info), duration or 0, scope)

        if self.state is SignalState.NONE:
            self.state = SignalState.DONE

    def do_line(self) -> None:
        if not self._session_check():
            return

        if self._gated_out():
            return

        frame = self.frame
        scope = ChainMap(frame.f_locals, frame.f_globals)

        if not self._eval_condition(scope):
            return

        if self._sampled_out():
            return

        if self._budget_exceeded():
            return

        self.line(scope)

        if self.state is SignalState.NONE:
            self.state = SignalState.DONE

    @classmethod
    def create(
        cls, probe: Probe, frame: FrameType, thread: "Thread", trace_context: Optional[Any], meter: Metrics.Meter
    ) -> "Signal":
        """Create the signal emitted by probe. Override to change how a signal is constructed."""
        return cls(probe=probe, frame=frame, thread=thread, trace_context=trace_context)


def _lookup_signal_type(probe_type: type[Probe]) -> type[Signal]:
    try:
        return _PROBE_SIGNALS[probe_type]
    except KeyError:
        pass

    # Fall back to the closest registered ancestor of the probe type.
    for base in probe_type.__mro__[1:]:
        if (signal_type := _PROBE_SIGNALS.get(base)) is not None:
            return signal_type

    raise TypeError(f"Unsupported probe type: {probe_type}")


def _signal_for_probe(
    probe: Probe, frame: FrameType, thread: "Thread", trace_context: Optional[Any], meter: Metrics.Meter
) -> Signal:
    """Create the signal for probe with the signal class registered for its type.

    Callers should use signal_for_probe from ddtrace.debugging._signal.catalog,
    which guarantees that every signal class has been registered.
    """
    return _lookup_signal_type(type(probe)).create(probe, frame, thread, trace_context, meter)
