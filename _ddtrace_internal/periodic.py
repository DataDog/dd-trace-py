"""Extracted from dd-trace-py (``ddtrace/internal/periodic.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from time import monotonic
import typing

from _ddtrace_internal import forksafe
from _ddtrace_internal import service
from _ddtrace_internal.threads import PeriodicThread
from _ddtrace_native._threads import PERIODIC_STOP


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

    @property
    def interval(self) -> float:
        return self._interval

    @interval.setter
    def interval(self, value: float) -> None:
        self._interval = value
        # Update the interval of the PeriodicThread based on ours
        if self._worker:
            self._worker.interval = value

    def _start_service(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        """Start the periodic service."""
        self._worker = PeriodicThread(
            self.interval,
            target=self.periodic,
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
