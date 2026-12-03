from copy import deepcopy
from dataclasses import FrozenInstanceError
from decimal import Decimal
import hashlib
import json
from pathlib import Path

import pytest

from ddtrace.openfeature import configuration_from_string
from ddtrace.openfeature import configuration_to_string
from ddtrace.openfeature import get_precomputed_context


FIXTURES = Path(__file__).parent / "fixtures"
WIRE = json.loads((FIXTURES / "portable-precomputed.json").read_text())
RULES = json.loads((FIXTURES / "portable-rules.json").read_text())["initial"]
SALT = "00112233445566778899aabbccddeeff"


def encoded_wire():
    wire = deepcopy(WIRE)
    response = json.loads(wire["precomputed"]["response"])
    attributes = response["data"]["attributes"]
    attributes.update(obfuscated=True, obfuscation={"scheme": "flag-key-sha256-v1", "salt": SALT})
    attributes["flags"] = {
        hashlib.sha256(b"datadog.feature-flags.flag-key.v1\0" + bytes.fromhex(SALT) + key.encode()).hexdigest(): flag
        for key, flag in attributes["flags"].items()
    }
    wire["version"] = 2
    wire["precomputed"]["response"] = json.dumps(response)
    return wire


@pytest.mark.parametrize("wire", [WIRE, encoded_wire()])
def test_precomputed_roundtrip_preserves_response_context_and_metadata(wire):
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.configuration_error is None
    assert configuration.precomputed_error is None
    assert configuration.precomputed is not None
    assert json.loads(configuration_to_string(configuration)) == wire
    assert configuration.precomputed.etag == "precomputed-fixture"
    assert configuration.precomputed.fetched_at == 1000
    with pytest.raises(FrozenInstanceError):
        configuration.precomputed.etag = "changed"
    with pytest.raises(TypeError):
        configuration.precomputed._attributes["flags"]["changed"] = {}
    assert "Datadog Flags" not in repr(configuration)


def test_context_helper_returns_a_detached_openfeature_context():
    configuration = configuration_from_string(json.dumps(WIRE))
    context = get_precomputed_context(configuration)
    assert context.targeting_key == "precomputed-user"
    assert context.attributes == {"plan": "pro", "platform": "python"}
    context.attributes["plan"] = "changed"
    assert get_precomputed_context(configuration).attributes["plan"] == "pro"


@pytest.mark.parametrize("context", [{}, {"nested": {"values": [False, 0, None]}}])
def test_empty_or_nested_context_is_preserved(context):
    wire = deepcopy(WIRE)
    wire["precomputed"]["context"] = context
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.precomputed is not None
    result = get_precomputed_context(configuration)
    assert result.targeting_key is None
    assert result.attributes == context
    if "nested" in context:
        result.attributes["nested"]["values"].append("mutated")
        assert get_precomputed_context(configuration).attributes == context


def test_absent_binding_is_not_an_empty_context():
    wire = deepcopy(WIRE)
    del wire["precomputed"]["context"]
    configuration = configuration_from_string(json.dumps(wire))
    assert get_precomputed_context(configuration) is None
    assert "context" not in json.loads(configuration_to_string(configuration))["precomputed"]
    assert get_precomputed_context(configuration_from_string('{"version":1}')) is None


@pytest.mark.parametrize("entry", [None, {}, {"response": 1}, {"response": "private-invalid"}])
def test_invalid_precomputed_sibling_does_not_discard_rules(entry):
    configuration = configuration_from_string(json.dumps({**RULES, "precomputed": entry}))
    assert configuration.rules is not None
    assert configuration.precomputed is None
    assert configuration.precomputed_error == "Precomputed configuration response could not be decoded"
    assert "private" not in repr(configuration)


def test_invalid_rules_sibling_does_not_discard_precomputed():
    configuration = configuration_from_string(json.dumps({**WIRE, "rules": {"response": "Cg=="}}))
    assert configuration.rules_error is not None
    assert configuration.precomputed is not None
    assert json.loads(configuration_to_string(configuration)) == WIRE


@pytest.mark.parametrize(
    "key, value",
    [
        ("context", None),
        ("context", []),
        ("context", {"targetingKey": 1}),
        ("fetchedAt", True),
        ("fetchedAt", float("inf")),
        ("etag", 1),
    ],
)
def test_invalid_entry_metadata_is_rejected(key, value):
    wire = deepcopy(WIRE)
    wire["precomputed"][key] = value
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.precomputed is None
    assert configuration.precomputed_error is not None or configuration.configuration_error is not None


@pytest.mark.parametrize(
    "key, value",
    [
        ("flags", []),
        ("createdAt", None),
        ("format", "RULES"),
        ("obfuscated", True),
        ("obfuscated", "true"),
        ("obfuscated", 0),
        ("obfuscated", None),
        ("obfuscation", {}),
        ("evaluation_options", []),
    ],
)
def test_invalid_response_is_rejected(key, value):
    wire = deepcopy(WIRE)
    response = json.loads(wire["precomputed"]["response"])
    response["data"]["attributes"][key] = value
    wire["precomputed"]["response"] = json.dumps(response)
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.precomputed is None
    assert configuration.precomputed_error is not None


@pytest.mark.parametrize(
    "field, value",
    [
        ("variationValue", "not-a-boolean"),
        ("doLog", 1),
        ("reason", "ERROR"),
        ("variationType", "unknown"),
        ("dependencyEvaluations", [{"flagKey": "dependency"}]),
        ("dependencyEvaluations", None),
    ],
)
def test_malformed_flags_are_isolated(field, value):
    wire = deepcopy(WIRE)
    response = json.loads(wire["precomputed"]["response"])
    response["data"]["attributes"]["flags"]["enabled"][field] = value
    wire["precomputed"]["response"] = json.dumps(response)
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.precomputed_error is None
    assert set(configuration.precomputed._flag_errors) == {"enabled"}
    assert json.loads(configuration_to_string(configuration)) == wire


@pytest.mark.parametrize("change", ["retrieval", "timestamp", "assignment", "binding"])
def test_semantic_identity_ignores_only_nonsemantic_changes(change):
    wire = deepcopy(WIRE)
    if change == "retrieval":
        wire["precomputed"].update(fetchedAt=999, etag="changed")
    elif change == "binding":
        wire["precomputed"]["context"]["plan"] = "free"
    else:
        response = json.loads(wire["precomputed"]["response"])
        attributes = response["data"]["attributes"]
        if change == "timestamp":
            attributes["createdAt"] = 123
        else:
            attributes["flags"]["enabled"]["variationValue"] = False
        wire["precomputed"]["response"] = json.dumps(response)
    original = configuration_from_string(json.dumps(WIRE)).precomputed
    updated = configuration_from_string(json.dumps(wire)).precomputed
    assert (original._identity == updated._identity) == (change in ("retrieval", "timestamp"))


def test_mixed_capabilities_roundtrip_independently():
    wire = {**WIRE, "rules": RULES["rules"]}
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.rules is not None
    assert configuration.precomputed is not None
    assert json.loads(configuration_to_string(configuration)) == wire


@pytest.mark.parametrize("encoded", [False, True])
def test_number_alias_is_supported(encoded):
    wire = encoded_wire() if encoded else deepcopy(WIRE)
    response = json.loads(wire["precomputed"]["response"])
    for flag in response["data"]["attributes"]["flags"].values():
        if flag["variationType"] == "integer":
            flag["variationType"] = "NUMBER"
    wire["precomputed"]["response"] = json.dumps(response)
    configuration = configuration_from_string(json.dumps(wire))
    assert configuration.precomputed._flag_errors == {}


def test_lookup_matches_shared_sha256_vectors_and_rejects_surrogates():
    wire = encoded_wire()
    response = json.loads(wire["precomputed"]["response"])
    response["data"]["attributes"]["obfuscation"]["salt"] = "000102030405060708090a0b0c0d0e0f"
    wire["precomputed"]["response"] = json.dumps(response)
    precomputed = configuration_from_string(json.dumps(wire)).precomputed
    # Shared with flagging-core and the edge encoder; not computed by the code under test.
    assert (
        precomputed._lookup_key("new-route-planner")
        == "a60479237ef2f69175bbe0bd581966d1583766941815dc1d414c883767795190"
    )
    assert precomputed._lookup_key("caf\u00e9") == "3bfa8c3c17c1b61035b98ecf14007cdf5cba5ce61a48e8cfb65f8106541892d3"
    assert precomputed._lookup_key("\ud800") is None
    assert configuration_from_string(json.dumps(WIRE)).precomputed._lookup_key("enabled") == "enabled"


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize("conflicting", [False, True])
def test_error_maps_are_preserved_but_conflicting_assignments_reject_capability(encoded, conflicting):
    wire = encoded_wire() if encoded else deepcopy(WIRE)
    response = json.loads(wire["precomputed"]["response"])
    attributes = response["data"]["attributes"]
    key = next(iter(attributes["flags"])) if conflicting else ("a" * 64 if encoded else "failed")
    attributes["flagEvaluationErrors"] = {key: {"reason": "ERROR", "errorCode": "GENERAL"}}
    wire["precomputed"]["response"] = json.dumps(response)
    configuration = configuration_from_string(json.dumps(wire))
    if conflicting:
        assert configuration.precomputed is None
        assert configuration.precomputed_error is not None
    else:
        assert set(configuration.precomputed._flag_errors) == {key}
        assert json.loads(configuration_to_string(configuration)) == wire


@pytest.mark.parametrize("literal", ["9007199254740993", "9007199254740993.0", "1e-999", "1e400"])
def test_numeric_source_is_retained_without_rewriting_wire(literal):
    wire = deepcopy(WIRE)
    wire["precomputed"]["response"] = wire["precomputed"]["response"].replace(
        '"variationValue":5', '"variationValue":' + literal
    )
    config = configuration_from_string(json.dumps(wire))
    assert config.precomputed._numeric_values["limit"] == Decimal(literal)
    assert json.loads(configuration_to_string(config)) == wire


def test_extreme_exponent_does_not_discard_healthy_flags_or_rules():
    wire = {**deepcopy(WIRE), "rules": RULES["rules"]}
    wire["precomputed"]["response"] = wire["precomputed"]["response"].replace(
        '"variationValue":5', '"variationValue":1e9999999999999999999'
    )
    config = configuration_from_string(json.dumps(wire))
    assert config.rules is not None
    assert config.precomputed is not None
    assert config.precomputed_error is None
    assert config.precomputed._flag_errors == {}
    assert config.precomputed._attributes["flags"]["enabled"]["variationValue"] is True
    assert json.loads(configuration_to_string(config)) == wire
