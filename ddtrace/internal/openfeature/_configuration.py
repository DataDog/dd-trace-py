"""Immutable portable rules configurations, independent of sources and writers."""

import base64
import binascii
from dataclasses import dataclass
from dataclasses import field
import hashlib
import json
import math
from typing import Any
from typing import Optional


try:
    from ddtrace.internal.native._native import ffe as _ffe

    _native_ffe: Any = _ffe
except ImportError:
    _native_ffe = None


@dataclass(frozen=True)
class RulesConfiguration:
    """A parsed rules response and its optional retrieval metadata."""

    _response: bytes = field(repr=False)
    _native: Any = field(repr=False, compare=False)
    fetched_at: Optional[float] = None
    etag: Optional[str] = None
    _identity: str = field(default="", repr=False)


@dataclass(frozen=True)
class FlagsConfiguration:
    """Opaque configuration returned by the portable configuration helpers."""

    rules: Optional[RulesConfiguration] = None
    configuration_error: Optional[str] = None
    rules_error: Optional[str] = None


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _reject_constant(_value: str) -> None:
    raise ValueError("Invalid JSON constant")


def configuration_from_string(wire: str) -> FlagsConfiguration:
    """Parse a versioned configuration wire without starting sources or tracking.

    Invalid input returns a configuration with a sanitized diagnostic. Valid
    rules survive unsupported sibling capabilities. Treat the result as opaque.

    :param wire: A portable JSON envelope containing base64 protobuf rules.
    :returns: An immutable parsed configuration.
    """
    try:
        value = json.loads(wire, parse_constant=_reject_constant)
        if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] not in (1, 2):
            raise ValueError()
    except (TypeError, ValueError, RecursionError):
        return FlagsConfiguration(configuration_error="Invalid flags configuration wire format")
    if "rules" not in value:
        return FlagsConfiguration()
    entry = value["rules"]
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("response"), str)
        or ("fetchedAt" in entry and not _finite_number(entry["fetchedAt"]))
        or ("etag" in entry and not isinstance(entry["etag"], str))
    ):
        return FlagsConfiguration(rules_error="Invalid rules configuration wire entry")
    try:
        response = base64.b64decode(entry["response"], validate=True)
        if _native_ffe is None:
            raise ValueError()
        rules = _decode_rules(response, entry.get("fetchedAt"), entry.get("etag"))
    except (ValueError, binascii.Error, OverflowError):
        return FlagsConfiguration(rules_error="Rules configuration response could not be decoded")
    return FlagsConfiguration(rules=rules)


def configuration_to_string(configuration: FlagsConfiguration) -> str:
    """Serialize a parsed configuration while preserving its protobuf response.

    :param configuration: A value returned by a configuration helper.
    :returns: A portable version-1 JSON wire.
    :raises TypeError: If the input is not a parsed configuration.
    """
    if not isinstance(configuration, FlagsConfiguration):
        raise TypeError("Expected a FlagsConfiguration")
    value: dict[str, Any] = {"version": 1}
    if configuration.rules is not None:
        rules = configuration.rules
        entry: dict[str, Any] = {"response": base64.b64encode(rules._response).decode("ascii")}
        if rules.fetched_at is not None:
            entry["fetchedAt"] = rules.fetched_at
        if rules.etag is not None:
            entry["etag"] = rules.etag
        value["rules"] = entry
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _configuration_from_binary(response: bytes, fetched_at: float, etag: Optional[str]) -> FlagsConfiguration:
    return FlagsConfiguration(rules=_decode_rules(response, fetched_at, etag))


def _decode_rules(response: bytes, fetched_at: Optional[float], etag: Optional[str]) -> RulesConfiguration:
    if _native_ffe is None:
        raise ValueError("Rules configuration response could not be decoded")
    native = _native_ffe.Configuration.from_protobuf(response)
    identity = hashlib.sha256(native.semantic_configuration.encode("utf-8")).hexdigest()
    return RulesConfiguration(bytes(response), native, fetched_at, etag, identity)
