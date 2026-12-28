from typing import Optional
from typing import Sequence

from ddtrace.appsec._iast._report_types import Source
from ddtrace.appsec._iast._report_types import SourceOrigin
from ddtrace.internal.settings.asm import config as asm_config


class _SourceIndex:
    """O(1) canonical source lookup preferring exact (origin, name, value) matches.

    Falls back to (origin, name) only when either the canonical or incoming source
    has a cleared value (None).
    """

    __slots__ = ("_sources", "_by_exact", "_by_origin_name")

    def __init__(self, sources: Sequence[Source]) -> None:
        self._sources = sources
        by_exact: dict[tuple[SourceOrigin, str, Optional[str]], int] = {}
        by_origin_name: dict[tuple[SourceOrigin, str], int] = {}
        for idx, src in enumerate(sources):
            by_exact.setdefault((src.origin, src.name, src.value), idx)
            by_origin_name.setdefault((src.origin, src.name), idx)
        self._by_exact = by_exact
        self._by_origin_name = by_origin_name

    def find(self, source: Source) -> int:
        idx = self._by_exact.get((source.origin, source.name, source.value), -1)
        if idx != -1:
            return idx
        candidate = self._by_origin_name.get((source.origin, source.name), -1)
        if candidate != -1 and (source.value is None or self._sources[candidate].value is None):
            return candidate
        return -1


def _is_iast_debug_enabled() -> bool:
    enabled: bool = asm_config._iast_debug
    return enabled


def _is_iast_propagation_debug_enabled() -> bool:
    enabled: bool = asm_config._iast_propagation_debug
    return enabled
