from unittest.mock import patch

import pytest

import ddtrace.debugging._products.code_origin.span as co_product
from ddtrace.debugging._products.code_origin.span import APMCapabilities
from ddtrace.debugging._products.code_origin.span import apm_tracing_rc
from ddtrace.debugging._products.code_origin.span import enabled
from ddtrace.debugging._products.code_origin.span import post_preload
from ddtrace.debugging._products.code_origin.span import restart
from ddtrace.internal.native import RemoteConfigCapabilities
from ddtrace.internal.settings._core import ValueSource


def test_post_preload_is_noop():
    assert post_preload() is None


def test_restart_is_noop():
    assert restart() is None
    assert restart(join=True) is None


@pytest.mark.subprocess
def test_start_enables_processor():
    from unittest.mock import patch

    with patch("ddtrace.debugging._origin.span.SpanCodeOriginProcessorEntry") as mock_proc:
        import ddtrace.debugging._products.code_origin.span as co_product
        from ddtrace.debugging._products.code_origin.span import ProductState

        assert co_product.state is ProductState.STOPPED

        co_product.start()
        mock_proc.enable.assert_called_once()
        assert co_product.state is ProductState.STARTED


@pytest.mark.subprocess
def test_stop_disables_started_processor():
    from unittest.mock import patch

    with patch("ddtrace.debugging._origin.span.SpanCodeOriginProcessorEntry") as mock_proc:
        import ddtrace.debugging._products.code_origin.span as co_product
        from ddtrace.debugging._products.code_origin.span import ProductState

        co_product.start()
        co_product.stop()
        mock_proc.disable.assert_called_once()
        assert co_product.state is ProductState.STOPPED

        # Stopping again has nothing to tear down
        co_product.stop()
        mock_proc.disable.assert_called_once()


@pytest.mark.subprocess(env={"DD_CODE_ORIGIN_FOR_SPANS_ENABLED": "false"})
def test_stop_does_not_load_processor_when_never_started():
    import sys

    from ddtrace.debugging._products.code_origin.span import apm_tracing_rc
    from ddtrace.debugging._products.code_origin.span import stop

    processor = "ddtrace.debugging._origin.span"
    assert processor not in sys.modules

    stop()
    # An update without the code origin key falls back to the local config, which is disabled
    apm_tracing_rc({}, None)

    assert processor not in sys.modules


@pytest.mark.subprocess
def test_core_event_handler_service_entrypoint_instruments_view():
    """Module-level listener for service_entrypoint.patch calls instrument_view."""
    from unittest.mock import MagicMock
    from unittest.mock import patch

    import ddtrace.debugging._products.code_origin.span  # noqa: F401 — registers the listener
    from ddtrace.internal import core

    f = MagicMock()
    with patch("ddtrace.debugging._origin.span.SpanCodeOriginProcessorEntry") as mock_proc:
        core.dispatch("service_entrypoint.patch", (f,))
        mock_proc.instrument_view.assert_called_with(f)


@pytest.mark.subprocess
def test_core_event_handler_tracer_wrap_instruments_view():
    """Module-level listener for tracer.wrap calls instrument_view."""
    from unittest.mock import MagicMock
    from unittest.mock import patch

    import ddtrace.debugging._products.code_origin.span  # noqa: F401 — registers the listener
    from ddtrace.internal import core

    f = MagicMock()
    with patch("ddtrace.debugging._origin.span.SpanCodeOriginProcessorEntry") as mock_proc:
        core.dispatch("tracer.wrap", (f,))
        mock_proc.instrument_view.assert_called_with(f)


def test_enabled_span_enabled_by_default():
    """enabled() returns True when config.span.enabled is True (the default)."""
    from ddtrace.internal.settings.code_origin import config

    with patch.object(config.span, "enabled", True):
        assert enabled() is True


def test_enabled_span_explicitly_disabled_di_not_active(monkeypatch):
    """enabled() returns False when span.enabled=False and DI is not active."""
    from ddtrace.internal.settings.code_origin import config

    with (
        patch.object(config.span, "enabled", False),
        patch.object(co_product.product_manager, "is_enabled", return_value=False),
    ):
        assert enabled() is False


def test_enabled_di_takeover_when_span_disabled(monkeypatch):
    """enabled() returns True via di_enabled when DI is on and CO_ENABLED is at default."""
    from ddtrace.internal.settings.code_origin import config

    with (
        patch.object(config.span, "enabled", False),
        patch.object(co_product.product_manager, "is_enabled", return_value=True),
        patch.object(config, "value_source", return_value=ValueSource.DEFAULT),
    ):
        assert enabled() is True


def test_enabled_di_active_but_co_explicitly_set(monkeypatch):
    """enabled() returns False when DI is on but CO_ENABLED was explicitly set (not default)."""
    from ddtrace.internal.settings.code_origin import config

    with (
        patch.object(config.span, "enabled", False),
        patch.object(co_product.product_manager, "is_enabled", return_value=True),
        patch.object(config, "value_source", return_value=ValueSource.ENV_VAR),
    ):
        assert enabled() is False


@pytest.mark.parametrize("lib_config", [{}, {"code_origin_enabled": None}])
@pytest.mark.parametrize("local_enabled", [True, False])
def test_apm_tracing_rc_no_remote_value_applies_local_config(lib_config, local_enabled):
    with (
        patch.object(co_product, "start") as mock_start,
        patch.object(co_product, "stop") as mock_stop,
        patch.object(co_product, "enabled", return_value=local_enabled),
    ):
        apm_tracing_rc(lib_config, None)
        assert mock_start.call_count == int(local_enabled)
        assert mock_stop.call_count == int(not local_enabled)


def test_apm_tracing_rc_removed_key_restores_local_default(monkeypatch):
    """Once a remote disable is withdrawn, code origin goes back to its local default."""
    from ddtrace.internal.settings.code_origin import config

    monkeypatch.delenv(config.span.spec.enabled.full_name, raising=False)

    with (
        patch.object(co_product, "start") as mock_start,
        patch.object(co_product, "stop") as mock_stop,
        patch.object(config.span, "enabled", True),
    ):
        apm_tracing_rc({"code_origin_enabled": False}, None)
        mock_start.assert_not_called()
        mock_stop.assert_called_once()

        apm_tracing_rc({}, None)
        mock_start.assert_called_once()
        mock_stop.assert_called_once()


def test_apm_tracing_rc_starts_when_not_env_overridden_and_enabled(monkeypatch):
    from ddtrace.internal.settings.code_origin import config

    monkeypatch.delenv(config.span.spec.enabled.full_name, raising=False)

    with patch.object(co_product, "start") as mock_start, patch.object(co_product, "stop") as mock_stop:
        apm_tracing_rc({"code_origin_enabled": True}, None)
        mock_start.assert_called_once()
        mock_stop.assert_not_called()


def test_apm_tracing_rc_stops_when_not_env_overridden_and_disabled(monkeypatch):
    from ddtrace.internal.settings.code_origin import config

    monkeypatch.delenv(config.span.spec.enabled.full_name, raising=False)

    with patch.object(co_product, "start") as mock_start, patch.object(co_product, "stop") as mock_stop:
        apm_tracing_rc({"code_origin_enabled": False}, None)
        mock_start.assert_not_called()
        mock_stop.assert_called_once()


def test_apm_tracing_rc_stops_when_env_enabled_false_and_rc_enabled(monkeypatch):
    """When env sets span.enabled=False, RC cannot override to re-enable."""
    from ddtrace.internal.settings.code_origin import config

    full_name = config.span.spec.enabled.full_name
    monkeypatch.setenv(full_name, "false")

    with (
        patch.object(co_product, "start") as mock_start,
        patch.object(co_product, "stop") as mock_stop,
        patch.object(config.span, "enabled", False),
    ):
        apm_tracing_rc({"code_origin_enabled": True}, None)
        mock_start.assert_not_called()
        mock_stop.assert_called_once()


def test_apm_tracing_rc_remote_disable_when_env_enabled(monkeypatch):
    """RC can disable even when env sets span.enabled=True."""
    from ddtrace.internal.settings.code_origin import config

    full_name = config.span.spec.enabled.full_name
    monkeypatch.setenv(full_name, "true")

    with (
        patch.object(co_product, "start") as mock_start,
        patch.object(co_product, "stop") as mock_stop,
        patch.object(config.span, "enabled", True),
    ):
        apm_tracing_rc({"code_origin_enabled": False}, None)
        mock_start.assert_not_called()
        mock_stop.assert_called_once()


def test_apm_tracing_rc_remote_reenable_when_no_env_override(monkeypatch):
    """RC can re-enable after a previous RC disable when env has no override."""
    from ddtrace.internal.settings.code_origin import config

    monkeypatch.delenv(config.span.spec.enabled.full_name, raising=False)

    with patch.object(co_product, "start") as mock_start, patch.object(co_product, "stop") as mock_stop:
        apm_tracing_rc({"code_origin_enabled": False}, None)
        mock_start.assert_not_called()
        mock_stop.assert_called_once()

    with patch.object(co_product, "start") as mock_start, patch.object(co_product, "stop") as mock_stop:
        apm_tracing_rc({"code_origin_enabled": True}, None)
        mock_start.assert_called_once()
        mock_stop.assert_not_called()


def test_apm_capabilities_value():
    assert APMCapabilities == (RemoteConfigCapabilities.ApmTracingEnableCodeOrigin,)
    assert int(APMCapabilities[0]) == 40
