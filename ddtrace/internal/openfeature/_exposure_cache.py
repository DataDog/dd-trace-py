"""Bounded cache shared by the live provider and explicitly owned tracking."""

from collections import OrderedDict
from collections.abc import MutableMapping
from typing import Generic
from typing import Iterator
from typing import TypeVar


K = TypeVar("K")
V = TypeVar("V")


class LRUCache(MutableMapping[K, V], Generic[K, V]):
    def __init__(self, maxsize: int = 128) -> None:
        self._cache: OrderedDict[K, V] = OrderedDict()
        self._maxsize = maxsize

    def __getitem__(self, key: K) -> V:
        self._cache.move_to_end(key)
        return self._cache[key]

    def __setitem__(self, key: K, value: V) -> None:
        if key in self._cache:
            self._cache.move_to_end(key)
        self._cache[key] = value
        if len(self._cache) > self._maxsize:
            self._cache.popitem(last=False)

    def __delitem__(self, key: K) -> None:
        del self._cache[key]

    def __iter__(self) -> Iterator[K]:
        return iter(self._cache)

    def __len__(self) -> int:
        return len(self._cache)

    def clear(self) -> None:
        # MutableMapping.clear() iterates, which fails while an unlocked reader reorders entries.
        self._cache.clear()
