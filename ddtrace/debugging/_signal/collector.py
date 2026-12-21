import os
from typing import Any
from typing import Callable

from ddtrace.debugging._encoding import BufferedEncoder
from ddtrace.debugging._metrics import metrics
from ddtrace.debugging._probe.model import LogProbeMixin
from ddtrace.debugging._signal.log import LogSignal
from ddtrace.debugging._signal.model import Signal
from ddtrace.debugging._signal.model import SignalState
from ddtrace.debugging._signal.model import SignalTrack
from ddtrace.debugging._signal.snapshot import Snapshot
from ddtrace.internal._encoding import BufferFull
from ddtrace.internal.compat import ExcInfoType
from ddtrace.internal.logger import get_logger


CaptorType = Callable[[list[tuple[str, Any]], list[tuple[str, Any]], ExcInfoType, int], Any]

log = get_logger(__name__)

_EVAL_ERROR_KINDS: dict[str, str] = {SignalState.COND_ERROR: "condition", SignalState.EVAL_ERROR: "value"}

meter = metrics.get_meter("signal.collector")
# Guardrail metrics use the unprefixed names shared by all tracers in the debugger namespace.
guardrails_meter = metrics.get_meter("")


def _event_type(signal: Signal) -> str:
    probe = signal.probe
    # Capture expressions produce snapshot data, and share the snapshot rate and budget.
    return (
        "snapshot" if isinstance(probe, LogProbeMixin) and (probe.take_snapshot or probe.capture_expressions) else "log"
    )


class SignalCollector:
    """Debugger signal collector.

    This is used to collect and encode signals emitted by probes as soon as
    requested. The ``push`` method is intended to be called after a line-level
    signal is fully emitted, and information is available and ready to be
    encoded, or the signal status indicate it should be skipped.
    """

    def __init__(self, tracks: dict[SignalTrack, BufferedEncoder]) -> None:
        self._tracks = tracks

    def _enqueue(self, log_signal: LogSignal) -> bool:
        """Queue the signal for encoding, and tell whether it was queued."""
        try:
            log.debug(
                "[%s][P: %s] SignalCollector enqueue signal on track %s",
                os.getpid(),
                os.getppid(),
                log_signal.__track__,
            )
            self._tracks[log_signal.__track__].put(log_signal)
            return True
        except BufferFull:
            log.debug("Encoder buffer full")
            guardrails_meter.increment(
                "events.dropped",
                tags={"reason": "queueFull", "event_type": _event_type(log_signal)},
            )
        except KeyError:
            log.error("No encoder for signal track %s", log_signal.__track__)
        return False

    def push(self, signal: Signal) -> bool:
        """Collect the signal, and tell whether it emitted an event."""
        if signal.state is SignalState.SKIP_COND:
            # Condition evaluated to False — not a guardrail event, no metric
            pass
        elif signal.state is SignalState.SKIP_COND_ERROR:
            guardrails_meter.increment(
                "events.skipped",
                tags={"reason": "evaluationErrorThrottled", "event_type": _event_type(signal)},
            )
        elif signal.state in _EVAL_ERROR_KINDS:
            guardrails_meter.increment(
                "evaluation.errors",
                tags={"probe_type": type(signal.probe).__name__, "error_kind": _EVAL_ERROR_KINDS[signal.state]},
            )
        elif signal.state is SignalState.SKIP_RATE_GLOBAL:
            guardrails_meter.increment(
                "events.skipped",
                tags={"reason": "rateLimitGlobal", "event_type": _event_type(signal)},
            )
        elif signal.state is SignalState.SKIP_RATE_PROBE:
            guardrails_meter.increment(
                "events.skipped",
                tags={"reason": "rateLimitProbe", "event_type": _event_type(signal)},
            )
        elif signal.state is SignalState.SKIP_REJECTED:
            # The trace was rejected by an earlier probe firing in it, which was
            # reported against the limit that refused it.
            guardrails_meter.increment(
                "events.skipped",
                tags={"reason": "traceNotSampled", "event_type": _event_type(signal)},
            )
        elif signal.state is SignalState.SKIP_SESSION_BUDGET or signal.state is SignalState.SKIP_CAPPED:
            # Both a session's per-probe budget and the coordinated sampling cap
            # of one snapshot per probe per trace are invocation budgets.
            guardrails_meter.increment(
                "events.skipped",
                tags={"reason": "budgetExceededInvocation", "event_type": _event_type(signal)},
            )
        elif signal.state is SignalState.SKIP_PROBE_BUDGET:
            guardrails_meter.increment(
                "events.skipped",
                tags={"reason": "budgetExceeded", "event_type": _event_type(signal)},
            )
        elif signal.state is SignalState.DONE:
            meter.increment("signal", tags={"probe_id": signal.probe.probe_id})

        # Emit evaluation duration if measured
        if signal._eval_duration_ms is not None:
            guardrails_meter.distribution(
                "evaluation.duration",
                signal._eval_duration_ms,
                tags={"probe_type": type(signal.probe).__name__, "evaluation_kind": "condition"},
            )

        # Emit capture and template evaluation durations for snapshots
        if isinstance(signal, Snapshot):
            if signal._template_eval_duration_ms is not None:
                guardrails_meter.distribution(
                    "evaluation.duration",
                    signal._template_eval_duration_ms,
                    tags={"probe_type": type(signal.probe).__name__, "evaluation_kind": "template"},
                )
            if signal._capture_duration_ms is not None:
                truncated = "true" if signal.errors else "false"
                guardrails_meter.distribution(
                    "capture.duration",
                    signal._capture_duration_ms,
                    tags={"probe_type": type(signal.probe).__name__, "truncated": truncated},
                )

        if (
            isinstance(signal, LogSignal)
            and signal.state in {SignalState.DONE, SignalState.COND_ERROR, SignalState.EVAL_ERROR}
            and signal.has_message()
        ):
            log.debug("Enqueueing signal %s", signal)
            # This signal emits a log message
            return self._enqueue(signal)

        log.debug(
            "Skipping signal %s (has message: %s)", signal, isinstance(signal, LogSignal) and signal.has_message()
        )
        return False
