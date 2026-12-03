from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from unittest.mock import Mock

from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode
from openfeature.provider import ProviderStatus
import pytest

from ddtrace.internal.openfeature import _tracking
from ddtrace.internal.openfeature._flageval_metrics import METADATA_ALLOCATION_KEY
from ddtrace.internal.openfeature._flagevaluation_writer import METADATA_OBSERVE_FULL_EVALUATION_DATA
from ddtrace.internal.openfeature._span_enrichment import METADATA_DO_LOG
from ddtrace.internal.openfeature._span_enrichment import METADATA_SERIAL_ID
from ddtrace.openfeature import DatadogCoreProvider
from ddtrace.openfeature import configuration_from_string
from ddtrace.openfeature import configuration_to_string
from ddtrace.openfeature import create_datadog_tracking_hooks
from ddtrace.openfeature import get_precomputed_context


FIXTURES = Path(__file__).parent / "fixtures"
WIRE = json.loads((FIXTURES / "portable-precomputed.json").read_text())
RULES = json.loads((FIXTURES / "portable-rules.json").read_text())["initial"]["rules"]


def configuration(*, encoded=False, change=None, binding=True):
    wire = deepcopy(WIRE)
    response = json.loads(wire["precomputed"]["response"])
    attributes = response["data"]["attributes"]
    if change:
        change(attributes)
    if encoded:
        salt = "000102030405060708090a0b0c0d0e0f"
        attributes.update(obfuscated=True, obfuscation={"scheme": "flag-key-sha256-v1", "salt": salt})
        attributes["flags"] = {
            hashlib.sha256(
                b"datadog.feature-flags.flag-key.v1\0" + bytes.fromhex(salt) + key.encode()
            ).hexdigest(): flag
            for key, flag in attributes["flags"].items()
        }
        wire["version"] = 2
    # Exercise valid JSON exponent overflow, never the nonstandard Infinity token.
    wire["precomputed"]["response"] = json.dumps(response).replace(": Infinity", ": 1e400")
    if not binding:
        wire["precomputed"].pop("context", None)
    return configuration_from_string(json.dumps(wire))


@pytest.mark.parametrize("encoded", [False, True])
def test_registered_client_reads_all_precomputed_types_offline(encoded):
    config = configuration(encoded=encoded)
    value = DatadogCoreProvider(config)
    register = getattr(api, "set_provider_and_wait", api.set_provider)
    register(value, domain="portable-precomputed")
    try:
        client = api.get_client("portable-precomputed")
        context = get_precomputed_context(config)
        assert client.get_provider_status() == ProviderStatus.READY
        assert client.get_boolean_value("enabled", False, context) is True
        assert client.get_string_value("title", "default", context) == "Datadog Flags"
        assert client.get_integer_value("limit", -1, context) == 5
        assert client.get_float_value("ratio", -1.0, context) == 0.5
        assert client.get_object_value("settings", {}, context) == {"showBanner": True, "colors": ["blue", "green"]}
        assert value.get_provider_hooks() == []
    finally:
        api.shutdown()


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize(
    "kind, key, default, expected",
    [
        ("boolean", "enabled", True, False),
        ("string", "title", "default", ""),
        ("integer", "limit", -1, 0),
        ("float", "ratio", -1.0, 0.0),
        ("object", "settings", {}, None),
    ],
)
def test_falsy_assignments_are_not_replaced_with_defaults(encoded, kind, key, default, expected):
    config = configuration(
        encoded=encoded, change=lambda attributes: attributes["flags"][key].update(variationValue=expected)
    )
    result = getattr(DatadogCoreProvider(config), "resolve_" + kind + "_details")(
        key, default, get_precomputed_context(config)
    )
    assert result.error_code is None
    assert type(result.value) is type(expected)
    assert result.value == expected


def test_precomputed_values_and_context_are_detached():
    config = configuration()
    value = DatadogCoreProvider(config)
    context = get_precomputed_context(config)
    first = value.resolve_object_details("settings", {}, context)
    first.value["colors"].append("changed")
    assert value.resolve_object_details("settings", {}, context).value["colors"] == ["blue", "green"]
    wire = configuration_to_string(value.get_configuration())
    assert "changed" not in wire


@pytest.mark.parametrize("consent", [True, False, None, "true", 1])
def test_only_literal_full_data_consent_enables_tracking_metadata(consent):
    config = configuration(change=lambda attributes: attributes.update(observeFullEvaluationData=consent))
    result = DatadogCoreProvider(config).resolve_boolean_details("enabled", False, get_precomputed_context(config))
    assert result.flag_metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] is (consent is True)


def test_split_feature_metadata_reuses_existing_destination_routing():
    def change(attributes):
        attributes["flags"]["enabled"]["features"] = [
            {"key": "holdout", "value": True, "destinations": ["HOOK", "EVALUATION", "EXPOSURE"]},
            {"key": "holdout", "value": "duplicate", "destinations": ["HOOK"]},
            {"key": "invalid", "value": {}, "destinations": ["HOOK"]},
        ]

    config = configuration(change=change)
    result = DatadogCoreProvider(config).resolve_boolean_details("enabled", False, get_precomputed_context(config))
    for prefix in ("__dd_feature.", "__dd_evaluation_feature.", "__dd_exposure_feature."):
        assert result.flag_metadata[prefix + "holdout"] is True
        assert prefix + "invalid" not in result.flag_metadata


@pytest.mark.parametrize("valid_capability", ["rules", "precomputed"])
def test_provider_accepts_a_valid_capability_with_an_invalid_sibling(valid_capability):
    wire = deepcopy(WIRE)
    if valid_capability == "precomputed":
        wire["rules"] = {"response": "private-invalid"}
        key, context = "enabled", get_precomputed_context(configuration())
    else:
        wire["rules"] = RULES
        wire["precomputed"] = {"response": "private-invalid"}
        key, context = "test-flag", EvaluationContext(attributes={"country": "US"})
    result = DatadogCoreProvider(configuration_from_string(json.dumps(wire))).resolve_boolean_details(
        key, False, context
    )
    assert result.value is True
    assert result.error_code is None


@pytest.mark.parametrize(
    "attributes", [{"plan": "free", "platform": "python"}, {"plan": "pro", "platform": "python", "extra": True}]
)
def test_context_mismatch_is_protected_and_does_not_change_provider(attributes):
    config = configuration()
    value = DatadogCoreProvider(config)
    result = value.resolve_boolean_details(
        "enabled", False, EvaluationContext(targeting_key="precomputed-user", attributes=attributes)
    )
    assert result.error_code == ErrorCode.INVALID_CONTEXT
    assert result.flag_metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] is False
    assert value.get_configuration() is config
    assert value.resolve_boolean_details("enabled", False, get_precomputed_context(config)).value is True


def test_nested_context_comparison_distinguishes_booleans_from_numbers():
    wire = deepcopy(WIRE)
    wire["precomputed"]["context"] = {"nested": {"values": [0, True]}}
    config = configuration_from_string(json.dumps(wire))
    value = DatadogCoreProvider(config)
    assert (
        value.resolve_boolean_details(
            "enabled", False, EvaluationContext(attributes={"nested": {"values": [0.0, True]}})
        ).value
        is True
    )
    result = value.resolve_boolean_details(
        "enabled", False, EvaluationContext(attributes={"nested": {"values": [False, 1]}})
    )
    assert result.error_code == ErrorCode.INVALID_CONTEXT


def test_unbound_context_and_assignment_token_match_browser_selection():
    config = configuration(binding=False)
    assert (
        DatadogCoreProvider(config)
        .resolve_boolean_details("enabled", False, EvaluationContext(targeting_key="any"))
        .value
        is True
    )
    bound = configuration()
    context = get_precomputed_context(bound)
    context.attributes["dd_assignment_token"] = "private-token"
    assert DatadogCoreProvider(bound).resolve_boolean_details("enabled", False, context).value is True


@pytest.mark.parametrize("encoded", [False, True])
def test_typed_errors_and_malformed_flag_isolation(encoded):
    def change(attributes):
        attributes["flags"]["title"]["doLog"] = "private-invalid"
        attributes["flags"]["limit"]["variationValue"] = float("inf")

    config = configuration(encoded=encoded, change=change)
    value = DatadogCoreProvider(config)
    context = get_precomputed_context(config)
    for kind, key, default, code in [
        ("boolean", "missing", False, ErrorCode.FLAG_NOT_FOUND),
        ("string", "enabled", "default", ErrorCode.TYPE_MISMATCH),
        ("string", "title", "default", ErrorCode.PARSE_ERROR),
        ("integer", "limit", -1, ErrorCode.TYPE_MISMATCH),
        ("integer", "ratio", -1, ErrorCode.TYPE_MISMATCH),
    ]:
        result = getattr(value, "resolve_" + kind + "_details")(key, default, context)
        assert result.value == default
        assert result.error_code == code
        assert "private" not in result.error_message
    assert value.resolve_boolean_details("enabled", False, context).value is True


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize(
    "literal, float_error, integer_value",
    [
        ("9007199254740993", True, 9007199254740993),
        ("9007199254740993.0", True, 9007199254740993),
        ("9007199254740992", False, 9007199254740992),
        ("1e-999", True, None),
        ("0e-999", False, 0),
        ("1e400", True, None),
        ("1e9999999999999999999", True, None),
        ("0e9999999999999999999", False, 0),
        ("-0e-9999999999999999999", False, 0),
    ],
)
def test_numeric_reads_do_not_silently_lose_precision(encoded, literal, float_error, integer_value):
    wire = json.loads(configuration_to_string(configuration(encoded=encoded)))
    response = json.loads(wire["precomputed"]["response"])
    numeric_key = next(
        key for key, flag in response["data"]["attributes"]["flags"].items() if flag["variationType"] == "integer"
    )
    # Keep the numeric token intact rather than converting it through a Python float.
    flag = response["data"]["attributes"]["flags"][numeric_key]
    flag["variationValue"] = "NUMERIC_SOURCE"
    wire["precomputed"]["response"] = json.dumps(response).replace('"NUMERIC_SOURCE"', literal)
    config = configuration_from_string(json.dumps(wire))
    value, context = DatadogCoreProvider(config), get_precomputed_context(config)
    assert value.resolve_boolean_details("enabled", False, context).value is True
    floating = value.resolve_float_details("limit", -1.0, context)
    assert (floating.error_code == ErrorCode.TYPE_MISMATCH) is float_error
    if not float_error:
        assert floating.value == float(literal)
        if floating.value == 0:
            assert math.copysign(1.0, floating.value) == math.copysign(1.0, float(literal))
    integer = value.resolve_integer_details("limit", -1, context)
    if integer_value is None:
        assert integer.error_code == ErrorCode.TYPE_MISMATCH
    else:
        assert integer.error_code is None
        assert integer.value == integer_value
        assert type(integer.value) is int


@pytest.mark.parametrize("mode", ["immediate", "future_experiments_only"])
def test_opt_out_policy_mismatch_is_rejected(mode):
    config = configuration(
        change=lambda attributes: attributes.update(evaluation_options={"experimentation_opt_out_mode": mode})
    )
    result = DatadogCoreProvider(config).resolve_boolean_details("enabled", False, get_precomputed_context(config))
    assert result.error_code == ErrorCode.INVALID_CONTEXT


@pytest.mark.parametrize("matches", [False, True])
def test_mixed_configuration_prefers_matching_precomputed_assignments(matches):
    def change(attributes):
        attributes["flags"]["test-flag"] = {**attributes["flags"]["enabled"], "variationValue": False}

    config = configuration(change=change)
    wire = json.loads(configuration_to_string(config))
    wire["rules"] = RULES
    config = configuration_from_string(json.dumps(wire))
    context = (
        get_precomputed_context(config)
        if matches
        else EvaluationContext(targeting_key="us", attributes={"country": "US"})
    )
    result = DatadogCoreProvider(config).resolve_boolean_details("test-flag", True, context)
    assert result.error_code is None
    assert result.value is (not matches)


def test_selected_precomputed_missing_flag_does_not_fall_back_to_rules():
    wire = json.loads(configuration_to_string(configuration()))
    wire["rules"] = RULES
    config = configuration_from_string(json.dumps(wire))
    result = DatadogCoreProvider(config).resolve_boolean_details("test-flag", False, get_precomputed_context(config))
    assert result.error_code == ErrorCode.FLAG_NOT_FOUND


def test_replacement_between_capabilities_and_shutdown_preserve_contract():
    first = configuration()
    value = DatadogCoreProvider(first)
    with pytest.raises(ValueError):
        value.set_configuration(configuration_from_string("private-invalid"))
    assert value.get_configuration() is first
    rules = configuration_from_string(json.dumps({"version": 1, "rules": RULES}))
    value.set_configuration(rules)
    assert (
        value.resolve_boolean_details("test-flag", False, EvaluationContext(attributes={"country": "US"})).value is True
    )
    value.set_configuration(first)
    assert value.resolve_boolean_details("enabled", False, get_precomputed_context(first)).value is True
    value.shutdown()
    assert value.resolve_boolean_details("enabled", False).error_code == ErrorCode.PROVIDER_NOT_READY


def test_metadata_and_optional_tracking_use_selected_precomputed_snapshot(monkeypatch):
    exposure, evaluation = Mock(), Mock()
    monkeypatch.setattr(_tracking, "_OwnedExposureWriter", exposure)
    monkeypatch.setattr(_tracking, "FlagEvaluationWriter", evaluation)
    config = configuration(encoded=True)
    tracking = create_datadog_tracking_hooks()
    tracking.initialize()
    value = DatadogCoreProvider(config, hooks=tracking.hooks)
    context = get_precomputed_context(config)
    details = value.resolve_boolean_details("enabled", False, context)
    assert details.flag_metadata[METADATA_ALLOCATION_KEY] == "allocation"
    assert details.flag_metadata[METADATA_DO_LOG] is True
    assert type(details.flag_metadata[METADATA_SERIAL_ID]) is int
    assert details.flag_metadata[METADATA_SERIAL_ID] == 0
    assert details.flag_metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] is True
    register = getattr(api, "set_provider_and_wait", api.set_provider)
    register(value, domain="precomputed-tracking")
    try:
        client = api.get_client("precomputed-tracking")
        assert [client.get_boolean_value("enabled", False, context) for _ in range(3)] == [True] * 3
        exposure.return_value.enqueue.assert_called_once()
        assert evaluation.return_value.enqueue.call_count == 3
    finally:
        api.shutdown()
        tracking.shutdown()
