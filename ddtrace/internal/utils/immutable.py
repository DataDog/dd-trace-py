"""Detached immutable snapshots of JSON-compatible containers."""

from collections.abc import Mapping
from decimal import Decimal
import math
from types import MappingProxyType
from typing import Any


def freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(freeze(child) for child in value)
    return value


def thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: thaw(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [thaw(child) for child in value]
    return value


def normalize_decimal_numbers(value: Any) -> Any:
    """Convert Decimal leaves to floats while retaining JSON container shape."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: normalize_decimal_numbers(child) for key, child in value.items()}
    if isinstance(value, list):
        return [normalize_decimal_numbers(child) for child in value]
    return value


def matches_snapshot(snapshot: Any, value: Any) -> bool:
    """Compare a frozen JSON snapshot with JSON data, keeping booleans distinct."""
    if isinstance(snapshot, Mapping):
        return (
            isinstance(value, dict)
            and snapshot.keys() == value.keys()
            and all(matches_snapshot(child, value[key]) for key, child in snapshot.items())
        )
    if isinstance(snapshot, tuple):
        return isinstance(value, list) and len(snapshot) == len(value) and all(map(matches_snapshot, snapshot, value))
    if type(snapshot) in (int, float):
        try:
            return type(value) in (int, float) and math.isfinite(value) and snapshot == value
        except OverflowError:
            return False
    return type(snapshot) is type(value) and snapshot == value


def clone_json(value: Any) -> Any:
    """Copy portable JSON data without changing numeric values in JavaScript."""
    if value is None or type(value) in (str, bool):
        return value
    if type(value) in (int, float):
        try:
            if math.isfinite(value) and (type(value) is not int or int(float(value)) == value):
                return value
        except OverflowError:
            pass
    if type(value) is list:
        return [clone_json(child) for child in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: clone_json(child) for key, child in value.items()}
    raise ValueError("Expected plain JSON data")
