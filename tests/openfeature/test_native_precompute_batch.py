import json

import pytest

from ddtrace.internal.native._native import ffe
from tests.openfeature.config_helpers import create_boolean_flag
from tests.openfeature.config_helpers import create_float_flag
from tests.openfeature.config_helpers import create_integer_flag
from tests.openfeature.config_helpers import create_json_flag
from tests.openfeature.config_helpers import create_string_flag


def configuration():
    flags = {
        "enabled": create_boolean_flag("enabled", default_value=False),
        "title": create_string_flag("title", ""),
        "limit": create_integer_flag("limit", 9007199254740993),
        "ratio": create_float_flag("ratio", 0.5),
        "settings": create_json_flag("settings", None),
        "disabled": create_boolean_flag("disabled", enabled=False),
    }
    return ffe.Configuration(
        json.dumps({"createdAt": "2026-01-01T00:00:00Z", "environment": {"name": "test"}, "flags": flags}).encode()
    )


def test_batch_reuses_evaluator_and_preserves_native_types_and_falsy_values():
    value = configuration()
    context = {"targeting_key": "subject", "attributes": {}}
    timestamp, results = value.resolve_assignments(context, value.flag_keys)
    assert timestamp > 0
    assert value.environment == "test"
    assert value.flag_keys == sorted(value.flag_keys)
    actual = {key: (kind, result) for key, kind, result in results}
    for key, kind, expected in [
        ("enabled", "boolean", False),
        ("title", "string", ""),
        ("limit", "integer", 9007199254740993),
        ("ratio", "number", 0.5),
        ("settings", "object", None),
    ]:
        assert actual[key][0] == kind
        assert actual[key][1].error_code is None
        assert actual[key][1].variant is not None
        assert type(actual[key][1].value) is type(expected)
        assert actual[key][1].value == expected
    assert actual["disabled"][1].variant is None
    assert actual["disabled"][1].reason == ffe.Reason.Disabled


def test_selected_keys_do_not_evaluate_or_invent_others():
    value = configuration()
    _, results = value.resolve_assignments({"targeting_key": "user", "attributes": {}}, ["title", "missing"])
    assert [key for key, *_ in results] == ["title", "missing"]
    assert results[0][2].value == ""
    assert results[1][2].error_code == ffe.ErrorCode.FlagNotFound


def test_batch_metadata_matches_single_evaluation():
    value = configuration()
    context = {"targeting_key": "user", "attributes": {}}
    _, results = value.resolve_assignments(context, ["enabled"])
    batch = results[0][2]
    single = value.resolve_value("enabled", ffe.FlagType.Boolean, context)
    for field in ("value", "variant", "allocation_key", "reason", "do_log", "serial_id", "features", "error_code"):
        assert getattr(batch, field) == getattr(single, field)


@pytest.mark.parametrize("context", [{"targeting_key": 42, "attributes": {}}, {"attributes": {"nested": []}}])
def test_invalid_native_context_error_is_fixed_and_sanitized(context):
    with pytest.raises(ValueError, match="^invalid precomputation context$"):
        configuration().resolve_assignments(context, ["enabled"])
