"""Per-probe event budgets.

A budget caps the number of events a log probe emits over a time unit: a rolling
hour, a rolling day, or the whole lifetime of the probe in the process.
try_acquire atomically consumes one event of it. has_capacity is a cheap check
that consumes nothing.

Rolling windows keep only the timestamp of every k-th admitted event (a
checkpoint) in a ring. Once the m-th checkpoint has left the window, so have all
the k*m events up to it, so emitted - k*expired is an upper bound of the true
number of events in the window, and over-counts by at most k - 1. Admitting an
event only while that bound is below the limit means that the true count never
exceeds the limit in any window, and that at most k - 1 events of the limit can
go unused. With a ring of at most MAX_SLOTS checkpoints, k is the limit over
MAX_SLOTS rounded up, so less than 1 / MAX_SLOTS of the limit can go unused,
whatever the limit, and the count is exact for limits up to MAX_SLOTS.
"""

from array import array
from enum import Enum
from time import monotonic_ns as _monotonic_ns
import typing as t

from ddtrace.internal.threads import RLock


DEFAULT_LIMIT = 10_000

# The largest number of checkpoints a rolling window keeps, which bounds both
# its memory and the fraction of its limit that may go unused.
MAX_SLOTS = 256


class BudgetUnit(str, Enum):
    HOUR = "HOUR"
    DAY = "DAY"
    TOTAL = "TOTAL"


DEFAULT_UNIT = BudgetUnit.HOUR


# Nanoseconds, the resolution of the clock, so that nothing leaves a window
# before it really has.
_WINDOW_NS = {
    BudgetUnit.HOUR: 3_600 * 10**9,
    BudgetUnit.DAY: 86_400 * 10**9,
}


class ProbeBudget:
    """Base class of the budget of a single probe. Subclasses provide the counting."""

    def __init__(self, limit: int, unit: BudgetUnit) -> None:
        if limit <= 0:
            raise ValueError(f"budget limit must be greater than 0 but was {limit}")

        self.limit = limit
        self.unit = unit
        # Reentrant because probes fire on application threads, where a GC
        # finalizer or a signal handler can run instrumented code, and so charge
        # the same budget, while the thread holds the lock.
        self._lock = RLock()

    def try_acquire(self) -> bool:
        """Atomically consume one event of the budget.

        Returns whether the event may be sent.
        """
        with self._lock:
            return self._acquire_locked()

    def _acquire_locked(self) -> bool:
        """Consume one event of the budget, if it has room. Must hold the lock."""
        raise NotImplementedError

    def has_capacity(self) -> bool:
        """Cheap check that consumes nothing.

        False means that the budget is exhausted. True is only a hint: the
        decision that counts is try_acquire.
        """
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"{type(self).__name__}(limit={self.limit}, unit={self.unit.value})"


class TotalBudget(ProbeBudget):
    """A budget over the whole lifetime of the probe in the process."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit, BudgetUnit.TOTAL)

        self._count = 0

    def _acquire_locked(self) -> bool:
        if self._count >= self.limit:
            return False
        self._count += 1
        return True

    def has_capacity(self) -> bool:
        # Read without the lock: a stale count is only a wrong hint.
        return self._count < self.limit


class WindowedBudget(ProbeBudget):
    """A budget over a rolling window, counted with checkpoints."""

    def __init__(self, limit: int, unit: BudgetUnit) -> None:
        self._window_ns = _WINDOW_NS[unit]

        # The smallest stride for at most MAX_SLOTS checkpoints, and the ring
        # that it needs. The live checkpoints are never more than
        # limit // stride <= slots, so they always fit the ring.
        self._stride = -(-limit // MAX_SLOTS)
        self._slots = -(-limit // self._stride)

        super().__init__(limit, unit)

        # Allocated with the first checkpoint, so that a probe that never
        # emits a stride of events costs nothing.
        self._ring: t.Optional[array[int]] = None
        self._emitted = 0  # events admitted since the last reset
        self._expired = 0  # checkpoints known to have left the window
        self._last_seen: t.Optional[int] = None

    def _expire(self, now: int) -> None:
        """Move past every checkpoint that has left the window. Amortized O(1)."""
        ring = self._ring
        if ring is None:
            return

        checkpoints = self._emitted // self._stride
        window_ns = self._window_ns
        slots = self._slots
        while self._expired < checkpoints and now - ring[(self._expired + 1) % slots] >= window_ns:
            self._expired += 1

    def _acquire_locked(self) -> bool:
        # Read under the lock, so that checkpoints are recorded in order, and
        # none with a time from before its event was admitted, which would let
        # it leave the window too early.
        now = _monotonic_ns()

        # Every admitted event has left the window if there was no hit for a
        # whole window, so start afresh rather than expiring them one by one.
        if self._last_seen is not None and now - self._last_seen >= self._window_ns:
            self._ring = None
            self._emitted = self._expired = 0
        self._last_seen = now

        self._expire(now)

        if self._emitted - self._stride * self._expired >= self.limit:
            return False

        self._emitted += 1
        if self._emitted % self._stride == 0:
            if (ring := self._ring) is None:
                ring = self._ring = array("q", bytes(8 * self._slots))
            ring[(self._emitted // self._stride) % self._slots] = now
        return True

    def has_capacity(self) -> bool:
        # Read without the lock, and without expiring anything. A stale read may
        # only let a firing through to try_acquire, which decides under the
        # lock, so any change while reading lets it through.
        ring, expired, emitted = self._ring, self._expired, self._emitted
        if ring is None or emitted - self._stride * expired < self.limit:
            return True

        # The count is at least the limit, which is at least a stride, so the
        # oldest checkpoint not known to have expired exists. Capacity comes
        # back when it leaves the window.
        oldest = ring[(expired + 1) % self._slots]
        if self._ring is not ring or self._expired != expired or self._emitted != emitted:
            return True
        return _monotonic_ns() - oldest >= self._window_ns


class BudgetSpec(t.NamedTuple):
    """The budget of a probe as defined: the most events it may emit per unit."""

    limit: int
    unit: BudgetUnit

    @classmethod
    def parse(cls, data: t.Optional[t.Any]) -> "BudgetSpec":
        """Parse the budget object of a log probe definition.

        Each attribute falls back to its default independently when it is
        missing or null, and so does a missing or null budget object. Raises
        ValueError if the limit is not an integer greater than 0, or the unit is
        not one of the supported values, in which case the probe must not be
        installed.
        """
        if data is None:
            return DEFAULT_BUDGET

        if not isinstance(data, dict):
            raise ValueError(f"budget must be an object but was {data!r}")

        if (limit := data.get("limit")) is None:
            limit = DEFAULT_LIMIT
        # A bool is an int in Python, but not an integer in JSON.
        if type(limit) is not int or limit <= 0:
            raise ValueError(f"budget.limit must be an integer greater than 0 but was {limit!r}")

        if (unit := data.get("unit")) is None:
            unit = DEFAULT_UNIT.value
        try:
            if not isinstance(unit, str):
                raise ValueError
            parsed_unit = BudgetUnit(unit.strip().upper())
        except ValueError:
            units = ", ".join(_.value for _ in BudgetUnit)
            raise ValueError(f"budget.unit must be one of {units} but was {unit!r}") from None

        return cls(limit, parsed_unit)

    def create(self) -> ProbeBudget:
        """Create a budget as defined by this spec."""
        if self.unit is BudgetUnit.TOTAL:
            return TotalBudget(self.limit)
        return WindowedBudget(self.limit, self.unit)


DEFAULT_BUDGET = BudgetSpec(DEFAULT_LIMIT, DEFAULT_UNIT)
