from typing import Hashable
from typing import Sequence

from ddtrace.internal.settings.asm import config as asm_config


_MISSING = object()


def _same_source_key(source: Hashable, candidate: Hashable, source_hash: int) -> bool:
    source_origin = getattr(source, "origin", _MISSING)
    source_name = getattr(source, "name", _MISSING)
    if source_origin is not _MISSING and source_name is not _MISSING:
        return (
            getattr(candidate, "origin", _MISSING) == source_origin
            and getattr(candidate, "name", _MISSING) == source_name
        )
    return hash(candidate) == source_hash


def _get_source_index(sources: Sequence[Hashable], source: Hashable) -> int:
    for i, source_ in enumerate(sources):
        if source_ is source or source_ == source:
            return i
    source_hash = hash(source)
    source_value = getattr(source, "value", _MISSING)
    if source_value is not _MISSING:
        for i, source_ in enumerate(sources):
            if _same_source_key(source, source_, source_hash) and getattr(source_, "value", _MISSING) == source_value:
                return i
    for i, source_ in enumerate(sources):
        if _same_source_key(source, source_, source_hash) and (
            source_value is _MISSING or source_value is None or getattr(source_, "value", _MISSING) is None
        ):
            return i
    return -1


def _is_iast_debug_enabled() -> bool:
    enabled: bool = asm_config._iast_debug
    return enabled


def _is_iast_propagation_debug_enabled() -> bool:
    enabled: bool = asm_config._iast_propagation_debug
    return enabled
