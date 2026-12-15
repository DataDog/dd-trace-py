from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._core import DDConfig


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
