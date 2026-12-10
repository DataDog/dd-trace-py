from collections import deque
import random
import threading

import pytest

from ddtrace.debugging import _budget
from ddtrace.debugging._budget import _WINDOW_NS
from ddtrace.debugging._budget import DEFAULT_LIMIT
from ddtrace.debugging._budget import DEFAULT_UNIT
from ddtrace.debugging._budget import MAX_SLOTS
from ddtrace.debugging._budget import BudgetSpec
from ddtrace.debugging._budget import BudgetUnit
from ddtrace.debugging._budget import TotalBudget
from ddtrace.debugging._budget import WindowedBudget


HOUR = _WINDOW_NS[BudgetUnit.HOUR]
MS = 1_000_000


class FakeClock:
    def __init__(self) -> None:
        self.now = 0

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """Drive the time of every budget by hand."""
    clock = FakeClock()
    monkeypatch.setattr(_budget, "_monotonic_ns", clock)
    return clock


def _unused(budget):
    """The most events of the limit that a windowed budget may leave unused."""
    return budget._stride - 1


@pytest.mark.parametrize(
    "data,expected",
    [
        (None, (DEFAULT_LIMIT, DEFAULT_UNIT)),
        ({}, (DEFAULT_LIMIT, DEFAULT_UNIT)),
        ({"limit": 500}, (500, DEFAULT_UNIT)),
        ({"unit": "DAY"}, (DEFAULT_LIMIT, BudgetUnit.DAY)),
        ({"limit": 100, "unit": "TOTAL"}, (100, BudgetUnit.TOTAL)),
        ({"limit": 1, "unit": " hour "}, (1, BudgetUnit.HOUR)),
        ({"limit": None, "unit": None}, (DEFAULT_LIMIT, DEFAULT_UNIT)),
        ({"limit": None}, (DEFAULT_LIMIT, DEFAULT_UNIT)),
        ({"unit": None}, (DEFAULT_LIMIT, DEFAULT_UNIT)),
    ],
)
def test_budget_spec_parse(data, expected):
    assert BudgetSpec.parse(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        {"limit": 0},
        {"limit": -1},
        {"limit": True},
        {"limit": 1.5},
        {"limit": 10.0},
        {"limit": "10"},
        {"unit": "WEEK"},
        {"unit": ""},
        {"unit": 1},
        [],
        "10000/h",
    ],
)
def test_budget_spec_parse_invalid(data):
    with pytest.raises(ValueError):
        BudgetSpec.parse(data)


def test_windowed_budget_sizing():
    for limit in [*range(1, 2049), 10_000, 65_535, 65_536, 100_000, 10**7, 10**9]:
        budget = WindowedBudget(limit, BudgetUnit.HOUR)

        # The ring is bounded whatever the limit, and so is the unused budget.
        assert budget._slots <= MAX_SLOTS, limit
        assert _unused(budget) * MAX_SLOTS < limit, limit
        # The live checkpoints always fit the ring.
        assert limit // budget._stride <= budget._slots, limit

        if limit <= MAX_SLOTS:
            assert _unused(budget) == 0, limit


def test_total_budget():
    budget = TotalBudget(3)

    assert [budget.try_acquire() for _ in range(5)] == [True, True, True, False, False]
    assert not budget.has_capacity()


def test_total_budget_is_exhausted_by_its_last_event():
    budget = TotalBudget(2)

    assert budget.try_acquire()
    assert budget.has_capacity()

    # The check turns away the firing after the last event, before it does any
    # work.
    assert budget.try_acquire()
    assert not budget.has_capacity()
    assert not budget.try_acquire()


@pytest.mark.parametrize("unit", list(BudgetUnit))
def test_budget_concurrent_acquire(clock, unit):
    limit, n_threads, attempts = 1000, 8, 500
    budget = BudgetSpec(limit, unit).create()
    admitted = []
    barrier = threading.Barrier(n_threads)

    def target():
        barrier.wait()
        admitted.append(sum(budget.try_acquire() for _ in range(attempts)))

    threads = [threading.Thread(target=target) for _ in range(n_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Nothing leaves the window while the clock stands still.
    assert sum(admitted) == limit


def _simulate(clock, limit, steps, n_events, seed):
    """Drive a windowed budget against an exact sliding window.

    Return the budget and the largest number of events of the limit that were
    left unused when the budget denied one.
    """
    rng = random.Random(seed)
    budget = WindowedBudget(limit, BudgetUnit.HOUR)
    window: deque[int] = deque()
    max_unused = 0

    for _ in range(n_events):
        clock.now += rng.choice(steps)
        while window and clock.now - window[0] >= HOUR:
            window.popleft()

        hint = budget.has_capacity()
        if budget.try_acquire():
            # The check never turns away a firing that would be admitted.
            assert hint
            window.append(clock.now)
            assert len(window) <= limit
        else:
            max_unused = max(max_unused, limit - len(window))

    return budget, max_unused


@pytest.mark.parametrize("limit", [1, 2, 5, 100, 255, 256, 257, 1000, 3000, 10_000])
@pytest.mark.parametrize(
    "steps",
    [
        # bursts and gaps
        [0, 0, 1, 10 * MS, 1_000 * MS, 60_000 * MS, 600_000 * MS],
        # steady, saturating traffic
        [HOUR // 2000],
    ],
)
@pytest.mark.parametrize("seed", range(3))
def test_windowed_budget_against_sliding_window(clock, limit, steps, seed):
    budget, max_unused = _simulate(clock, limit, steps, min(20 * limit, 50_000), seed)

    # Never more than the limit in any window, and never more than a stride
    # less one of it unused.
    assert max_unused <= _unused(budget)


def test_windowed_budget_unused_bound_is_tight(clock):
    # Steady traffic leaves exactly a stride less one unused at some point.
    budget, max_unused = _simulate(clock, 1000, [HOUR // 2000], 20_000, 0)
    assert _unused(budget) > 0
    assert max_unused == _unused(budget)


def test_windowed_budget_retry(clock):
    budget = WindowedBudget(3, BudgetUnit.HOUR)

    for clock.now in (0, 10, 20):
        assert budget.try_acquire()

    clock.now = 30
    assert not budget.try_acquire()
    assert not budget.has_capacity()

    # Capacity comes back when the oldest event leaves the window, one event
    # at a time.
    clock.now = HOUR - 1
    assert not budget.has_capacity()
    assert not budget.try_acquire()

    clock.now = HOUR
    assert budget.has_capacity()
    assert budget.try_acquire()
    assert not budget.try_acquire()

    clock.now = HOUR + 10
    assert budget.try_acquire()
    assert not budget.try_acquire()


def test_windowed_budget_is_exhausted_by_its_last_event(clock):
    budget = WindowedBudget(2, BudgetUnit.HOUR)

    assert budget.try_acquire()
    assert budget.has_capacity()

    # The check turns away the firing after the last event, before it does any
    # work, and lets firings through again once the window gives capacity back,
    # without a call to try_acquire in between.
    clock.now = 1
    assert budget.try_acquire()
    assert not budget.has_capacity()

    clock.now = HOUR
    assert budget.has_capacity()


def test_windowed_budget_idle_reset(clock):
    budget = WindowedBudget(1000, BudgetUnit.DAY)

    while budget.try_acquire():
        clock.now += 1

    clock.now += _WINDOW_NS[BudgetUnit.DAY]
    assert all(budget.try_acquire() for _ in range(1000))
    assert not budget.try_acquire()


def test_windowed_budget_ring_is_lazy(clock):
    budget = WindowedBudget(10_000, BudgetUnit.HOUR)
    stride = budget._stride
    assert stride > 1

    for _ in range(stride - 1):
        assert budget.try_acquire()
    assert budget._ring is None

    assert budget.try_acquire()
    assert budget._ring is not None
    assert len(budget._ring) == budget._slots


@pytest.mark.subprocess(err=None)
def test_budget_fork():
    import os

    import ddtrace.auto  # noqa: F401
    from ddtrace.debugging import DynamicInstrumentation
    from ddtrace.debugging._budget import BudgetSpec
    from ddtrace.debugging._budget import BudgetUnit
    from tests.debugging.utils import create_snapshot_line_probe

    DynamicInstrumentation.enable()
    assert DynamicInstrumentation._instance is not None
    registry = DynamicInstrumentation._instance._probe_registry

    probe = create_snapshot_line_probe(
        probe_id="budget-fork",
        source_file="tests/submod/stuff.py",
        line=36,
        budget_spec=BudgetSpec(1, BudgetUnit.TOTAL),
    )
    registry.register(probe)
    assert probe.budget.try_acquire()
    assert not probe.budget.try_acquire()
    registry.set_budget_exceeded(probe, probe.version)

    pid = os.fork()
    if pid == 0:
        # The product restart gives the child, a new SDK instance, a full budget.
        entry = registry[probe.probe_id]
        ok = not entry.budget_exceeded and probe.budget.try_acquire() and not probe.budget.try_acquire()
        os._exit(0 if ok else 1)

    _, status = os.waitpid(pid, 0)
    assert os.WEXITSTATUS(status) == 0

    # The parent keeps its own state.
    assert registry[probe.probe_id].budget_exceeded
    assert not probe.budget.try_acquire()

    DynamicInstrumentation.disable()


def test_windowed_budget_is_exact_to_the_nanosecond(clock):
    budget = WindowedBudget(1, BudgetUnit.HOUR)

    assert budget.try_acquire()

    clock.now = HOUR - 1
    assert not budget.has_capacity()
    assert not budget.try_acquire()

    clock.now = HOUR
    assert budget.try_acquire()
