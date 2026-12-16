"""
Instrumentation Telemetry API.
This is normally started automatically when ``ddtrace`` is imported. It can be disabled by setting
``DD_INSTRUMENTATION_TELEMETRY_ENABLED`` variable to ``False``.
"""

import typing as t

from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings._core import FLEET_CONFIG
from ddtrace.internal.settings._core import FLEET_CONFIG_IDS
from ddtrace.internal.settings._core import LOCAL_CONFIG
from ddtrace.internal.settings._core import DDConfig
from ddtrace.internal.settings._otel_remapper import ENV_VAR_MAPPINGS
from ddtrace.internal.settings._otel_remapper import NO_OVERRIDE
from ddtrace.internal.settings._otel_remapper import OTEL_EXPORTER_ENV_VARS
from ddtrace.internal.settings._otel_remapper import SUPPORTED_OTEL_ENV_VARS
from ddtrace.internal.settings._otel_remapper import has_ignored_exporter
from ddtrace.internal.settings._otel_remapper import is_unset_exporter_list
from ddtrace.internal.settings._otel_remapper import parse_otel_env
from ddtrace.internal.settings._otel_remapper import select_exporter
from ddtrace.internal.settings.env import get_aliases
from ddtrace.internal.settings.env import is_reportable
from ddtrace.internal.settings.process_tags import process_tags_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.inputs import get_configurations
from ddtrace.internal.utils.formats import asbool


log = get_logger(__name__)

__all__ = ["telemetry_writer"]


def _is_otel_env_set(otel_env: str) -> bool:
    """Whether an OpenTelemetry variable is set, an exporter list without entries counting as unset."""
    if otel_env not in env:
        return False
    return not (otel_env in OTEL_EXPORTER_ENV_VARS and is_unset_exporter_list(env[otel_env]))


def get_config(
    envs: t.Union[str, list[str]],
    default: t.Any = None,
    modifier: t.Optional[t.Callable[[t.Any], t.Any]] = None,
    otel_env: t.Optional[t.Union[str, list[str]]] = None,
    report_telemetry=True,
) -> t.Any:
    """Retrieve a configuration value in order of precedence:
    1. Fleet stable config (highest)
    2. Datadog env vars
    3. OpenTelemetry env vars
    4. Local stable config
    5. Default value (lowest)

    When multiple OpenTelemetry variables are provided, later entries take precedence.
    Reports telemetry for every detected configuration source. A value an OpenTelemetry variable decides is reported
    as calculated: the OpenTelemetry variables are reported under their own names by report_otel_configurations.
    """
    if isinstance(envs, str):
        envs = [envs]
    otel_envs = [otel_env] if isinstance(otel_env, str) else otel_env or []

    # Expand with registered aliases of the canonical name (envs[0]) so all
    # config sources (LOCAL_CONFIG, env, FLEET_CONFIG) honor legacy renames.
    canonical = envs[0]
    aliases = get_aliases(canonical)
    if aliases:
        envs += [a for a in aliases if a not in envs]

    effective_val = default
    telemetry_name = envs[0]
    # Configurations marked ``sensitive: true`` in the registry are excluded from
    # configuration telemetry, regardless of which source supplies the value. Without a registry nothing is
    # known to be safe, so nothing is reported.
    if not is_reportable(telemetry_name):
        report_telemetry = False
    if report_telemetry:
        telemetry_writer.add_configuration(telemetry_name, default, "default")

    for env_name in envs:
        if env_name in LOCAL_CONFIG:
            val = LOCAL_CONFIG[env_name]
            if modifier:
                val = modifier(val)

            if report_telemetry:
                telemetry_writer.add_configuration(telemetry_name, val, "local_stable_config")
            effective_val = val
            break

    # Whether the effective value is decided by an OpenTelemetry variable, which is only known after every source
    otel_decided = False
    for otel_env_name in otel_envs:
        if otel_env_name in env:
            if not _is_otel_env_set(otel_env_name):
                continue
            raw_val, parsed_val = parse_otel_env(otel_env_name)
            if parsed_val == NO_OVERRIDE:
                continue
            if parsed_val is not None:
                val = parsed_val
                if modifier:
                    val = modifier(val)

                if otel_env_name in OTEL_EXPORTER_ENV_VARS and has_ignored_exporter(raw_val):
                    _ignored_otel_exporters(otel_env_name)
                effective_val = val
                otel_decided = True
            else:
                _invalid_otel_config(otel_env_name)

    for env_name in envs:
        if env_name in env:
            val = env[env_name]
            if modifier:
                val = modifier(val)

            if report_telemetry:
                telemetry_writer.add_configuration(telemetry_name, val, "env_var")
                for otel_env_name in otel_envs:
                    if _is_otel_env_set(otel_env_name):
                        _hiding_otel_config(otel_env_name, env_name)
            effective_val = val
            otel_decided = False
            break

    for env_name in envs:
        if env_name in FLEET_CONFIG:
            val = FLEET_CONFIG[env_name]
            config_id = FLEET_CONFIG_IDS.get(env_name)
            if modifier:
                val = modifier(val)

            if report_telemetry:
                telemetry_writer.add_configuration(telemetry_name, val, "fleet_stable_config", config_id)
                for otel_env_name in otel_envs:
                    if _is_otel_env_set(otel_env_name):
                        _hiding_otel_config(otel_env_name, env_name)
            effective_val = val
            otel_decided = False
            break

    if report_telemetry and otel_decided:
        telemetry_writer.add_configuration(telemetry_name, effective_val, "calculated")
    return effective_val


telemetry_enabled = get_config("DD_INSTRUMENTATION_TELEMETRY_ENABLED", True, asbool, report_telemetry=False)
if telemetry_enabled:
    from .writer import TelemetryWriter
else:
    from .noop_writer import NoOpTelemetryWriter as TelemetryWriter  # type: ignore[assignment]

telemetry_writer = TelemetryWriter()


def report_configuration(config: DDConfig) -> None:
    for name, e in type(config).items(recursive=True):
        if e.private:
            continue

        env_name = e.full_name

        # Configurations marked ``sensitive: true`` in the registry are excluded
        # from configuration telemetry, and so is everything when there is no registry.
        if not is_reportable(env_name):
            continue

        # Get the item value recursively
        env_val = config
        for p in name.split("."):
            env_val = getattr(env_val, p)

        telemetry_writer.add_configuration(env_name, env_val, config.value_source(env_name), config.config_id(env_name))


def _invalid_otel_config(otel_env):
    log.warning(
        "Setting %s to %s is not supported by ddtrace, this configuration will be ignored.",
        otel_env,
        env.get(otel_env, ""),
    )
    telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.TRACERS,
        "otel.env.invalid",
        1,
        (("config_opentelemetry", otel_env.lower()),),
    )


def _unsupported_otel_config(otel_env):
    log.debug("OpenTelemetry configuration %s is not recognized by ddtrace", otel_env)
    telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.TRACERS,
        "otel.env.unsupported",
        1,
        (("config_opentelemetry", otel_env.lower()),),
    )


def _ignored_otel_exporters(otel_env):
    # select_exporter already logs each ignored entry, so only count the variable.
    telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.TRACERS,
        "otel.env.unsupported",
        1,
        (("config_opentelemetry", otel_env.lower()),),
    )


def validate_otel_envs():
    user_envs = {key.upper(): value for key, value in env.items()}
    for otel_env, _ in user_envs.items():
        if (
            otel_env not in ENV_VAR_MAPPINGS
            and otel_env.startswith("OTEL_")
            and otel_env not in SUPPORTED_OTEL_ENV_VARS
        ):
            _unsupported_otel_config(otel_env)
        elif otel_env == "OTEL_METRICS_EXPORTER":
            # defer validation to validate_and_report_otel_metrics_exporter_enabled
            pass


def report_otel_configurations() -> None:
    """Report the OpenTelemetry variables mapped onto Datadog settings under their own names, including the values
    ddtrace doesn't support.
    """
    for otel_env in ENV_VAR_MAPPINGS:
        if is_reportable(otel_env) and _is_otel_env_set(otel_env):
            telemetry_writer.add_configuration(otel_env, env[otel_env], "env_var")


def validate_and_report_otel_metrics_exporter_enabled():
    metrics_exporter_enabled = True
    user_envs = {key.upper(): value for key, value in env.items()}
    if "OTEL_METRICS_EXPORTER" in user_envs:
        otel_value = env.get("OTEL_METRICS_EXPORTER", "otlp").lower()
        exporter = select_exporter("OTEL_METRICS_EXPORTER", otel_value, warn=True)
        if has_ignored_exporter(otel_value):
            _ignored_otel_exporters("OTEL_METRICS_EXPORTER")
        if exporter == "none":
            metrics_exporter_enabled = False
        elif exporter is None and not is_unset_exporter_list(otel_value):
            # Without a supported entry the value is ignored, like an unset one: metrics keep the otlp default.
            _invalid_otel_config("OTEL_METRICS_EXPORTER")

    return metrics_exporter_enabled


def _hiding_otel_config(otel_env, dd_env):
    log.debug(
        "Datadog configuration %s is already set. OpenTelemetry configuration will be ignored: %s=%s",
        dd_env,
        otel_env,
        env[otel_env],
    )
    telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.TRACERS,
        "otel.env.hiding",
        1,
        (("config_opentelemetry", otel_env.lower()), ("config_datadog", dd_env.lower())),
    )


def _report_initial_configurations() -> None:
    # The no-op writer of a disabled telemetry discards the report, so the providers are not loaded for it.
    if not telemetry_enabled:
        return
    for provided in get_configurations():
        report_configuration(provided)
    report_configuration(agent_config)
    report_configuration(process_tags_config)


# TODO: Remove this once the telemetry feature is refactored to a better design
_report_initial_configurations()
