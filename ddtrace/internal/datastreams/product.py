"""Data Streams Monitoring product plugin.

Installs DSM's shared exit-signal handler on the main thread at startup, so
processors later created by remote config on its worker thread are covered.
Owns the ``data_streams_enabled`` remote config toggle.
"""

import typing as t

from ddtrace.internal.datastreams import start_data_streams_processor
from ddtrace.internal.datastreams import stop_data_streams_processor
from ddtrace.internal.datastreams._exit_signal import exit_signal_callbacks
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import RemoteConfigCapabilities
from ddtrace.internal.settings._config import config
from ddtrace.internal.utils.formats import asbool


log = get_logger(__name__)

requires: list[str] = []

# Declared so the backend offers data_streams_enabled overrides.
APMCapabilities = (RemoteConfigCapabilities.ApmTracingDataStreamsEnabled,)


def post_preload() -> None:
    pass


def enabled() -> bool:
    # Remote config can enable DSM at runtime, so the handler is needed whenever it is on.
    return bool(config._remote_config_enabled or config._data_streams_enabled)


def activated() -> bool:
    return bool(config._data_streams_enabled)


def start() -> None:
    # Signal handlers can only be installed on the main thread.
    exit_signal_callbacks.install()


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    pass


def apm_tracing_rc(lib_config: t.Mapping[str, t.Any], dd_config: t.Any) -> None:
    """Start or stop DSM when the merged APM_TRACING ``data_streams_enabled`` value changes."""
    raw_value = lib_config.get("data_streams_enabled")
    if raw_value is not None and not isinstance(raw_value, (bool, str)):
        # asbool() raises on other types; keep the current state.
        log.debug("Ignoring malformed data_streams_enabled remote config value: %r", raw_value)
        return
    new_rc_value = None if raw_value is None else asbool(raw_value)
    config_item = dd_config._config["_data_streams_enabled"]
    if config_item._rc_value == new_rc_value:
        return
    # A removed key clears the override, so the env var/default governs again.
    config_item.set_value(new_rc_value, "remote_config")
    if config_item.value():
        start_data_streams_processor()
    else:
        stop_data_streams_processor()
    log.debug("Data streams monitoring set to %s via %s", config_item.value(), config_item.source())
