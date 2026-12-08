import os
import time as _time
from time import monotonic
import typing

from ddtrace.internal import forksafe
from ddtrace.internal import service
from ddtrace.internal.native._threads import PERIODIC_STOP
from ddtrace.internal.threads import PeriodicThread


_HAS_THREAD_TIME_NS = hasattr(_time, "thread_time_ns")


def _get_thread_time_ns() -> int:
    if _HAS_THREAD_TIME_NS:
        return _time.thread_time_ns()
    return _time.monotonic_ns()


# Bounded, low-cardinality component tags for PeriodicService self-accounting.
# Unrecognized subclasses always map to "other" so metric cardinality stays bounded.
KNOWN_COMPONENTS: frozenset[str] = frozenset(
    {
        "trace_writer",
        "telemetry_writer",
        "stats_writer",
        "runtime_metrics",
        "remote_config",
        "profiler_scheduler",
        "datastreams",
        "llmobs_writer",
        "debugger_uploader",
        "feature_flags",
        "other",
    }
)

_MODULE_PREFIX_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("ddtrace.internal.writer", "trace_writer"),
    ("ddtrace.internal.telemetry", "telemetry_writer"),
    ("ddtrace.internal.stats", "stats_writer"),
    ("ddtrace.internal.runtime", "runtime_metrics"),
    ("ddtrace.internal.remoteconfig", "remote_config"),
    ("ddtrace.profiling", "profiler_scheduler"),
    ("ddtrace.internal.datastreams", "datastreams"),
    ("ddtrace.llmobs", "llmobs_writer"),
    ("ddtrace.debugging", "debugger_uploader"),
    ("ddtrace.internal.openfeature", "feature_flags"),
)


def resolve_component_tag(service_cls: type) -> str:
    """Map a PeriodicService subclass to a bounded, low-cardinality component tag."""
    explicit = getattr(service_cls, "_telemetry_component", None)
    if isinstance(explicit, str) and explicit in KNOWN_COMPONENTS:
        return explicit

    module = getattr(service_cls, "__module__", "") or ""
    for prefix, component in _MODULE_PREFIX_COMPONENTS:
        if module == prefix or module.startswith(prefix + "."):
            return component

    return "other"


# Per-component accumulated accounting: component -> [cpu_time_ns, wall_time_ns, tick_count].
_bg_accounting_lock = forksafe.Lock()
_bg_counters: dict[str, list[int]] = {}
_last_process_time_ns: int = _time.process_time_ns()
_accounting_pid: int = os.getpid()


@forksafe.register
def _reset_after_fork() -> None:
    """Clear inherited parent background counters and reset process CPU baseline in child."""
    global _last_process_time_ns, _accounting_pid
    with _bg_accounting_lock:
        _bg_counters.clear()
        _last_process_time_ns = _time.process_time_ns()
        _accounting_pid = os.getpid()


def _record_background_tick(component: str, cpu_ns: int, wall_ns: int) -> None:
    global _last_process_time_ns, _accounting_pid
    if cpu_ns < 0:
        cpu_ns = 0
    if wall_ns < 0:
        wall_ns = 0
    pid = os.getpid()
    with _bg_accounting_lock:
        if pid != _accounting_pid:
            _bg_counters.clear()
            _last_process_time_ns = _time.process_time_ns()
            _accounting_pid = pid
        entry = _bg_counters.get(component)
        if entry is None:
            _bg_counters[component] = [cpu_ns, wall_ns, 1]
        else:
            entry[0] += cpu_ns
            entry[1] += wall_ns
            entry[2] += 1


def drain_background_accounting() -> tuple[dict[str, tuple[int, int, int]], typing.Optional[float]]:
    """Drain and reset accumulated per-component background counters.

    Returns (counters, cpu_pct) where counters maps component tag to
    (cpu_time_ns, wall_time_ns, tick_count), and cpu_pct is
    total_bg_cpu_ns / delta_process_cpu_ns * 100.0 clamped to [0.0, 100.0],
    or None if no ticks occurred, delta_process_cpu_ns <= 0, or a fork occurred.
    """
    global _last_process_time_ns, _accounting_pid
    pid = os.getpid()
    with _bg_accounting_lock:
        now_process_ns = _time.process_time_ns()
        if pid != _accounting_pid:
            _bg_counters.clear()
            _last_process_time_ns = now_process_ns
            _accounting_pid = pid
            return {}, None

        delta_process_ns = now_process_ns - _last_process_time_ns
        _last_process_time_ns = now_process_ns

        if not _bg_counters:
            return {}, None

        snapshot = {comp: (vals[0], vals[1], vals[2]) for comp, vals in _bg_counters.items()}
        _bg_counters.clear()

    if delta_process_ns <= 0:
        return snapshot, None

    total_bg_cpu_ns = sum(vals[0] for vals in snapshot.values())
    cpu_pct = (total_bg_cpu_ns / delta_process_ns) * 100.0
    if cpu_pct < 0.0:
        cpu_pct = 0.0
    elif cpu_pct > 100.0:
        cpu_pct = 100.0
    return snapshot, cpu_pct


class PeriodicService(service.Service):
    """A service that runs periodically.

    It automatically resumes its execution after a fork.
    """

    def __init__(self, interval: float = 0.0, no_wait_at_start: bool = False, autorestart: bool = True) -> None:
        super().__init__()
        self._interval = interval
        self._worker: typing.Optional[PeriodicThread] = None
        self._no_wait_at_start = no_wait_at_start
        self._autorestart = autorestart
        self._component_tag: str = resolve_component_tag(type(self))

    @property
    def interval(self) -> float:
        return self._interval

    @interval.setter
    def interval(self, value: float) -> None:
        self._interval = value
        # Update the interval of the PeriodicThread based on ours
        if self._worker:
            self._worker.interval = value

    def _run_periodic(self) -> typing.Any:
        t0_cpu = _get_thread_time_ns()
        t0_wall = _time.monotonic_ns()
        try:
            return self.periodic()
        finally:
            _record_background_tick(
                self._component_tag,
                _get_thread_time_ns() - t0_cpu,
                _time.monotonic_ns() - t0_wall,
            )

    def _start_service(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        """Start the periodic service."""
        self._component_tag = resolve_component_tag(type(self))
        self._worker = PeriodicThread(
            self.interval,
            target=self._run_periodic,
            name="%s:%s" % (self.__class__.__module__, self.__class__.__name__),
            on_shutdown=self.on_shutdown,
            no_wait_at_start=self._no_wait_at_start,
        )
        self._worker.__autorestart__ = self._autorestart
        self._worker.start()

    def _stop_service(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        """Stop the periodic collector."""
        if self._worker:
            if self._worker.cancel_if_not_started():
                # The worker never started: its start was deferred by a fork and either
                # failed or was just cancelled. There is nothing to stop or join.
                self._worker = None
            else:
                self._worker.shut_down()
        super()._stop_service(*args, **kwargs)  # type: ignore[safe-super]

    def join(
        self,
        timeout: typing.Optional[float] = None,
    ) -> None:
        if self._worker:
            self._worker.join(timeout)

    @staticmethod
    def on_shutdown(*args: typing.Any, **kwargs: typing.Any) -> None:
        pass

    def periodic(self) -> None:
        pass


class AwakeablePeriodicService(PeriodicService):
    """A service that runs periodically but that can also be awakened on demand."""

    def awake(self) -> None:
        """Request a run of periodic() as soon as possible, without waiting for it."""
        if self._worker:
            self._worker.awake()


class ForksafeAwakeablePeriodicService(AwakeablePeriodicService):
    """An awakeable periodic service that auto-resets on fork."""

    def reset(self) -> None:
        """Reset the service on fork.

        Implement this to clear the service state before restarting the thread
        in the child process.
        """
        pass

    def _restart(self) -> None:
        self.reset()

    def _start_service(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super()._start_service(*args, **kwargs)
        forksafe.register(self._restart)

    def _stop_service(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        forksafe.unregister(self._restart)
        super()._stop_service(*args, **kwargs)


class Debouncer(PeriodicService):
    """Calls a target once delay seconds have passed since the last touch().

    Any thread can call touch(), which never waits for the target, so application
    threads can report a change without starting or waiting on a ddtrace thread.
    The deadline is cleared before the target is called, so a touch made while
    the target runs schedules another call: touch after making the change you
    report.

    Once started it runs until the process exits. Without a target it is dormant,
    which lets an owner that goes away, and comes back, switch it off and on.
    """

    def __init__(self, delay: float, target: typing.Optional[typing.Callable[[], None]] = None) -> None:
        # Checking twice per delay calls the target between delay and 1.5 * delay after the last touch.
        super().__init__(interval=delay / 2)
        self._delay = delay
        self._deadline: typing.Optional[float] = None
        # Held only to read or update the deadline, never while the target runs, so that a
        # touch cannot land between checking the deadline and clearing it.
        self._deadline_lock = forksafe.Lock()
        self.target = target

    def touch(self) -> None:
        """Call the target once delay seconds have passed without another touch."""
        with self._deadline_lock:
            self._deadline = monotonic() + self._delay

    def periodic(self) -> None:
        with self._deadline_lock:
            # Read with the deadline, so that the call goes to the target that a replacing owner
            # touched for, not to the one it replaced.
            if (target := self.target) is None:
                return
            if (deadline := self._deadline) is None or monotonic() < deadline:
                return
            self._deadline = None
        target()


class Timer:
    """
    A simple one-shot timer that calls timeout after the specified interval.

    :param interval: The interval in seconds after which to call timeout.

    The timer can be started with start() and stopped with stop(). The timer can
    be reset with reset(), which stops the timer (if running) and starts it
    again.
    """

    def __init__(self, interval: float) -> None:
        self._interval = interval
        # A timer might be started as a response to a signal coming from user
        # code running in an application thread, so we need to make sure that
        # locks are fork-safe.
        self._worker_lock = forksafe.RLock()
        self._set_worker()

    def _set_worker(self) -> None:
        self._worker = PeriodicThread(
            self._interval,
            target=self._periodic,
            name="%s:%s" % (self.__class__.__module__, self.__class__.__name__),
            no_wait_at_start=False,
        )

    def start(self) -> None:
        with self._worker_lock:
            self._worker.start()

    def stop(self) -> None:
        # Capture the worker under the lock so a concurrent reset() cannot
        # swap it under us; call stop() outside the lock since the swap is
        # the only race — stop() itself doesn't block.
        with self._worker_lock:
            worker = self._worker
        worker.stop()

    def timeout(self) -> None:
        raise NotImplementedError()

    def _periodic(self) -> object:
        self.timeout()
        return PERIODIC_STOP

    def reset(self) -> None:
        with self._worker_lock:
            try:
                self.stop()
            except RuntimeError:
                # The current worker may not have an underlying OS thread —
                # e.g. a previous reset() during a fork window had its
                # start() deferred by threads.PeriodicThread.start, leaving
                # this worker un-started. That's fine: we still want to
                # honour the reset request by replacing the worker.
                pass

            self._set_worker()

            self.start()

    def join(self, timeout: typing.Optional[float] = None) -> None:
        # Capture the worker under the lock, then join outside it so a
        # concurrent reset() is not blocked for the duration of the wait.
        with self._worker_lock:
            worker = self._worker
        worker.join(timeout)
