from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._core import DDConfig
from ddtrace.internal.settings.env import dd_environ


log = get_logger(__name__)

# The propagation modes that inject DBM comments; any other mode leaves propagation off.
DBM_INJECTION_MODES = frozenset(("full", "service", "dynamic_service"))


def _parse_propagation_mode(value: str) -> str:
    # Like other tracer settings, an invalid value falls back to the default instead of failing startup.
    if value == "disabled" or value in DBM_INJECTION_MODES:
        return value
    log.warning("Invalid value for DD_DBM_PROPAGATION_MODE: %r; Database Monitoring propagation is disabled", value)
    return "disabled"


class DatabaseMonitoringConfig(DDConfig):
    __prefix__ = "dd_dbm"

    propagation_mode = DDConfig.v(
        str,
        "propagation_mode",
        default="disabled",
        help="Valid Injection Modes: disabled, service, dynamic_service, and full",
        parser=_parse_propagation_mode,
    )

    inject_sql_basehash = DDConfig.v(
        bool,
        "inject_sql_basehash",
        help="Inject Base Hash in SQL Comments",
        default=False,
    )


dbm_config = DatabaseMonitoringConfig()
# The environment's mode when dbm_config was read. Comparing against it, rather than dbm_config, keeps a mode chosen by
# fleet stable config, which overrides the environment, from looking like a late change.
_startup_env_mode = dd_environ.get("DD_DBM_PROPAGATION_MODE")
_warned_mode_set_after_startup = False


def warn_if_mode_set_after_startup() -> None:
    """Warn once if the environment enabled propagation after dbm_config was read with it disabled.

    The settings are read once, when ddtrace starts, so a mode set in application code afterwards has no effect.
    """
    global _warned_mode_set_after_startup

    if _warned_mode_set_after_startup or dbm_config.propagation_mode in DBM_INJECTION_MODES:
        return
    mode = dd_environ.get("DD_DBM_PROPAGATION_MODE")
    if mode == _startup_env_mode or mode not in DBM_INJECTION_MODES:
        return
    _warned_mode_set_after_startup = True
    log.warning(
        "DD_DBM_PROPAGATION_MODE was set to %r after ddtrace started, so Database Monitoring propagation stays "
        "disabled. Set it in the environment before the application starts.",
        mode,
    )
