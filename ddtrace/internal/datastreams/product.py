"""Data Streams Monitoring product plugin.

Installs DSM's shared exit-signal handler on the main thread at startup, so
processors later created by remote config on its worker thread are covered.
"""

from ddtrace.internal.settings._config import config


requires: list[str] = []


def post_preload() -> None:
    pass


def enabled() -> bool:
    # Remote config can enable DSM at runtime, so the handler is needed whenever it is on.
    return bool(config._remote_config_enabled or config._data_streams_enabled)


def activated() -> bool:
    return bool(config._data_streams_enabled)


def start() -> None:
    from ddtrace.internal.datastreams._exit_signal import exit_signal_callbacks

    # Signal handlers can only be installed on the main thread.
    exit_signal_callbacks.install()


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    pass
