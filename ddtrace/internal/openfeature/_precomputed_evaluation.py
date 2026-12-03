"""Typed lookup of context-bound assignments, without sources or tracking."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from typing import Optional
from typing import TypeVar
from typing import cast

from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode
from openfeature.flag_evaluation import FlagResolutionDetails
from openfeature.flag_evaluation import Reason

from ddtrace.internal.native._native import ffe
from ddtrace.internal.openfeature._exposure_decision import FlagMetadata
from ddtrace.internal.openfeature._flageval_metrics import METADATA_ALLOCATION_KEY
from ddtrace.internal.openfeature._flagevaluation_writer import METADATA_OBSERVE_FULL_EVALUATION_DATA
from ddtrace.internal.openfeature._precomputed_configuration import _TYPES
from ddtrace.internal.openfeature._precomputed_configuration import PrecomputedConfiguration
from ddtrace.internal.openfeature._precomputed_configuration import _finite_number
from ddtrace.internal.openfeature._span_enrichment import METADATA_DO_LOG
from ddtrace.internal.openfeature._span_enrichment import METADATA_SERIAL_ID
from ddtrace.internal.openfeature._split_features import add_split_features
from ddtrace.internal.utils.immutable import matches_snapshot
from ddtrace.internal.utils.immutable import thaw


T = TypeVar("T")
_TYPE_NAMES = (
    (ffe.FlagType.Boolean, "boolean"),
    (ffe.FlagType.String, "string"),
    (ffe.FlagType.Integer, "number"),
    (ffe.FlagType.Float, "number"),
    (ffe.FlagType.Object, "object"),
)


def matches_precomputed(configuration: PrecomputedConfiguration, context: Optional[EvaluationContext]) -> bool:
    acknowledgement = configuration._attributes.get("evaluation_options", {})
    # The Python provider currently uses the disabled experimentation opt-out policy.
    if acknowledgement.get("experimentation_opt_out") is True or acknowledgement.get(
        "experimentation_opt_out_mode"
    ) in ("immediate", "future_experiments_only"):
        return False
    if configuration._context is None:
        return True
    actual = dict(context.attributes or {}) if context is not None else {}
    actual.pop("dd_assignment_token", None)
    if context is not None and context.targeting_key is not None:
        actual["targetingKey"] = context.targeting_key
    expected = {key: value for key, value in configuration._context.items() if key != "dd_assignment_token"}
    try:
        return matches_snapshot(expected, actual)
    except (TypeError, ValueError, RecursionError):
        return False


def _features(value: Any) -> list[tuple[str, Any, list[str]]]:
    if not isinstance(value, tuple):
        return []
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, Mapping):
            continue
        key, feature, destinations = item.get("key"), item.get("value"), item.get("destinations")
        if (
            not isinstance(key, str)
            or not key
            or key in seen
            or not (type(feature) in (str, bool) or _finite_number(feature))
            or not isinstance(destinations, tuple)
        ):
            continue
        valid_destinations = [
            destination for destination in destinations if isinstance(destination, str) and destination
        ]
        if valid_destinations:
            seen.add(key)
            result.append((key, feature, valid_destinations))
    return result


def resolve_precomputed(
    configuration: PrecomputedConfiguration, key: str, default: T, expected: ffe.FlagType, metadata: FlagMetadata
) -> FlagResolutionDetails[T]:
    metadata._dd_configuration_identity = configuration._identity
    metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] = configuration._attributes.get("observeFullEvaluationData") is True
    lookup = configuration._lookup_key(key)
    flag = configuration._attributes["flags"].get(lookup)
    code = None
    if lookup in configuration._flag_errors:
        code = ErrorCode.PARSE_ERROR
    elif flag is None:
        code = ErrorCode.FLAG_NOT_FOUND
    else:
        kind, value = _TYPES[flag["variationType"]], flag["variationValue"]
        expected_kind = next((name for native, name in _TYPE_NAMES if native == expected), None)
        if kind != expected_kind or (kind == "number" and not _finite_number(value)):
            code = ErrorCode.TYPE_MISMATCH
        elif kind == "number":
            source = configuration._numeric_values.get(cast(str, lookup), value)
            integral = source == int(source)
            if expected == ffe.FlagType.Integer and not integral:
                code = ErrorCode.TYPE_MISMATCH
            elif expected == ffe.FlagType.Float and (
                (value == 0 and source != 0) or (integral and Decimal.from_float(float(value)) != source)
            ):
                code = ErrorCode.TYPE_MISMATCH
    if code is not None:
        return FlagResolutionDetails(
            value=default,
            reason=Reason.ERROR,
            error_code=code,
            error_message="Flag evaluation failed: " + code.value,
            flag_metadata=metadata,
        )
    metadata[METADATA_ALLOCATION_KEY] = flag["allocationKey"]
    metadata[METADATA_DO_LOG] = flag["doLog"]
    if _finite_number(flag.get("serialId")):
        metadata[METADATA_SERIAL_ID] = flag["serialId"]
    add_split_features(metadata, _features(flag.get("features")))
    value = thaw(flag["variationValue"])
    if expected == ffe.FlagType.Integer:
        value = int(configuration._numeric_values.get(cast(str, lookup), value))
    elif expected == ffe.FlagType.Float:
        value = float(value)
    try:
        reason = Reason(flag["reason"])
    except ValueError:
        reason = Reason.UNKNOWN
    return FlagResolutionDetails(
        value=cast(T, value), variant=flag["variationKey"], reason=reason, flag_metadata=metadata
    )
