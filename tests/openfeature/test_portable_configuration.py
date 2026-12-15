import base64
from dataclasses import FrozenInstanceError
import json
from pathlib import Path

import pytest

from ddtrace.internal.native._native import ffe
from ddtrace.openfeature import configuration_from_string
from ddtrace.openfeature import configuration_to_string


WIRES = json.loads((Path(__file__).parent / "fixtures" / "portable-rules.json").read_text())


def test_rules_wire_roundtrip_preserves_bytes_and_metadata():
    wire = WIRES["initial"]
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.configuration_error is None
    assert configuration.rules_error is None
    assert configuration.rules is not None
    assert configuration.rules.fetched_at == wire["rules"]["fetchedAt"]
    assert configuration.rules.etag == "baseline-initial"
    assert json.loads(configuration_to_string(configuration)) == wire
    with pytest.raises(FrozenInstanceError):
        configuration.rules.etag = "changed"


@pytest.mark.parametrize(
    "country, expected, reason", [("US", True, ffe.Reason.TargetingMatch), ("FR", False, ffe.Reason.Split)]
)
def test_decoded_rules_use_existing_evaluator(country, expected, reason):
    config = configuration_from_string(json.dumps(WIRES["initial"]))
    result = config.rules._native.resolve_value(
        "test-flag", ffe.FlagType.Boolean, {"targeting_key": "subject", "attributes": {"country": country}}
    )
    assert result.value is expected
    assert result.error_code is None
    assert result.reason == reason
    assert result.serial_id == 7
    assert result.do_log is True


@pytest.mark.parametrize(
    "response",
    [
        pytest.param("CgASBHRlc3QaJQoJdGVzdC1mbGFnEhgQBBoCKAEiEAoKYWxsb2NhdGlvbiICGAAqAm9u", id="unspecified"),
        pytest.param("CgASBHRlc3QaKAoJdGVzdC1mbGFnEhsQBBoCKAEiEwoKYWxsb2NhdGlvbiIFGAAg5wcqAm9u", id="future"),
    ],
)
def test_unknown_protobuf_reason_preserves_assignment(response):
    # Encoded with ufc.proto: one true boolean assignment, reason 0 or 999, serial ID 0.
    wire = {"version": 1, "rules": {"response": response}}
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.rules_error is None
    assert configuration.rules is not None
    result = configuration.rules._native.resolve_value(
        "test-flag", ffe.FlagType.Boolean, {"targeting_key": "subject", "attributes": {}}
    )
    assert result.value is True
    assert result.reason == ffe.Reason.Unknown
    assert result.error_code is None
    assert result.variant == "on"
    assert result.allocation_key == "allocation"
    assert result.serial_id == 0
    assert result.do_log is False
    assert json.loads(configuration_to_string(configuration)) == wire


@pytest.mark.parametrize("wire", ["private-not-json", "[]", "null", '{"version":true}', '{"version":3}'])
def test_invalid_envelope_is_sanitized(wire):
    config = configuration_from_string(wire)
    assert config.rules is None
    assert config.configuration_error == "Invalid flags configuration wire format"
    assert "private" not in repr(config)


@pytest.mark.parametrize(
    "entry", [None, {}, {"response": 0}, {"response": "AA==", "fetchedAt": True}, {"response": "AA==", "etag": 1}]
)
def test_invalid_rules_entry_is_sanitized(entry):
    config = configuration_from_string(json.dumps({"version": 1, "rules": entry}))
    assert config.rules is None
    assert config.rules_error == "Invalid rules configuration wire entry"


@pytest.mark.parametrize(
    "response", ["!private-invalid-base64!", "Cg==", base64.b64encode(b"private-raw-ufc-json").decode()]
)
def test_invalid_protobuf_is_not_treated_as_ufc_json(response):
    config = configuration_from_string(json.dumps({"version": 1, "rules": {"response": response}}))
    assert config.rules is None
    assert config.rules_error == "Rules configuration response could not be decoded"
    assert "private" not in repr(config)


def test_unsupported_sibling_does_not_discard_rules():
    wire = {**WIRES["initial"], "precomputed": {"response": "unsupported"}}
    config = configuration_from_string(json.dumps(wire))
    assert config.rules is not None
    assert json.loads(configuration_to_string(config)) == WIRES["initial"]


def test_empty_envelope_has_no_rules():
    config = configuration_from_string('{"version":1}')
    assert config.rules is None
    assert config.configuration_error is None
    assert json.loads(configuration_to_string(config)) == {"version": 1}


def test_serialize_requires_parsed_configuration():
    with pytest.raises(TypeError, match="FlagsConfiguration"):
        configuration_to_string({})


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_json_numbers_are_rejected(literal):
    wire = '{"version":1,"rules":{"response":"","fetchedAt":' + literal + "}}"
    parsed = configuration_from_string(wire)
    assert parsed.rules is None
    assert parsed.configuration_error == "Invalid flags configuration wire format"


@pytest.mark.parametrize("literal", ["1e400", "1" + "0" * 400])
def test_overflowing_retrieval_timestamp_is_rejected(literal):
    wire = '{"version":1,"rules":{"response":"","fetchedAt":' + literal + "}}"
    parsed = configuration_from_string(wire)
    assert parsed.rules is None
    assert parsed.rules_error == "Invalid rules configuration wire entry"


def test_semantic_identity_ignores_retrieval_metadata():
    first = configuration_from_string(json.dumps(WIRES["initial"]))
    changed = json.loads(json.dumps(WIRES["initial"]))
    changed["rules"].update(fetchedAt=999, etag="new-retrieval")
    second = configuration_from_string(json.dumps(changed))
    replacement = configuration_from_string(json.dumps(WIRES["replacement"]))
    assert first.rules._identity == second.rules._identity
    assert first.rules._identity != replacement.rules._identity


def test_semantic_identity_ignores_build_timestamp_and_object_key_order():
    value = {"createdAt": "2024-01-01T00:00:00Z", "environment": {"name": "test"}, "flags": {}}
    first = ffe.Configuration(json.dumps(value).encode()).semantic_configuration
    value["createdAt"] = "2025-01-01T00:00:00Z"
    second = ffe.Configuration(json.dumps(dict(reversed(list(value.items())))).encode()).semantic_configuration
    assert first == second
