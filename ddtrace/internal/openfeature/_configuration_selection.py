"""Canonical selection shared by network fetching and local precomputation."""

from typing import Any


_WHITE_SPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


def canonicalize_selection(selection: Any) -> list[tuple[str, str]]:
    if selection is None:
        return []
    if not isinstance(selection, dict):
        raise ValueError("Invalid flag selection")
    lists = []
    for name in ("tags", "key_patterns"):
        values = selection.get(name)
        if values is None:
            values = []
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError("Invalid flag selection")
        normalized = sorted(
            {value.strip(_WHITE_SPACE) for value in values} - {""}, key=lambda value: value.encode("utf-8")
        )
        if len(normalized) > 31 or any(len(value.encode("utf-8")) > 200 for value in normalized):
            raise ValueError("Invalid flag selection")
        lists.append(normalized)
    return [("selected_flag_tags", value) for value in lists[0]] + [
        ("selected_flag_key_patterns", value) for value in lists[1]
    ]


def matches_key_pattern(key: str, pattern: str) -> bool:
    """Match literal segments in order; only star has wildcard meaning."""
    parts = pattern.split("*")
    if len(parts) == 1:
        return key == pattern
    if not key.startswith(parts[0]):
        return False
    offset = len(parts[0])
    for part in parts[1:-1]:
        position = key.find(part, offset)
        if position < 0:
            return False
        offset = position + len(part)
    return key.endswith(parts[-1]) and len(key) - len(parts[-1]) >= offset
