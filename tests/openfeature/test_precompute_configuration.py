from dataclasses import replace
from datetime import datetime
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode
import pytest

from ddtrace.internal.native._native import ffe
from ddtrace.internal.openfeature import _fetch_precomputed
from ddtrace.internal.openfeature import _tracking
from ddtrace.internal.openfeature._configuration_selection import matches_key_pattern
from ddtrace.internal.utils.immutable import thaw
from ddtrace.openfeature import ConfigurationPrecomputeError
from ddtrace.openfeature import DatadogCoreProvider
from ddtrace.openfeature import configuration_from_string
from ddtrace.openfeature import configuration_to_string
from ddtrace.openfeature import get_precomputed_context
from ddtrace.openfeature import precompute_configuration
from tests.openfeature.config_helpers import create_boolean_flag
from tests.openfeature.config_helpers import create_float_flag
from tests.openfeature.config_helpers import create_integer_flag
from tests.openfeature.config_helpers import create_json_flag
from tests.openfeature.config_helpers import create_string_flag


_WIRES = json.loads((Path(__file__).parent / "fixtures" / "portable-rules.json").read_text())
_CAPABILITY = "assignment-encoding-flag-key-256-v1"
_US = EvaluationContext(targeting_key="subject", attributes={"country": "US"})
_FR = EvaluationContext(targeting_key="other", attributes={"country": "FR"})


def configuration():
    return configuration_from_string(json.dumps(_WIRES["initial"]))


def all_types_configuration():
    flags = {
        "checkout-enabled": create_boolean_flag("checkout-enabled", default_value=False),
        "checkout-title": create_string_flag("checkout-title", ""),
        "checkout-limit": create_integer_flag("checkout-limit", 9007199254740993),
        "other-ratio": create_float_flag("other-ratio", 0.5),
        "settings": create_json_flag("settings", None),
        "disabled": create_boolean_flag("disabled", enabled=False),
        "broken": {"key": "broken", "variationType": "private-invalid"},
    }
    flags["checkout-title"]["allocations"][0]["doLog"] = False
    flags["checkout-enabled"]["allocations"][0]["splits"][0]["features"] = [
        {"key": "holdout", "value": False, "destinations": ["HOOK", "EVALUATION", "EXPOSURE"]},
        {"key": "fraction", "value": 0.25, "destinations": ["EVALUATION"]},
    ]
    native = ffe.Configuration(
        json.dumps(
            {
                "createdAt": "2026-01-01T00:00:00Z",
                "environment": {"name": "test"},
                "observeFullEvaluationData": True,
                "flags": flags,
            }
        ).encode()
    )
    config = configuration()
    return replace(config, rules=replace(config.rules, _native=native))


@pytest.mark.parametrize("context, expected", [(_US, True), (_FR, False)])
@pytest.mark.parametrize("encoded", [False, True])
def test_real_protobuf_rules_precompute_and_roundtrip(context, expected, encoded):
    fingerprint = (
        json.dumps({"version": 1, "sdk": {"name": "browser", "version": "2.4.0"}, "capabilities": [_CAPABILITY]})
        if encoded
        else None
    )
    source = configuration()
    before = configuration_to_string(source)
    result = precompute_configuration(source, context, client_fingerprint=fingerprint)
    assert result.rules is None
    assert result.precomputed_error is None
    assert result.precomputed.fetched_at > 0
    assert result.precomputed.etag is None
    assert configuration_to_string(source) == before
    parsed = configuration_from_string(configuration_to_string(result))
    details = DatadogCoreProvider(parsed).resolve_boolean_details("test-flag", not expected, context)
    original = source.rules._native.resolve_value(
        "test-flag",
        ffe.FlagType.Boolean,
        {"targeting_key": context.targeting_key, "attributes": context.attributes},
    )
    assert details.error_code is None
    assert details.value is expected
    assert details.variant == original.variant
    assert details.flag_metadata["allocation_key"] == original.allocation_key
    assert details.flag_metadata["__dd_do_log"] is original.do_log
    assert type(details.flag_metadata["__dd_split_serial_id"]) is int
    assert details.flag_metadata["__dd_split_serial_id"] == original.serial_id
    wrong_context = _FR if context is _US else _US
    assert (
        DatadogCoreProvider(parsed).resolve_boolean_details("test-flag", False, wrong_context).error_code
        == ErrorCode.INVALID_CONTEXT
    )
    if encoded:
        attributes = parsed.precomputed._attributes
        salt = bytes.fromhex(attributes["obfuscation"]["salt"])
        key = hashlib.sha256(b"datadog.feature-flags.flag-key.v1\0" + salt + b"test-flag").hexdigest()
        assert set(attributes["flags"]) == {key}
        assert "test-flag" not in attributes["flags"]


def test_all_types_falsy_values_and_metadata_use_native_evaluator():
    errors = Mock()
    result = precompute_configuration(all_types_configuration(), _US, on_evaluation_error=errors)
    flags = result.precomputed._attributes["flags"]
    assert set(flags) == {"checkout-enabled", "checkout-title", "checkout-limit", "other-ratio", "settings"}
    assert flags["checkout-enabled"]["variationValue"] is False
    assert flags["checkout-title"]["variationValue"] == ""
    assert flags["checkout-title"]["doLog"] is False
    assert flags["checkout-limit"]["variationValue"] == 9007199254740993
    assert flags["other-ratio"]["variationValue"] == 0.5
    assert flags["settings"]["variationValue"] is None
    assert result.precomputed._attributes["observeFullEvaluationData"] is True
    assert result.precomputed._attributes["environment"]["name"] == "test"
    errors.assert_called_once_with({"flag_key": "broken", "error_code": "PARSE_ERROR"})
    assert "evaluation_options" not in result.precomputed._attributes


@pytest.mark.parametrize(
    "selection, expected",
    [
        (None, {"checkout-enabled", "checkout-title", "checkout-limit", "other-ratio", "settings"}),
        ({"key_patterns": ["checkout-*"]}, {"checkout-enabled", "checkout-title", "checkout-limit"}),
        (
            {"key_patterns": ["checkout-*"] * 3 + ["other-ratio"]},
            {"checkout-enabled", "checkout-title", "checkout-limit", "other-ratio"},
        ),
        ({"key_patterns": []}, {"checkout-enabled", "checkout-title", "checkout-limit", "other-ratio", "settings"}),
        ({"key_patterns": ["?"]}, set()),
        ({"key_patterns": ["[checkout]*"]}, set()),
    ],
)
def test_selection_uses_only_literal_star_patterns(selection, expected):
    result = precompute_configuration(all_types_configuration(), _US, flag_selection=selection)
    assert set(result.precomputed._attributes["flags"]) == expected


@pytest.mark.parametrize(
    "key, pattern, expected",
    [
        ("checkout-new-title", "check*out*title", True),
        ("checkout-new-title", "check*out*limit", False),
        ("checkout-new-title", "*new*title", True),
        ("checkout-new-title", "*title*new*", False),
        ("checkout-title", "checkout**title", True),
        ("aba", "ab*ba", False),
        ("ababa", "ab*ba", True),
        ("a?b", "a?b", True),
        ("axb", "a?b", False),
        ("", "**", True),
    ],
)
def test_key_pattern_segments_are_ordered_anchored_and_non_overlapping(key, pattern, expected):
    assert matches_key_pattern(key, pattern) is expected


def test_split_feature_values_and_destinations_survive_portable_roundtrip():
    source = all_types_configuration()
    result = precompute_configuration(source, _US)
    parsed = configuration_from_string(configuration_to_string(result))
    features = thaw(parsed.precomputed._attributes["flags"]["checkout-enabled"]["features"])
    assert features == [
        {"key": "holdout", "value": False, "destinations": ["HOOK", "EVALUATION", "EXPOSURE"]},
        {"key": "fraction", "value": 0.25, "destinations": ["EVALUATION"]},
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"client_fingerprint": "private-invalid"},
        {"on_evaluation_error": 1},
        {"experimentation_opt_out_mode": "immediate"},
        {"experimentation_opt_out_mode": "future_experiments_only"},
        {"flag_selection": {"tags": []}},
        {"flag_selection": {"tags": None}},
        {"flag_selection": {"key_patterns": "private"}},
        {"flag_selection": {"key_patterns": None}},
        {"flag_selection": {"key_patterns": [str(index) for index in range(32)]}},
        {"flag_selection": {"key_patterns": ["x" * 201]}},
    ],
)
def test_invalid_options_are_sanitized(options):
    with pytest.raises(ConfigurationPrecomputeError) as raised:
        precompute_configuration(configuration(), _US, **options)
    assert raised.value.code == "invalid_options"
    assert "private" not in str(raised.value)
    assert raised.value.__context__ is None


@pytest.mark.parametrize(
    "context",
    [
        None,
        {},
        EvaluationContext(attributes={"date": datetime(2026, 1, 1)}),
        EvaluationContext(attributes={"nonfinite": float("inf")}),
        EvaluationContext(attributes={"nested": [9007199254740993]}),
        EvaluationContext(attributes={"targetingKey": "private-user"}),
    ],
)
def test_invalid_context_is_sanitized(context):
    with pytest.raises(ConfigurationPrecomputeError) as raised:
        precompute_configuration(configuration(), context)
    assert raised.value.code == "invalid_context"
    assert raised.value.__context__ is None


@pytest.mark.parametrize(
    "config", [None, {}, configuration_from_string("private-invalid"), configuration_from_string('{"version":1}')]
)
def test_invalid_configuration_is_sanitized(config):
    with pytest.raises(ConfigurationPrecomputeError) as raised:
        precompute_configuration(config, _US)
    assert raised.value.code == "invalid_configuration"
    assert "private" not in str(raised.value)


def test_context_is_detached_before_callbacks_and_token_is_removed():
    context = EvaluationContext(
        targeting_key="user",
        attributes={"country": "US", "nested": {"values": [1]}, "dd_assignment_token": "private-token"},
    )

    def callback(_):
        context.attributes["nested"]["values"].append("mutated")

    result = precompute_configuration(all_types_configuration(), context, on_evaluation_error=callback)
    assert get_precomputed_context(result).attributes == {"country": "US", "nested": {"values": [1]}}
    assert "private-token" not in configuration_to_string(result)
    assert "mutated" not in configuration_to_string(result)


def test_callback_exceptions_propagate_and_no_fetch_or_writers_start(monkeypatch):
    http, exposure, evaluation = Mock(), Mock(), Mock()
    monkeypatch.setattr(_fetch_precomputed, "HTTPClient", http)
    monkeypatch.setattr(_tracking, "_OwnedExposureWriter", exposure)
    monkeypatch.setattr(_tracking, "FlagEvaluationWriter", evaluation)
    callback = Mock(side_effect=RuntimeError("application callback"))
    with pytest.raises(RuntimeError, match="application callback"):
        precompute_configuration(all_types_configuration(), _US, on_evaluation_error=callback)
    http.assert_not_called()
    exposure.assert_not_called()
    evaluation.assert_not_called()
