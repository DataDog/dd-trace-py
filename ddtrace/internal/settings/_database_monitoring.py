from typing import Optional

from envier.env import EnvVariable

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


def _env_values() -> tuple[Optional[str], ...]:
    return tuple(
        dd_environ.get(item.full_name) for _, item in DatabaseMonitoringConfig.items() if isinstance(item, EnvVariable)
    )


dbm_config = DatabaseMonitoringConfig()
_last_env_values = _env_values()


def refresh_dbm_config() -> None:
    """Re-read the DBM settings if their environment variables changed since they were last read.

    Applications may set these variables in code until a database integration is patched. The settings are updated in
    place because other modules hold a reference to dbm_config, and values set directly on dbm_config are kept unless
    the environment changes.
    """
    global _last_env_values

    values = _env_values()
    if values == _last_env_values:
        return
    fresh = DatabaseMonitoringConfig()
    for name, _ in DatabaseMonitoringConfig.items():
        setattr(dbm_config, name, getattr(fresh, name))
    # Published last: a concurrent caller that sees the new snapshot must also see the new settings. Two callers
    # refreshing at once is harmless.
    _last_env_values = values
