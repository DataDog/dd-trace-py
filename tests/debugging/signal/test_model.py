import sys
import threading
from time import monotonic
from unittest import mock

from ddtrace.debugging._budget import BudgetSpec
from ddtrace.debugging._budget import BudgetUnit
from ddtrace.debugging._expressions import DDExpression
from ddtrace.debugging._expressions import DDExpressionEvaluationError
from ddtrace.debugging._expressions import dd_compile
from ddtrace.debugging._probe.model import ProbeEvalTiming
from ddtrace.debugging._session import Session
from ddtrace.debugging._signal.model import Signal
from ddtrace.debugging._signal.model import SignalState
from tests.debugging.utils import create_log_function_probe
from tests.debugging.utils import create_log_line_probe
from tests.debugging.utils import create_snapshot_line_probe


class MockSignal(Signal):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scope = {}

    def enter(self, scope):
        self.scope = scope

    def exit(self, retval, exc_info, duration, scope):
        self.scope = scope

    def line(self, scope):
        self.scope = scope


def _make_signal(probe):
    return MockSignal(probe=probe, frame=sys._getframe(), thread=threading.current_thread())


def test_enriched_args_locals_globals():
    duration = 123456
    signal = MockSignal(
        probe=create_log_function_probe(
            probe_id="test_duration_millis",
            module="foo",
            func_qname="bar",
            template="",
            segments=[],
        ),
        frame=sys._getframe(),
        thread=threading.current_thread(),
    )
    signal.do_exit(None, (None, None, None), duration)
    exit_scope = signal.scope

    # Check for globals
    assert "__file__" in exit_scope

    # Check for locals
    assert "duration" in exit_scope

    # Check for the correct duration units
    assert exit_scope["@duration"] == duration / 1e6


# ---------------------------------------------------------------------------
# _eval_duration_ms
# ---------------------------------------------------------------------------


def test_eval_condition_sets_eval_duration_ms():
    """_eval_duration_ms is populated after a successful condition evaluation."""
    probe = create_snapshot_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        condition=DDExpression(dsl="True", callable=dd_compile(True)),
    )
    signal = _make_signal(probe)
    result = signal._eval_condition({})
    assert result is True
    assert signal._eval_duration_ms is not None
    assert signal._eval_duration_ms >= 0.0


def test_eval_condition_sets_eval_duration_ms_on_error():
    """_eval_duration_ms is still set when the condition raises."""
    probe = create_snapshot_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        condition=DDExpression(dsl="missing", callable=dd_compile({"ref": "missing"})),
    )
    signal = _make_signal(probe)
    result = signal._eval_condition({})
    assert result is False
    assert signal._eval_duration_ms is not None
    assert signal._eval_duration_ms >= 0.0


# ---------------------------------------------------------------------------
# Evaluation timeout recorded as error
# ---------------------------------------------------------------------------


def test_eval_condition_timeout_records_error():
    """When evaluation exceeds the budget, an EvaluationError is appended."""
    probe = create_snapshot_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        condition=DDExpression(dsl="True", callable=dd_compile(True)),
    )
    signal = _make_signal(probe)

    with mock.patch("ddtrace.debugging._signal.model.di_config") as cfg:
        cfg.evaluation_timeout_ms = -1  # any positive elapsed time exceeds budget
        result = signal._eval_condition({})

    # Condition would have returned True but the timeout causes the signal to be dropped
    assert result is False
    assert signal.state in {SignalState.COND_ERROR, SignalState.SKIP_COND_ERROR}
    timeout_errors = [e for e in signal.errors if "exceeded budget" in e.message]
    assert timeout_errors, "Expected a timeout EvaluationError"


# ---------------------------------------------------------------------------
# Probe-entry skip when throttled
# ---------------------------------------------------------------------------


def test_probe_entry_skip_when_error_throttled():
    """When _error_throttled_until is in the future, evaluation is skipped entirely."""
    probe = create_snapshot_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        condition=DDExpression(dsl="x", callable=dd_compile({"ref": "x"})),
    )
    probe._error_throttled_until = monotonic() + 3600.0  # throttled for an hour

    eval_called = []
    original = probe.condition.callable

    def tracking_callable(scope):
        eval_called.append(True)
        return original(scope)

    signal = _make_signal(probe)
    with mock.patch.object(probe.condition, "callable", tracking_callable):
        result = signal._eval_condition({"x": True})

    assert result is False
    assert signal.state is SignalState.SKIP_COND_ERROR
    assert signal._eval_duration_ms is None, "_eval_duration_ms should not be set on probe-entry skip"
    assert not eval_called, "condition.callable should not be invoked when throttled"


def test_probe_entry_skip_not_triggered_when_throttle_expired():
    """When _error_throttled_until is in the past, evaluation proceeds normally."""
    probe = create_snapshot_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        condition=DDExpression(dsl="True", callable=dd_compile(True)),
    )
    probe._error_throttled_until = monotonic() - 1.0  # expired

    signal = _make_signal(probe)
    result = signal._eval_condition({})

    assert result is True
    assert signal.state is SignalState.NONE


def test_repeated_eval_errors_set_throttle():
    """Once the error rate limiter fires, _error_throttled_until is set on the probe."""
    probe = create_snapshot_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        condition=DDExpression(dsl="missing", callable=dd_compile({"ref": "missing"})),
    )

    # First error: within budget → COND_ERROR, no throttle
    s1 = _make_signal(probe)
    s1._eval_condition({})
    assert s1.state is SignalState.COND_ERROR
    assert probe._error_throttled_until == 0.0

    # Second error: budget exhausted → SKIP_COND_ERROR + throttle set
    s2 = _make_signal(probe)
    s2._eval_condition({})
    assert s2.state is SignalState.SKIP_COND_ERROR
    assert probe._error_throttled_until > monotonic()


# ---------------------------------------------------------------------------
# Probe event budget
# ---------------------------------------------------------------------------


def test_spent_budget_skips_the_condition():
    probe = create_log_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        template="",
        segments=[],
        condition=DDExpression(dsl="True", callable=dd_compile(True)),
        budget_spec=BudgetSpec(1, BudgetUnit.TOTAL),
        rate=float("inf"),
    )
    assert probe.budget is not None

    signal = _make_signal(probe)
    signal.do_line()
    assert signal.state is SignalState.DONE

    # Once spent, the budget turns firings away before their condition.
    signal = _make_signal(probe)
    with mock.patch.object(probe.condition, "callable", side_effect=AssertionError("condition evaluated")):
        signal.do_line()
    assert signal.state is SignalState.SKIP_PROBE_BUDGET


def test_condition_errors_are_charged_to_the_budget():
    def condition(scope):
        raise DDExpressionEvaluationError("x", ValueError("boom"))

    probe = create_log_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        template="",
        segments=[],
        condition=DDExpression(dsl="x", callable=condition),
        condition_error_rate=float("inf"),
        budget_spec=BudgetSpec(1, BudgetUnit.TOTAL),
        rate=float("inf"),
    )

    # The error is emitted, as an event of the probe.
    signal = _make_signal(probe)
    signal.do_line()
    assert signal.state is SignalState.COND_ERROR

    # And so it spent the budget.
    signal = _make_signal(probe)
    signal.do_line()
    assert signal.state is SignalState.SKIP_PROBE_BUDGET


def test_condition_errors_in_a_session_are_capped_by_the_session_budget():
    def condition(scope):
        raise DDExpressionEvaluationError("x", ValueError("boom"))

    probe = create_log_line_probe(
        probe_id="test",
        source_file="test.py",
        line=1,
        template="",
        segments=[],
        condition=DDExpression(dsl="x", callable=condition),
        condition_error_rate=float("inf"),
        budget_spec=BudgetSpec(1000, BudgetUnit.TOTAL),
        rate=float("inf"),
        tags={"session_id": "session"},
    )
    session = Session("session", 1)
    for _ in range(probe.__session_budget__):
        session.count_probe(probe.probe_id)

    signal = _make_signal(probe)
    with mock.patch.object(Session, "lookup", return_value=session):
        signal._eval_condition({})

    # Over the session budget, the error is not emitted, nor charged to the
    # probe budget.
    assert signal.state is SignalState.SKIP_SESSION_BUDGET
    assert all(probe.budget.try_acquire() for _ in range(1000))


def test_exit_probe_records_the_version_it_fires_at():
    probe = create_log_function_probe(
        probe_id="test",
        module="tests.submod.stuff",
        func_qname="foo",
        evaluate_at=ProbeEvalTiming.EXIT,
        template="",
        segments=[],
        rate=float("inf"),
    )
    signal = _make_signal(probe)
    assert signal.probe_version == 0

    # Updated in place while the function runs.
    probe.version = 1
    signal.do_exit(None, (None, None, None), 0)

    assert signal.probe_version == 1
