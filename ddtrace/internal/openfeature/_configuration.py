"""Immutable portable configurations, independent of sources and writers."""

import base64
import binascii
from dataclasses import dataclass
from dataclasses import field
import hashlib
import json
from typing import Any
from typing import Optional

from ddtrace.internal.openfeature._precomputed_configuration import PrecomputedConfiguration
from ddtrace.internal.openfeature._precomputed_configuration import _decode_precomputed
from ddtrace.internal.openfeature._precomputed_configuration import _finite_number
from ddtrace.internal.openfeature._precomputed_configuration import _reject_constant
from ddtrace.internal.utils.immutable import thaw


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
    precomputed: Optional[PrecomputedConfiguration] = None
    precomputed_error: Optional[str] = None


def configuration_from_string(wire: str) -> FlagsConfiguration:
    """Parse a versioned configuration wire without starting sources or tracking.

    Invalid input returns a configuration with a sanitized diagnostic. Valid
    capabilities survive malformed siblings. Treat the result as opaque.

    :param wire: A portable envelope containing rules or precomputed responses.
    :returns: An immutable parsed configuration.
    """
    try:
        value = json.loads(wire, parse_constant=_reject_constant)
        if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] not in (1, 2):
            raise ValueError()
    except (TypeError, ValueError, RecursionError):
        return FlagsConfiguration(configuration_error="Invalid flags configuration wire format")
    precomputed = None
    precomputed_error = None
    if "precomputed" in value:
        try:
            precomputed = _decode_precomputed(value["precomputed"])
        except (TypeError, ValueError, OverflowError, RecursionError):
            precomputed_error = "Precomputed configuration response could not be decoded"
    rules = None
    rules_error = None
    if "rules" in value:
        rules, rules_error = _read_rules(value["rules"])
    return FlagsConfiguration(
        rules=rules, rules_error=rules_error, precomputed=precomputed, precomputed_error=precomputed_error
    )


def _read_rules(entry: Any) -> tuple[Optional[RulesConfiguration], Optional[str]]:
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("response"), str)
        or ("fetchedAt" in entry and not _finite_number(entry["fetchedAt"]))
        or ("etag" in entry and not isinstance(entry["etag"], str))
    ):
        return None, "Invalid rules configuration wire entry"
    try:
        response = base64.b64decode(entry["response"], validate=True)
        if _native_ffe is None:
            raise ValueError()
        rules = _decode_rules(response, entry.get("fetchedAt"), entry.get("etag"))
    except (ValueError, binascii.Error, OverflowError):
        return None, "Rules configuration response could not be decoded"
    return rules, None


def configuration_to_string(configuration: FlagsConfiguration) -> str:
    """Serialize a parsed configuration while preserving its original responses.

    :param configuration: A value returned by a configuration helper.
    :returns: A portable JSON wire, version 2 when flag-map keys are encoded.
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
    if configuration.precomputed is not None:
        precomputed = configuration.precomputed
        entry = {"response": precomputed._response}
        if precomputed._context is not None:
            entry["context"] = thaw(precomputed._context)
        if precomputed.fetched_at is not None:
            entry["fetchedAt"] = precomputed.fetched_at
        if precomputed.etag is not None:
            entry["etag"] = precomputed.etag
        value["precomputed"] = entry
        if precomputed._salt is not None:
            value["version"] = 2
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _configuration_from_binary(response: bytes, fetched_at: float, etag: Optional[str]) -> FlagsConfiguration:
    return FlagsConfiguration(rules=_decode_rules(response, fetched_at, etag))


def _decode_rules(response: bytes, fetched_at: Optional[float], etag: Optional[str]) -> RulesConfiguration:
    if _native_ffe is None:
        raise ValueError("Rules configuration response could not be decoded")
    native = _native_ffe.Configuration.from_protobuf(response)
    identity = hashlib.sha256(native.semantic_configuration.encode("utf-8")).hexdigest()
    return RulesConfiguration(bytes(response), native, fetched_at, etag, identity)
