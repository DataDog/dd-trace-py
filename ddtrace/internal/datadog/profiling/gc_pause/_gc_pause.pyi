"""Type stubs for the native `_gc_pause` C extension module."""

from typing import Any
from typing import Optional
from typing import final

from _typeshed import structseq

# (generation, pause_ns, end_monotonic_ns, thread_id, native_thread_id)
_Event = tuple[int, int, int, int, int]

@final
class Window(
    structseq[Any],
    tuple[tuple[int, int, int], tuple[int, int, int], tuple[_Event, ...], int, int, int],
):
    """The garbage collection pauses since the previous drain()."""

    @property
    def pause_count(self) -> tuple[int, int, int]:
        """Pauses below the event threshold or past the event cap, per generation."""
        ...
    @property
    def pause_total_ns(self) -> tuple[int, int, int]: ...
    @property
    def events(self) -> tuple[_Event, ...]:
        """The pauses at or above the event threshold, which are not in the totals."""
        ...
    @property
    def dropped_pauses(self) -> int:
        """Pauses at or above the threshold that missed the event cap, also in pause_count."""
        ...
    @property
    def dropped_pause_ns(self) -> int: ...
    @property
    def skipped(self) -> int:
        """Stops lost to lock contention or without a start, in no total."""
        ...

def start(threshold_ns: Optional[int]) -> None:
    """Install the callback once and begin an empty window.

    Pauses of at least threshold_ns become events, and None keeps no events. A bad threshold
    raises TypeError or ValueError and changes nothing; any later failure raises and leaves the
    tracker stopped. Main interpreter only, and never at the same time as stop().
    """
    ...

def stop() -> None:
    """Stop recording and leave the callback registered but inert.

    Does nothing when the tracker is already stopped. The window stays for a last drain().
    Leaving the callback in place avoids shifting gc.callbacks while CPython walks it by
    index; the next start() reuses the same entry.
    """
    ...

def drain() -> Optional[Window]:
    """Return the pauses since the last drain, and begin a new window.

    Returns None while another drain() runs, and that data waits for the next call. When
    building the result fails, raises and discards the window.
    """
    ...

def reset_after_fork() -> None:
    """In a fork child: release both locks, drop in-flight starts and clear both windows.

    Keeps the callback, which the child's gc.callbacks still holds, and the threshold.
    """
    ...

def _state() -> dict[str, int]:
    """The tracker's flags and current window, for tests and debug logs.

    threshold_ns is -1 when no pause becomes an event.
    """
    ...
