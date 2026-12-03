"""Portable, immutable precomputed assignments; no OpenFeature or native imports."""

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from decimal import DecimalException
import hashlib
import json
import math
import re
from types import MappingProxyType
from typing import Any
from typing import Optional

from ddtrace.internal.utils.immutable import freeze
from ddtrace.internal.utils.immutable import normalize_decimal_numbers


_SCHEME = "flag-key-sha256-v1"
_DOMAIN = b"datadog.feature-flags.flag-key.v1\0"
_TYPES = {
    "boolean": "boolean",
    "BOOLEAN": "boolean",
    "string": "string",
    "STRING": "string",
    "number": "number",
    "NUMBER": "number",
    "NUMERIC": "number",
    "integer": "number",
    "INTEGER": "number",
    "float": "number",
    "object": "object",
    "OBJECT": "object",
    "JSON": "object",
}


def encode_precomputed_flag_key(key: str, salt: bytes) -> str:
    return hashlib.sha256(_DOMAIN + salt + key.encode("utf-8")).hexdigest()


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _reject_constant(_value: str) -> None:
    raise ValueError("Invalid JSON constant")


@dataclass(frozen=True)
class PrecomputedConfiguration:
    """A parsed response, isolated flag errors, and optional context binding."""

    _response: str = field(repr=False)
    _attributes: Mapping[str, Any] = field(repr=False)
    _context: Optional[Mapping[str, Any]] = field(repr=False)
    _flag_errors: Mapping[str, str] = field(repr=False)
    _salt: Optional[bytes] = field(repr=False)
    _identity: str = field(repr=False)
    fetched_at: Optional[float] = None
    etag: Optional[str] = None
    _numeric_values: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), repr=False)

    def _lookup_key(self, key: str) -> Optional[str]:
        if self._salt is None:
            return key
        try:
            return encode_precomputed_flag_key(key, self._salt)
        except UnicodeError:
            return None


def _valid_context(value: Any) -> bool:
    if not isinstance(value, dict) or ("targetingKey" in value and not isinstance(value["targetingKey"], str)):
        return False
    try:
        json.dumps(value, allow_nan=False)
        return True
    except (ValueError, OverflowError, RecursionError):
        return False


def _parse_precomputed_number(source: str) -> Decimal:
    try:
        return Decimal(source)
    except DecimalException:
        # A valid JSON exponent may exceed Decimal's range. Keep the assignment
        # as an unrepresentable numeric read, without discarding healthy flags.
        mantissa = Decimal(source.lower().partition("e")[0])
        return mantissa if mantissa.is_zero() else Decimal("Infinity")


def _valid_flag(flag: Any) -> bool:
    if not isinstance(flag, dict):
        return False
    if not all(isinstance(flag.get(key), str) for key in ("allocationKey", "variationKey", "variationType", "reason")):
        return False
    if flag["reason"] == "ERROR" or type(flag.get("doLog")) is not bool or "variationValue" not in flag:
        return False
    # Do not silently omit dependency evaluations from tracking on this consumer.
    if "dependencyEvaluations" in flag and flag["dependencyEvaluations"] != []:
        return False
    kind = _TYPES.get(flag["variationType"])
    value = flag["variationValue"]
    if kind == "boolean":
        return type(value) is bool
    if kind == "string":
        return isinstance(value, str)
    if kind == "number":
        # Overflow is a typed-read error, not a reason to discard sibling flags.
        return type(value) in (int, float)
    if kind == "object":
        try:
            json.dumps(value, allow_nan=False)
            return True
        except (ValueError, OverflowError, RecursionError):
            return False
    return False


def _decode_precomputed(entry: Any) -> PrecomputedConfiguration:
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("response"), str)
        or ("fetchedAt" in entry and not _finite_number(entry["fetchedAt"]))
        or ("etag" in entry and not isinstance(entry["etag"], str))
        or ("context" in entry and not _valid_context(entry["context"]))
    ):
        raise ValueError()
    response = json.loads(entry["response"], parse_float=_parse_precomputed_number, parse_constant=_reject_constant)
    if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
        raise ValueError()
    source_attributes = response["data"].get("attributes")
    attributes = normalize_decimal_numbers(source_attributes)
    if (
        not isinstance(attributes, dict)
        or not isinstance(attributes.get("flags"), dict)
        or not (isinstance(attributes.get("createdAt"), str) or _finite_number(attributes.get("createdAt")))
        or ("format" in attributes and attributes["format"] != "PRECOMPUTED")
        or ("evaluation_options" in attributes and not isinstance(attributes["evaluation_options"], dict))
        or ("flagEvaluationErrors" in attributes and not isinstance(attributes["flagEvaluationErrors"], dict))
    ):
        raise ValueError()
    salt = None
    if attributes.get("obfuscated") is True:
        encoding = attributes.get("obfuscation")
        if (
            not isinstance(encoding, dict)
            or encoding.get("scheme") != _SCHEME
            or not isinstance(encoding.get("salt"), str)
            or re.fullmatch("[0-9a-f]{32}", encoding["salt"]) is None
        ):
            raise ValueError()
        salt = bytes.fromhex(encoding["salt"])
    elif ("obfuscated" in attributes and attributes["obfuscated"] is not False) or "obfuscation" in attributes:
        raise ValueError()
    flags = attributes["flags"]
    numeric_values = {
        key: flag["variationValue"]
        for key, flag in source_attributes["flags"].items()
        if isinstance(flag, dict)
        and isinstance(flag.get("variationType"), str)
        and _TYPES.get(flag["variationType"]) == "number"
        and type(flag.get("variationValue")) in (int, Decimal)
    }
    errors = attributes.get("flagEvaluationErrors", {})
    if flags.keys() & errors.keys():
        raise ValueError()
    if salt is not None and any(re.fullmatch("[0-9a-f]{64}", key) is None for key in (*flags, *errors)):
        raise ValueError()
    flag_errors = {
        key: "Invalid or unsupported precomputed flag" for key, flag in flags.items() if not _valid_flag(flag)
    }
    # Dependent-flag failure traces need explicit evaluation/tracking support.
    flag_errors.update({key: "Unsupported precomputed evaluation error" for key in errors})
    semantic = {key: value for key, value in attributes.items() if key != "createdAt"}
    identity = hashlib.sha256(
        json.dumps(
            [semantic, entry.get("context"), {key: str(value) for key, value in numeric_values.items()}],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return PrecomputedConfiguration(
        entry["response"],
        freeze(attributes),
        freeze(entry.get("context")),
        MappingProxyType(flag_errors),
        salt,
        identity,
        entry.get("fetchedAt"),
        entry.get("etag"),
        MappingProxyType(numeric_values),
    )
