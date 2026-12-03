"""Local rules-to-assignments conversion without provider hooks or event delivery."""

from datetime import datetime
from datetime import timezone
import json
import secrets
from typing import Any
from typing import Callable
from typing import Optional
from typing import TypedDict

from openfeature.evaluation_context import EvaluationContext

from ddtrace.internal.native._native import ffe
from ddtrace.internal.openfeature._client_fingerprint import _FLAG_KEY_SHA256_CAPABILITY
from ddtrace.internal.openfeature._client_fingerprint import read_client_capabilities
from ddtrace.internal.openfeature._configuration import FlagsConfiguration
from ddtrace.internal.openfeature._configuration_selection import canonicalize_selection
from ddtrace.internal.openfeature._configuration_selection import matches_key_pattern
from ddtrace.internal.openfeature._native import _native_attributes
from ddtrace.internal.openfeature._precomputed_configuration import _decode_precomputed
from ddtrace.internal.openfeature._precomputed_configuration import encode_precomputed_flag_key
from ddtrace.internal.openfeature._precomputed_context import snapshot_context


class ConfigurationPrecomputeError(Exception):
    """A sanitized top-level precomputation input failure."""

    def __init__(self, code: str) -> None:
        super().__init__(
            {
                "invalid_configuration": "Precomputation requires a parsed rules configuration",
                "invalid_context": "Precomputation requires a plain JSON evaluation context",
                "invalid_options": "Invalid precomputation options",
            }[code]
        )
        self.code = code


class PrecomputeEvaluationError(TypedDict):
    """A flag-scoped omission; contains no context, values, or raw error message."""

    flag_key: str
    error_code: str


class PrecomputeFlagSelection(TypedDict, total=False):
    """Local selection supports literal-star key patterns, not tags."""

    key_patterns: list[str]


_ERRORS = (
    (ffe.ErrorCode.TypeMismatch, "TYPE_MISMATCH"),
    (ffe.ErrorCode.ParseError, "PARSE_ERROR"),
    (ffe.ErrorCode.FlagNotFound, "FLAG_NOT_FOUND"),
    (ffe.ErrorCode.TargetingKeyMissing, "TARGETING_KEY_MISSING"),
    (ffe.ErrorCode.InvalidContext, "INVALID_CONTEXT"),
    (ffe.ErrorCode.ProviderNotReady, "PROVIDER_NOT_READY"),
)
_REASONS = (
    (ffe.Reason.TargetingMatch, "TARGETING_MATCH"),
    (ffe.Reason.Split, "SPLIT"),
    (ffe.Reason.Default, "DEFAULT"),
    (ffe.Reason.Static, "STATIC"),
)


def precompute_configuration(
    configuration: FlagsConfiguration,
    context: EvaluationContext,
    *,
    client_fingerprint: Optional[str] = None,
    flag_selection: Optional[PrecomputeFlagSelection] = None,
    experimentation_opt_out_mode: str = "disabled",
    on_evaluation_error: Optional[Callable[[PrecomputeEvaluationError], None]] = None,
) -> FlagsConfiguration:
    """Resolve local rules for one context, without defaults, requests, or tracking.

    :param configuration: Parsed client-distributed rules when forwarding results to clients.
    :param context: OpenFeature context with plain JSON attributes; detached from the caller.
    :param client_fingerprint: Opaque target-client fingerprint. Omission preserves plaintext keys.
    :param flag_selection: Optional key patterns; only ``*`` is special. Tags are not supported.
    :param experimentation_opt_out_mode: Currently only ``disabled`` (the default) is supported.
    :param on_evaluation_error: Called after evaluation for each omitted failed flag. Exceptions propagate.
    :raises ConfigurationPrecomputeError: On invalid configuration, context, or options.
    """
    if (
        not isinstance(configuration, FlagsConfiguration)
        or configuration.rules is None
        or not isinstance(configuration.rules._native, ffe.Configuration)
    ):
        raise ConfigurationPrecomputeError("invalid_configuration")
    rules = configuration.rules
    failure = None
    try:
        if experimentation_opt_out_mode != "disabled":
            raise ValueError()
        if on_evaluation_error is not None and not callable(on_evaluation_error):
            raise ValueError()
        if flag_selection is not None and (not isinstance(flag_selection, dict) or "tags" in flag_selection):
            raise ValueError()
        if (
            flag_selection is not None
            and "key_patterns" in flag_selection
            and not isinstance(flag_selection["key_patterns"], list)
        ):
            raise ValueError()
        selected = canonicalize_selection(flag_selection)
        patterns = [value for _, value in selected]
        capabilities = read_client_capabilities(client_fingerprint)
    except (ValueError, TypeError, OverflowError, RecursionError):
        failure = ConfigurationPrecomputeError("invalid_options")
    if failure is not None:
        raise failure
    try:
        bound_context = snapshot_context(context)
    except (ValueError, TypeError, OverflowError, RecursionError):
        failure = ConfigurationPrecomputeError("invalid_context")
    if failure is not None:
        raise failure
    keys = [
        key
        for key in rules._native.flag_keys
        if not patterns or any(matches_key_pattern(key, pattern) for pattern in patterns)
    ]
    try:
        instant, assignments = rules._native.resolve_assignments(
            {
                "targeting_key": bound_context.get("targetingKey"),
                "attributes": _native_attributes(
                    {key: value for key, value in bound_context.items() if key != "targetingKey"}
                ),
            },
            keys,
        )
    except (ValueError, TypeError, OverflowError):
        failure = ConfigurationPrecomputeError("invalid_context")
    if failure is not None:
        raise failure
    flags = {}
    errors: list[PrecomputeEvaluationError] = []
    for key, kind, result in assignments:
        if result.error_code is not None:
            errors.append(
                {
                    "flag_key": key,
                    "error_code": next((code for error, code in _ERRORS if error == result.error_code), "GENERAL"),
                }
            )
            continue
        if result.variant is None:
            continue
        assignment: dict[str, Any] = {
            "allocationKey": result.allocation_key,
            "variationKey": result.variant,
            "variationType": kind,
            "variationValue": result.value,
            "reason": next((name for reason, name in _REASONS if reason == result.reason), "UNKNOWN"),
            "doLog": result.do_log,
        }
        if result.serial_id is not None:
            assignment["serialId"] = result.serial_id
        features = result.features
        if features:
            assignment["features"] = [
                {"key": name, "value": value, "destinations": list(destinations)}
                for name, value, destinations in features
            ]
        try:
            json.dumps(assignment, allow_nan=False)
        except (ValueError, TypeError, OverflowError, RecursionError):
            errors.append({"flag_key": key, "error_code": "PARSE_ERROR"})
            continue
        flags[key] = assignment
    attributes: dict[str, Any] = {
        "createdAt": datetime.fromtimestamp(instant / 1000, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "format": "PRECOMPUTED",
        "environment": {"name": rules._native.environment},
        "observeFullEvaluationData": rules._native.observe_full_evaluation_data is True,
        "obfuscated": False,
        "flags": flags,
    }
    if _FLAG_KEY_SHA256_CAPABILITY in capabilities:
        salt = secrets.token_bytes(16)
        attributes.update(obfuscated=True, obfuscation={"scheme": "flag-key-sha256-v1", "salt": salt.hex()})
        attributes["flags"] = {encode_precomputed_flag_key(key, salt): value for key, value in flags.items()}
    result_configuration = FlagsConfiguration(
        precomputed=_decode_precomputed(
            {
                "response": json.dumps({"data": {"attributes": attributes}}, separators=(",", ":"), allow_nan=False),
                "context": bound_context,
                "fetchedAt": instant,
            }
        )
    )
    if on_evaluation_error is not None:
        for error in errors:
            on_evaluation_error(error)
    return result_configuration
