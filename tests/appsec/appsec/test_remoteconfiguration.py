import contextlib
import os
import time
from unittest import mock

import pytest

from ddtrace.appsec._capabilities import _appsec_rc_capabilities
from ddtrace.appsec._constants import APPSEC
from ddtrace.appsec._constants import DEFAULT
from ddtrace.appsec._processor import AppSecSpanProcessor
from ddtrace.appsec._remoteconfiguration import AppSecCallback
from ddtrace.appsec._remoteconfiguration import _update_asm_features
from ddtrace.appsec._remoteconfiguration import disable_appsec_rc
from ddtrace.appsec._remoteconfiguration import enable_appsec_rc
from ddtrace.appsec._utils import get_triggers
from ddtrace.contrib._events.subprocess import SubprocessCommandEvent
from ddtrace.contrib.internal.trace_utils import set_http_meta
from ddtrace.internal import core
from ddtrace.internal import telemetry
from ddtrace.internal.appsec import product as appsec_product
from ddtrace.internal.appsec.product import _disable_asm
from ddtrace.internal.appsec.product import _enable_asm
from ddtrace.internal.native import RemoteConfigProduct
from ddtrace.internal.products import ProductManager
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.telemetry.constants import TELEMETRY_APM_PRODUCT
from ddtrace.internal.utils.formats import asbool
import tests.appsec.rules as rules
from tests.appsec.utils import asm_context
from tests.appsec.utils import get_waf_addresses
from tests.utils import override_env
from tests.utils import override_global_config
from tests.utils import remote_config_build_payload as build_payload


@pytest.fixture
def appsec_callback():
    return AppSecCallback(_enable_asm, _disable_asm)


@pytest.fixture(autouse=True)
def patch_remoteconfig_poller_for_appsec(rc_poller):
    """Patch the global remoteconfig_poller with the test fixture for appsec tests."""
    with mock.patch("ddtrace.appsec._remoteconfiguration.remoteconfig_poller", rc_poller):
        yield


@pytest.mark.subprocess(env={"DD_APPSEC_RULES": ""})
def test_empty_appsec_rules_is_unset():
    from ddtrace.internal.settings.asm import config

    assert config._asm_static_rule_file is None


def _set_and_get_appsec_tags(tracer, check_client_id=False):
    with asm_context(tracer) as span:
        set_http_meta(
            span,
            {},
            raw_uri="http://example.com/.git",
            status_code="404",
            request_cookies={"cookie1": "im the cookie1"},
        )
    if check_client_id:
        assert span._local_root._get_str_attribute(APPSEC.RC_CLIENT_ID)
    return get_triggers(span)


def test_appsec_callback_uses_injected_lifecycle(rc_poller):
    enable_asm = mock.Mock()
    disable_asm = mock.Mock()
    callback = AppSecCallback(enable_asm, disable_asm)

    with mock.patch("ddtrace.appsec._remoteconfiguration._process_asm_features") as process_asm_features:
        callback([build_payload("ASM_FEATURES", {"asm": {"enabled": True}}, "config")])

    process_asm_features.assert_called_once()
    assert process_asm_features.call_args.kwargs["enable_asm"] is enable_asm
    assert process_asm_features.call_args.kwargs["disable_asm"] is disable_asm


def test_appsec_product_wires_remote_configuration():
    from ddtrace.internal.appsec import product

    with (
        mock.patch.object(product.config, "_asm_enabled", False),
        mock.patch.object(product.config, "_asm_can_be_enabled", False),
        mock.patch.object(product.config, "_asm_rc_enabled", True),
        mock.patch("ddtrace.appsec._remoteconfiguration.enable_appsec_rc") as enable_rc,
    ):
        product.start()

        callback = enable_rc.call_args.args[0]
        assert callback._enable_asm is product._enable_asm
        assert callback._disable_asm is product._disable_asm


@pytest.mark.xfail(
    reason="DD_REMOTE_CONFIGURATION_ENABLED is disabled by the shared test environment, "
    "this is not the default behavior for users"
)
def test_rc_enabled_by_default(tracer):
    # TODO: remove this xfail or refactor the test when the shared environment no longer disables remote config
    result = _set_and_get_appsec_tags(tracer)
    assert result is None
    assert asm_config._asm_can_be_enabled


def test_rc_activate_is_active_and_get_processor_tags(tracer, rc_poller, appsec_callback):
    with override_global_config(dict(_remote_config_enabled=True, _ep_enabled=True)):
        assert not core.has_listeners(SubprocessCommandEvent.event_name)

        enable_config = build_payload("ASM_FEATURES", {"asm": {"enabled": True}}, "config")
        appsec_callback([enable_config])
        assert AppSecSpanProcessor._instance
        assert _set_and_get_appsec_tags(tracer)
        assert core.has_listeners(SubprocessCommandEvent.event_name)

        disable_config = build_payload("ASM_FEATURES", None, "config")
        appsec_callback([disable_config])
        result = _set_and_get_appsec_tags(tracer)
        assert result is None
        assert AppSecSpanProcessor._instance is None
        assert not core.has_listeners(SubprocessCommandEvent.event_name)

        appsec_callback([enable_config])
        assert AppSecSpanProcessor._instance
        assert _set_and_get_appsec_tags(tracer)
        assert core.has_listeners(SubprocessCommandEvent.event_name)


@pytest.mark.parametrize(
    "appsec_enabled, rc_value",
    [
        ("", True),
        ("true", True),
        ("true", False),
    ],
)
def test_rc_activation_states_on(tracer, appsec_enabled, rc_value, rc_poller, appsec_callback):
    with (
        override_env({APPSEC.ENV: appsec_enabled} if appsec_enabled else {}),
        override_global_config(dict(_asm_enabled=asbool(appsec_enabled), _remote_config_enabled=True)),
    ):
        if appsec_enabled:
            tracer.configure(appsec_enabled=asbool(appsec_enabled))
        rc_config = build_payload("ASM_FEATURES", {"asm": {"enabled": rc_value}}, "config")
        appsec_callback([rc_config])
        result = _set_and_get_appsec_tags(tracer)
        assert result


@pytest.mark.parametrize(
    "appsec_enabled, rc_value",
    [
        ("", False),
        ("false", False),
        ("false", True),
    ],
)
def test_rc_activation_states_off(tracer, appsec_enabled, rc_value, rc_poller, appsec_callback):
    with override_env({APPSEC.ENV: appsec_enabled}):
        if appsec_enabled == "":
            del os.environ[APPSEC.ENV]
        with override_global_config(dict(_asm_enabled=True)):
            tracer.configure(appsec_enabled=asbool(appsec_enabled))

            rc_configs = [build_payload("ASM_FEATURES", {"asm": {"enabled": True}}, "config")]
            if rc_value is False:
                rc_configs = []

            appsec_callback(rc_configs)
            result = _set_and_get_appsec_tags(tracer)
            assert result is None


@pytest.mark.parametrize(
    "rc_enabled, appsec_enabled, capability",
    [
        (True, "true", "DC+B5wP8"),  # All capabilities except ASM_ACTIVATION
        (False, "true", ""),
        (True, "false", "gAAAAA=="),
        (False, "false", ""),
        (True, "", "gAAAAg=="),  # ASM_ACTIVATION
        (False, "", ""),
    ],
)
def test_rc_capabilities(rc_enabled, appsec_enabled, capability, tracer):
    env = {}
    config = {}
    tracer.configure(appsec_enabled=False)
    if appsec_enabled:
        env[APPSEC.ENV] = appsec_enabled
        config["appsec_enabled"] = asbool(appsec_enabled)
    with override_env(env):
        with override_global_config(dict(_remote_config_enabled=rc_enabled)):
            tracer.configure(**config)
            assert _appsec_rc_capabilities() == capability


@pytest.mark.parametrize(
    "env_rules, expected",
    [
        ({}, "DC+B5wP+"),  # All capabilities
        ({"_asm_static_rule_file": DEFAULT.RULES}, "gAAAAg=="),  # Only ASM_FEATURES
    ],
)
def test_rc_activation_capabilities(tracer, rc_poller, env_rules, expected, appsec_callback):
    global_config = dict(_asm_enabled=False, _remote_config_enabled=True)
    global_config.update(env_rules)
    with override_global_config(global_config):
        rc_configs = [build_payload("ASM_FEATURES", {"asm": {"enabled": True}}, "config")]
        # flaky test
        # assert not rc_poller._worker

        appsec_callback(rc_configs)

        assert _appsec_rc_capabilities() == expected


def test_rc_capabilities_updated_after_one_click_activation(tracer, rc_poller, appsec_callback):
    """Regression test: advertised capabilities must follow one-click ASM activation/deactivation.

    Capabilities are registered once (while AppSec is still disabled for a remotely-activated
    service). The client must re-advertise blocking/RASP once ASM is turned on and drop
    them again when it is turned off, otherwise the backend reports "UPDATE REQUIRED" for
    blocking even though it is functional. This exercises the appsec wiring
    (AppSecCallback -> update_capabilities(_ALL_ASM_CAPABILITIES, _rc_capabilities()));
    the replace-within-mask mechanics themselves are covered by the native RC tests.
    """
    from ddtrace.appsec._capabilities import _ALL_ASM_BLOCKING
    from ddtrace.appsec._capabilities import _rc_capabilities
    from ddtrace.internal.native import RemoteConfigCapabilities as Cap

    def advertised():
        # The native adapter buffers the capabilities it advertises to the agent as a
        # list of RemoteConfigCapabilities; a set makes membership assertions order-safe.
        return set(rc_poller._client._capability_values)

    enable_config = [build_payload("ASM_FEATURES", {"asm": {"enabled": True}}, "config")]
    disable_config = [build_payload("ASM_FEATURES", {"asm": {}}, "config")]

    with override_global_config(dict(_remote_config_enabled=True, _asm_enabled=False, _asm_can_be_enabled=True)):
        enable_appsec_rc(appsec_callback)

        # AppSec is not enabled yet (remote activation pending): activation only, no blocking.
        assert Cap.AsmActivation in advertised()
        assert advertised().isdisjoint(_ALL_ASM_BLOCKING)

        # One-click activation: blocking (and RASP) capabilities must now be advertised.
        appsec_callback(enable_config)
        assert asm_config._asm_enabled
        assert set(_ALL_ASM_BLOCKING) <= advertised()
        assert advertised() == set(_rc_capabilities())

        # One-click deactivation: blocking capabilities must be dropped again.
        appsec_callback(disable_config)
        assert not asm_config._asm_enabled
        assert Cap.AsmActivation in advertised()
        assert advertised().isdisjoint(_ALL_ASM_BLOCKING)
        assert advertised() == set(_rc_capabilities())

    disable_appsec_rc()


def test_rc_activation_validate_products(tracer, rc_poller, appsec_callback):
    with override_global_config(dict(_asm_enabled=False, _remote_config_enabled=True, api_version="v0.4")):
        assert not rc_poller._worker

        enable_appsec_rc(appsec_callback)

        assert rc_poller._client._product_callbacks[RemoteConfigProduct.AsmFeatures]
    disable_appsec_rc()


def test_rc_activation_validate_client_id(tracer, rc_poller, appsec_callback):
    with override_global_config(dict(_asm_enabled=True, _remote_config_enabled=True, api_version="v0.4")):
        tracer.configure(appsec_enabled=True)
        enable_appsec_rc(appsec_callback)
        _set_and_get_appsec_tags(tracer, True)
    disable_appsec_rc()


@pytest.mark.parametrize(
    "env_rules, expected",
    [
        ({"_asm_can_be_enabled": True}, True),  # All capabilities
        ({"_asm_static_rule_file": DEFAULT.RULES, "_asm_can_be_enabled": False}, False),  # Only ASM_FEATURES
    ],
)
@pytest.mark.parametrize(
    "enable_config_content, disable_config_content",
    [
        ({"asm": {"enabled": True}}, {"asm": {}}),
        (
            {"asm": {"enabled": True}, "data": [{"id": 1}]},
            {"asm": {}, "data": [{"id": 1}]},
        ),  # additional data in the same product should not change the result
        (
            {"asm": {"enabled": True, "data": 0}},
            {"asm": {"data": 0}},
        ),  # additional data in the same config should not change the result
    ],
)
def test_rc_activation_check_asm_features_product_disables_rest_of_products(
    tracer, rc_poller, env_rules, expected, enable_config_content, disable_config_content, appsec_callback
):
    global_config = dict(_remote_config_enabled=True, _asm_enabled=True)
    global_config.update(env_rules)
    from ddtrace.internal.remoteconfig.client import config as rc_config

    rc_config.skip_shutdown = False
    empty_config = []
    enable_config = [build_payload("ASM_FEATURES", enable_config_content, "config")]
    disable_config = [build_payload("ASM_FEATURES", disable_config_content, "config")]
    with override_global_config(global_config):
        tracer.configure(appsec_enabled=True)
        enable_appsec_rc(appsec_callback)
        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmData)) is expected
        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.Asm)) is expected
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)

        # sending nothing should not change anything (configuration is the same)
        appsec_callback(empty_config)

        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmData)) is expected
        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.Asm)) is expected
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)

        # sending empty config for asm should disable asm (meaning asm was deleted)
        appsec_callback(disable_config)

        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmData) is None
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.Asm) is None
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)

        # sending nothing should not change anything (configuration is the same)
        appsec_callback(empty_config)
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmData) is None
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.Asm) is None
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)

        # sending config should enable asm again
        appsec_callback(enable_config)
        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmData)) is expected
        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.Asm)) is expected
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)

    disable_appsec_rc()


@pytest.mark.parametrize("auto_user", [True, False])
def test_rc_activation_with_auto_user_appsec_fixed(tracer, rc_poller, auto_user, appsec_callback):
    with (
        override_env({APPSEC.ENV: "true"}),
        override_global_config(
            dict(
                _remote_config_enabled=True,
                _asm_enabled=True,
                _auto_user_instrumentation_enabled=auto_user,
                api_version="v0.4",
            )
        ),
    ):
        tracer.configure(appsec_enabled=True)
        enable_appsec_rc(appsec_callback)

        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmData)
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.Asm)
        assert bool(rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)) == auto_user

    disable_appsec_rc()


def test_rc_asm_features_activation_keeps_rule_products_when_appsec_env_enabled(tracer, rc_poller, appsec_callback):
    """DD_APPSEC_ENABLED=true wins over remote activation, so the asm key must not unsubscribe the rule products."""

    def rule_products_registered():
        return {
            bool(rc_poller._client._product_callbacks.get(product))
            for product in (RemoteConfigProduct.AsmData, RemoteConfigProduct.Asm, RemoteConfigProduct.AsmDd)
        }

    with (
        override_env({APPSEC.ENV: "true"}),
        override_global_config(
            dict(
                _remote_config_enabled=True,
                _asm_enabled=True,
                _auto_user_instrumentation_enabled=True,
                api_version="v0.4",
            )
        ),
    ):
        tracer.configure(appsec_enabled=True)
        enable_appsec_rc(appsec_callback)
        # ASM_FEATURES stays subscribed for the login tracking mode.
        assert rc_poller._client._product_callbacks.get(RemoteConfigProduct.AsmFeatures)
        assert rule_products_registered() == {True}

        features = {"asm": {"enabled": False}, "auto_user_instrum": {"mode": "anonymization"}}
        appsec_callback([build_payload("ASM_FEATURES", features, "config")])
        assert asm_config._asm_enabled
        assert rule_products_registered() == {True}

        # Removing the config resets the asm key to disabled, which must not unsubscribe them either.
        appsec_callback([build_payload("ASM_FEATURES", None, "config")])
        assert asm_config._asm_enabled
        assert rule_products_registered() == {True}

    disable_appsec_rc()


@pytest.mark.parametrize(
    "replacement, expected",
    [
        (None, {"asm": {"enabled": False}, "auto_user_instrum": {"mode": None}}),
        ({"asm": {"enabled": True}}, {"asm": {"enabled": True}, "auto_user_instrum": {"mode": None}}),
        (
            {"auto_user_instrum": {"mode": "disabled"}},
            {"asm": {"enabled": False}, "auto_user_instrum": {"mode": "disabled"}},
        ),
    ],
)
def test_update_asm_features_resets_removed_keys(replacement, expected):
    cache = {}
    combined = {"asm": {"enabled": True}, "auto_user_instrum": {"mode": "anonymization"}}
    _update_asm_features([build_payload("ASM_FEATURES", combined, "config")], cache)

    update = build_payload("ASM_FEATURES", replacement, "config")
    assert _update_asm_features([update], cache) == expected
    assert cache == ({} if replacement is None else {update.path: replacement})


def test_update_asm_features_removal_restores_last_delivered_surviving_values():
    cache = {}

    def deliver(path, content):
        return _update_asm_features([build_payload("ASM_FEATURES", content, path)], cache)

    deliver("first", {"asm": {"enabled": True}})
    deliver("second", {"auto_user_instrum": {"mode": "identification"}})
    refreshed = {"asm": {"enabled": True}, "auto_user_instrum": {"mode": "anonymization"}}
    deliver("first", refreshed)
    deliver("combined", {"asm": {"enabled": False}, "auto_user_instrum": {"mode": "disabled"}})

    assert deliver("combined", None) == refreshed
    assert deliver("second", None) == {"auto_user_instrum": refreshed["auto_user_instrum"]}
    assert deliver("second", None) == {}


def test_rc_removal_of_combined_asm_features_restores_local_user_event_mode():
    callback = AppSecCallback(mock.Mock(), mock.Mock())
    combined = {"asm": {"enabled": True}, "auto_user_instrum": {"mode": "anonymization"}}
    with mock.patch.multiple(
        asm_config,
        _asm_enabled=True,
        _asm_can_be_enabled=False,
        _auto_user_instrumentation_enabled=True,
        _auto_user_instrumentation_local_mode="identification",
        _auto_user_instrumentation_rc_mode=None,
    ):
        callback([build_payload("ASM_FEATURES", combined, "config")])
        assert asm_config._user_event_mode == "anonymization"

        callback([build_payload("ASM_FEATURES", None, "config")])
        assert asm_config._user_event_mode == "identification"


def test_rc_activation_ip_blocking_data(tracer, rc_poller, appsec_callback):
    with override_global_config({"_asm_enabled": True}):
        rc_config = {
            "rules_data": [
                {
                    "data": [{"expiration": 1755346879, "value": "user8"}],
                    "id": "blocked_users",
                    "type": "data_with_expiration",
                },
                {
                    "data": [
                        {"value": "8.8.4.4"},
                    ],
                    "id": "blocked_ips",
                    "type": "ip_with_expiration",
                },
            ]
        }
        assert rc_poller.status == ServiceStatus.STOPPED

        appsec_callback([build_payload("ASM_DATA", rc_config, "data")])
        with asm_context(tracer, ip_addr="8.8.4.4") as span:
            set_http_meta(
                span,
                rules.Config(),
            )
        assert get_triggers(span)
        assert get_waf_addresses("http.request.remote_ip") == "8.8.4.4"


def test_rc_activation_ip_blocking_data_expired(tracer, rc_poller, appsec_callback):
    with override_env({APPSEC.ENV: "true"}), override_global_config({}):
        tracer.configure(appsec_enabled=True)
        rc_config = {
            "rules_data": [
                {
                    "data": [
                        {"expiration": int(time.time()) - 10000, "value": "8.8.4.4"},
                    ],
                    "id": "blocked_ips",
                    "type": "ip_with_expiration",
                },
            ]
        }

        assert rc_poller.status == ServiceStatus.STOPPED

        appsec_callback([build_payload("ASM_DATA", rc_config, "data")])

        with asm_context(tracer, ip_addr="8.8.4.4") as span:
            set_http_meta(
                span,
                rules.Config(),
            )
        assert get_triggers(span) is None


def test_rc_activation_ip_blocking_data_not_expired(tracer, rc_poller, appsec_callback):
    with override_global_config({"_asm_enabled": True}):
        rc_config = {
            "rules_data": [
                {
                    "data": [
                        {"expiration": int(time.time()) + 10000, "value": "8.8.4.4"},
                    ],
                    "id": "blocked_ips",
                    "type": "ip_with_expiration",
                },
            ]
        }

        assert rc_poller.status == ServiceStatus.STOPPED

        appsec_callback([build_payload("ASM_DATA", rc_config, "data")])

        with asm_context(tracer, ip_addr="8.8.4.4") as span:
            set_http_meta(
                span,
                rules.Config(),
            )
        assert get_triggers(span)
        assert get_waf_addresses("http.request.remote_ip") == "8.8.4.4"


@contextlib.contextmanager
def _record_product_activated():
    """Record product telemetry reports from every telemetry_writer binding."""
    # The shared telemetry_writer fixture replaces the package-level writer, so a module's import-time binding
    # can be a different instance; patch both so every emitter is observed regardless of test order.
    product_activated = mock.Mock()
    with (
        mock.patch("ddtrace.internal.products.telemetry_writer.product_activated", product_activated),
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.product_activated", product_activated),
    ):
        yield product_activated


@pytest.mark.parametrize("asm_enabled", [False, True])
def test_rc_activation_does_not_report_appsec_product(tracer, rc_poller, appsec_callback, asm_enabled):
    """Registering RC listeners never reports AppSec state; the product manager reports it after start()."""
    with override_global_config(
        dict(_asm_enabled=asm_enabled, _asm_can_be_enabled=not asm_enabled, _remote_config_enabled=True)
    ):
        with _record_product_activated() as product_activated:
            enable_appsec_rc(appsec_callback)

            assert rc_poller._client._product_callbacks[RemoteConfigProduct.AsmFeatures]
            product_activated.assert_not_called()

    disable_appsec_rc()


def test_enable_asm_reports_telemetry():
    with (
        mock.patch.object(asm_config, "_asm_enabled", False),
        mock.patch.object(asm_config, "_asm_can_be_enabled", True),
        mock.patch("ddtrace.appsec._listeners.load_appsec", return_value=True) as load_appsec,
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.product_activated") as product_activated,
    ):
        _enable_asm()

    load_appsec.assert_called_once_with(reconfigure_tracer=True, origin=APPSEC.ENABLED_ORIGIN_RC)
    product_activated.assert_called_once_with(TELEMETRY_APM_PRODUCT.APPSEC, True)


def test_disable_asm_reports_telemetry():
    def disable_appsec(*, reconfigure_tracer):
        assert reconfigure_tracer is True
        asm_config._asm_enabled = False

    with (
        mock.patch.object(asm_config, "_asm_enabled", True),
        mock.patch("ddtrace.appsec._listeners.disable_appsec", side_effect=disable_appsec),
        mock.patch("ddtrace.internal.telemetry.telemetry_writer.product_activated") as product_activated,
    ):
        _disable_asm()

    product_activated.assert_called_once_with(TELEMETRY_APM_PRODUCT.APPSEC, False)


def _start_appsec_product():
    """Run the real product manager start pass and return every AppSec telemetry report, from any emitter."""
    # A disabled stub satisfies the remote-configuration requirement so AppSec is not dropped from the ordering.
    remote_configuration = mock.Mock(requires=[], enabled=mock.Mock(return_value=False))

    manager = ProductManager()
    manager.__products__ = {"remote-configuration": remote_configuration, "appsec": appsec_product}
    with _record_product_activated() as product_activated:
        try:
            manager.start_products()
        finally:
            disable_appsec_rc()
    return [c.args for c in product_activated.call_args_list]


def test_product_start_reports_appsec_inactive_when_only_rc_eligible():
    """Regression test for APPSEC-70508: one-click eligibility must not report AppSec as enabled."""
    with (
        mock.patch.object(asm_config, "_asm_enabled", False),
        mock.patch.object(asm_config, "_asm_can_be_enabled", True),
        mock.patch.object(asm_config, "_asm_rc_enabled", True),
        mock.patch("ddtrace.appsec._listeners.load_common_appsec_modules"),
        mock.patch("ddtrace.appsec._listeners.load_appsec") as load_appsec,
    ):
        calls = _start_appsec_product()

    load_appsec.assert_not_called()
    assert calls == [(TELEMETRY_APM_PRODUCT.APPSEC, False)]


@pytest.mark.parametrize("rc_enabled", [False, True])
def test_product_start_reports_appsec_active_when_enabled(rc_enabled):
    with (
        mock.patch.object(asm_config, "_asm_enabled", True),
        mock.patch.object(asm_config, "_asm_can_be_enabled", False),
        mock.patch.object(asm_config, "_asm_rc_enabled", rc_enabled),
        mock.patch("ddtrace.appsec._listeners.load_common_appsec_modules"),
        mock.patch("ddtrace.appsec._listeners.load_appsec") as load_appsec,
    ):
        calls = _start_appsec_product()

    load_appsec.assert_called_once_with(reconfigure_tracer=False)
    assert calls == [(TELEMETRY_APM_PRODUCT.APPSEC, True)]


def test_product_start_reports_appsec_inactive_when_load_aborts():
    """A libddwaf load failure during start() must not be overwritten by a later enabled report."""

    def abort_load(**kwargs):
        # Mirror the telemetry side of _abort_appsec without its irreversible global teardown.
        telemetry.telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.APPSEC, False)
        asm_config._asm_enabled = False

    with (
        mock.patch.object(asm_config, "_asm_enabled", True),
        mock.patch.object(asm_config, "_asm_can_be_enabled", False),
        mock.patch.object(asm_config, "_asm_rc_enabled", True),
        mock.patch("ddtrace.appsec._listeners.load_common_appsec_modules"),
        mock.patch("ddtrace.appsec._listeners.load_appsec", side_effect=abort_load),
    ):
        calls = _start_appsec_product()

    assert calls
    assert all(call == (TELEMETRY_APM_PRODUCT.APPSEC, False) for call in calls)


def test_product_start_does_not_report_appsec_when_start_fails():
    """If start() raises after RC registration, AppSec must not be left reported as enabled."""
    with (
        mock.patch.object(asm_config, "_asm_enabled", True),
        mock.patch.object(asm_config, "_asm_can_be_enabled", False),
        mock.patch.object(asm_config, "_asm_rc_enabled", True),
        mock.patch("ddtrace.appsec._listeners.load_common_appsec_modules"),
        mock.patch("ddtrace.appsec._listeners.load_appsec", side_effect=RuntimeError("boom")),
    ):
        calls = _start_appsec_product()

    assert calls == []


def test_product_start_applies_rule_update_delivered_on_rc_registration():
    """A rule update delivered as soon as the RC products are registered must reach the WAF.

    The first remote config response can arrive before product start returns. The update is
    acknowledged either way, so a dropped update is never delivered again.
    """
    from ddtrace.appsec import _listeners

    was_enabled = asm_config._asm_enabled
    _listeners.disable_appsec()

    def enable_rc_and_deliver(callback):
        callback([build_payload("ASM_DD", {"rules": []}, "rules")])

    try:
        with (
            mock.patch.object(asm_config, "_asm_enabled", True),
            mock.patch.object(asm_config, "_asm_can_be_enabled", False),
            mock.patch.object(asm_config, "_asm_rc_enabled", True),
            mock.patch.object(asm_config, "_asm_static_rule_file", None),
            mock.patch("ddtrace.appsec._listeners.load_common_appsec_modules"),
            mock.patch("ddtrace.appsec._remoteconfiguration.enable_appsec_rc", side_effect=enable_rc_and_deliver),
            mock.patch.object(AppSecSpanProcessor, "_update_rules", autospec=True) as update_rules,
        ):
            _start_appsec_product()
    finally:
        _listeners.disable_appsec()
        if was_enabled:
            _listeners.load_appsec()

    update_rules.assert_called_once()
    _, removals, updates = update_rules.call_args.args
    assert removals == []
    assert [(product, path) for product, path, _ in updates] == [("ASM_DD", "Datadog/1/ASM_DD/rules")]


def test_product_start_enables_rc_when_load_appsec_raises():
    """ASM_FEATURES settings, such as the login tracking mode, still apply when loading raises."""
    with (
        mock.patch.object(asm_config, "_asm_enabled", True),
        mock.patch.object(asm_config, "_asm_can_be_enabled", False),
        mock.patch.object(asm_config, "_asm_rc_enabled", True),
        mock.patch("ddtrace.appsec._listeners.load_common_appsec_modules"),
        mock.patch("ddtrace.appsec._listeners.load_appsec", side_effect=OSError("unreadable rules file")),
        mock.patch("ddtrace.appsec._remoteconfiguration.enable_appsec_rc") as enable_rc,
    ):
        calls = _start_appsec_product()

    enable_rc.assert_called_once()
    assert isinstance(enable_rc.call_args.args[0], AppSecCallback)
    assert calls == []
