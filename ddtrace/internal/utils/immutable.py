"""Detached immutable snapshots of JSON-compatible containers."""

from collections.abc import Mapping
from decimal import Decimal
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
