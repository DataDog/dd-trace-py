from typing import Any
from typing import Callable
from typing import Generic
from typing import Optional
from typing import TypeVar
import weakref

from ddtrace.internal import forksafe
from ddtrace.internal.native._native import SpanData


_V = TypeVar("_V")
_R = TypeVar("_R")

DEFAULT_MAX_PENDING_SPANS = 4096


class WeakSpanMap(Generic[_V]):
    """Thread-safe, fork-safe, bounded weak map keyed by span identity.

    Entries are keyed by id(span) with a weak reference back to the span so the
    map never keeps spans alive and never invokes __hash__ or __eq__. Mutations
    and weakref finalizer removals acquire an unpatched fork-safe RLock so
    concurrent threads and re-entrant GC callbacks cannot race or deadlock;
    read() and pop() fast-path out without taking the lock when the span's id
    is absent from the map.
    """

    __slots__ = ("_data", "_lock", "_max_entries", "__weakref__")

    def __init__(self, max_entries: int = DEFAULT_MAX_PENDING_SPANS) -> None:
        self._data: dict[int, tuple[weakref.ref[SpanData], _V]] = {}
        self._lock = forksafe.RLock()
        self._max_entries = max_entries
        _instances.add(self)

    def _make_remove(self, key_id: int) -> Callable[[weakref.ref[SpanData]], None]:
        self_ref = weakref.ref(self)

        def _remove(ref: weakref.ref[SpanData]) -> None:
            instance = self_ref()
            if instance is None:
                return
            with instance._lock:
                item = instance._data.get(key_id)
                if item is not None and item[0] is ref:
                    instance._data.pop(key_id, None)

        return _remove

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def is_full_for(self, span: SpanData) -> bool:
        """Return True if the map is at capacity and span has no existing entry."""
        key_id = id(span)
        with self._lock:
            if len(self._data) < self._max_entries:
                return False
            item = self._data.get(key_id)
            return not (item is not None and item[0]() is span)

    def read(self, span: SpanData, fn: Callable[[Optional[_V]], _R]) -> _R:
        """Run fn(current_value), locking when span has an entry in the map."""
        if not self._data:
            return fn(None)
        key_id = id(span)
        if key_id not in self._data:
            return fn(None)
        with self._lock:
            item = self._data.get(key_id)
            value = item[1] if item is not None and item[0]() is span else None
            return fn(value)

    def mutate(
        self,
        span: SpanData,
        factory: Callable[[], _V],
        fn: Callable[[_V], _R],
    ) -> Optional[_R]:
        """Run fn(value) under the lock, creating value via factory if absent.

        Returns None without calling factory or fn if the map is at max_entries
        for a new span or if span does not support weak references.
        """
        key_id = id(span)
        with self._lock:
            item = self._data.get(key_id)
            if item is not None and item[0]() is span:
                return fn(item[1])
            if item is not None:
                # Stale slot whose span was collected before its callback ran.
                self._data.pop(key_id, None)
            if len(self._data) >= self._max_entries:
                return None
            try:
                ref = weakref.ref(span, self._make_remove(key_id))
            except TypeError:
                return None
            value = factory()
            result = fn(value)
            self._data[key_id] = (ref, value)
            return result

    def pop(self, span: SpanData) -> Optional[_V]:
        if not self._data:
            return None
        key_id = id(span)
        if key_id not in self._data:
            return None
        with self._lock:
            item = self._data.get(key_id)
            if item is not None and item[0]() is span:
                self._data.pop(key_id, None)
                return item[1]
            return None

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_instances: "weakref.WeakSet[WeakSpanMap[Any]]" = weakref.WeakSet()


def _clear_all_in_child() -> None:
    for instance in list(_instances):
        instance._data = {}


forksafe.register(_clear_all_in_child)
