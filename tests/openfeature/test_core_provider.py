from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEvent
from openfeature.exception import ErrorCode
from openfeature.provider import ProviderStatus
import pytest

from ddtrace.internal.native._native import ffe
from ddtrace.internal.openfeature import _core_provider
from ddtrace.openfeature import DatadogCoreProvider
from ddtrace.openfeature import DataDogProvider
from ddtrace.openfeature import configuration_from_string


WIRES = json.loads((Path(__file__).parent / "fixtures" / "portable-rules.json").read_text())
US = EvaluationContext(targeting_key="us", attributes={"country": "US"})
FR = EvaluationContext(targeting_key="fr", attributes={"country": "FR"})


def provider(name="initial", **kwargs):
    return DatadogCoreProvider(configuration_from_string(json.dumps(WIRES[name])), **kwargs)


def test_public_provider_names_preserve_brand_and_existing_api():
    assert DatadogCoreProvider is _core_provider.DatadogCoreProvider
    assert DatadogCoreProvider.__name__ == "DatadogCoreProvider"
    assert DataDogProvider.__name__ == "DataDogProvider"


def test_ready_from_local_configuration_without_default_hooks():
    value = provider()
    register = getattr(api, "set_provider_and_wait", api.set_provider)
    register(value, domain="portable")
    try:
        client = api.get_client("portable")
        assert client.get_provider_status() == ProviderStatus.READY
        assert client.get_boolean_value("test-flag", False, US) is True
        assert value.get_provider_hooks() == []
    finally:
        api.shutdown()


def test_concurrent_contexts_do_not_share_subject_state():
    value = provider()
    contexts = [US, FR] * 20
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(lambda context: value.resolve_boolean_details("test-flag", False, context), contexts)
        )
    assert [result.value for result in results] == [True, False] * 20
    assert all(result.error_code is None for result in results)


def test_replacement_and_instances_are_independent():
    first, second = provider(), provider("replacement")
    assert first.resolve_boolean_details("test-flag", False, US).value is True
    assert second.resolve_boolean_details("test-flag", True, US).value is False
    first.set_configuration(second.get_configuration())
    assert first.resolve_boolean_details("test-flag", True, US).value is False
    second.set_configuration(configuration_from_string(json.dumps(WIRES["initial"])))
    assert first.resolve_boolean_details("test-flag", True, US).value is False
    assert second.resolve_boolean_details("test-flag", False, US).value is True


def test_change_event_observes_published_configuration():
    value = provider()
    observed = []
    value.attach(lambda *_: observed.append(value.resolve_boolean_details("test-flag", True, US).value))
    value.set_configuration(provider("replacement").get_configuration())
    assert observed == [False]


def test_async_resolution_uses_the_same_local_snapshot():
    import asyncio

    result = asyncio.run(provider().resolve_boolean_details_async("test-flag", False, US))
    assert result.value is True
    assert result.error_code is None


@pytest.mark.parametrize(
    "wire", ["private-invalid", '{"version":999}', '{"version":1}', '{"version":1,"rules":{"response":"Cg=="}}']
)
def test_invalid_replacement_keeps_last_configuration(wire, monkeypatch):
    value = provider()
    before = value.get_configuration()
    register = getattr(api, "set_provider_and_wait", api.set_provider)
    register(value, domain="portable-rejected-replacement")
    client = api.get_client("portable-rejected-replacement")
    errors = Mock()
    observed = []
    published = Event()
    emitted_errors = Mock(wraps=value.emit_provider_error)
    emitted_changes = Mock(wraps=value.emit_provider_configuration_changed)
    monkeypatch.setattr(value, "emit_provider_error", emitted_errors)
    monkeypatch.setattr(value, "emit_provider_configuration_changed", emitted_changes)

    def on_change(_):
        observed.append(client.get_boolean_value("test-flag", True, US))
        published.set()

    client.add_handler(ProviderEvent.PROVIDER_ERROR, errors)
    client.add_handler(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED, on_change)
    try:
        with pytest.raises(ValueError):
            value.set_configuration(configuration_from_string(wire))
        assert value.get_configuration() is before
        assert client.get_provider_status() == ProviderStatus.READY
        assert client.get_boolean_value("test-flag", False, US) is True
        errors.assert_not_called()
        emitted_errors.assert_not_called()
        emitted_changes.assert_not_called()
        assert observed == []

        value.set_configuration(provider("replacement").get_configuration())
        assert published.wait(2), "Configuration-changed handler was not called"
        assert client.get_provider_status() == ProviderStatus.READY
        assert observed == [False]
        errors.assert_not_called()
        emitted_errors.assert_not_called()
        emitted_changes.assert_called_once()
    finally:
        api.shutdown()


def test_evaluation_errors_are_typed_and_sanitized():
    value = provider()
    missing = value.resolve_boolean_details("private-missing-flag", False, US)
    wrong = value.resolve_string_details("test-flag", "fallback", US)
    assert missing.value is False
    assert missing.error_code == ErrorCode.FLAG_NOT_FOUND
    assert "private" not in missing.error_message
    assert wrong.value == "fallback"
    assert wrong.error_code == ErrorCode.TYPE_MISMATCH


def test_shutdown_does_not_own_supplied_hooks():
    hook = Mock()
    hooks = [hook]
    value = provider(hooks=hooks)
    hooks.clear()
    assert value.get_provider_hooks() == [hook]
    value.get_provider_hooks().clear()
    assert value.get_provider_hooks() == [hook]
    value.shutdown()
    value.shutdown()
    hook.shutdown.assert_not_called()
    assert value.resolve_boolean_details("test-flag", False, US).error_code == ErrorCode.PROVIDER_NOT_READY
    with pytest.raises(RuntimeError):
        value.set_configuration(provider().get_configuration())


@pytest.mark.parametrize(
    "method,expected,default,result_value",
    [
        ("resolve_integer_details", ffe.FlagType.Integer, 0, 42),
        ("resolve_float_details", ffe.FlagType.Float, 0.0, 1.5),
        ("resolve_object_details", ffe.FlagType.Object, {}, {"enabled": True}),
        ("resolve_object_details", ffe.FlagType.Object, {}, None),
    ],
)
def test_typed_resolvers_dispatch_without_coercion(monkeypatch, method, expected, default, result_value):
    value = provider()
    result = SimpleNamespace(
        error_code=None,
        value=result_value,
        variant="assigned",
        reason=ffe.Reason.Static,
        allocation_key=None,
        do_log=False,
        serial_id=None,
        features={},
    )
    resolver = Mock(return_value=result)
    monkeypatch.setattr(_core_provider, "resolve_flag", resolver)
    details = getattr(value, method)("typed", default, US)
    assert details.error_code is None
    assert details.value == result_value
    assert type(details.value) is type(result_value)
    resolver.assert_called_once_with(value.get_configuration().rules._native, "typed", US, expected)


def test_resolution_metadata_binds_the_active_semantic_configuration():
    value = provider()
    first = value.resolve_boolean_details("test-flag", False, US).flag_metadata
    assert first._dd_configuration_identity == value.get_configuration().rules._identity
    value.set_configuration(provider("replacement").get_configuration())
    second = value.resolve_boolean_details("test-flag", False, US).flag_metadata
    assert first._dd_configuration_identity != second._dd_configuration_identity
