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
from ddtrace.internal.settings._otel_remapper import is_otel_set
from ddtrace.internal.settings._otel_remapper import parse_otel_setting
from ddtrace.internal.settings._otel_remapper import select_exporter
from ddtrace.internal.settings.env import get_aliases
from ddtrace.internal.settings.env import is_reportable
from ddtrace.internal.settings.process_tags import process_tags_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.inputs import get_configurations
from ddtrace.internal.utils.formats import asbool


log = get_logger(__name__)

__all__ = ["telemetry_writer"]


def _sources() -> tuple[tuple[t.Mapping[str, str], str], ...]:
    """The configuration sources, from the lowest precedence, with their telemetry origin."""
    return (
        (LOCAL_CONFIG, "local_stable_config"),
        (env, "env_var"),
        (FLEET_CONFIG, "fleet_stable_config"),
    )


def get_config(
    envs: t.Union[str, list[str]],
    default: t.Any = None,
    modifier: t.Optional[t.Callable[[t.Any], t.Any]] = None,
    otel_env: t.Optional[t.Union[str, list[str]]] = None,
    report_telemetry=True,
) -> t.Any:
    """Retrieve a configuration value in order of precedence:
    1. Datadog settings in the fleet stable configuration file (highest)
    2. OpenTelemetry settings in the fleet stable configuration file
    3. Datadog env vars
    4. OpenTelemetry env vars
    5. Datadog settings in the local stable configuration file
    6. OpenTelemetry settings in the local stable configuration file
    7. Default value (lowest)

    When multiple OpenTelemetry settings are provided, later entries take precedence within a source.
    Reports telemetry for every detected configuration source. A value an OpenTelemetry setting decides is reported
    as calculated: the OpenTelemetry settings are reported under their own names by report_otel_configurations.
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

    sources = _sources()
    otel_settings = {
        otel_env_name: parse_otel_setting(
            otel_env_name, [source for source, _ in reversed(sources)], _invalid_otel_config
        )
        for otel_env_name in otel_envs
    }
    # The sources whose OpenTelemetry settings are not hidden yet by a Datadog setting
    unhidden_sources: list[t.Mapping[str, str]] = []
    # Whether the effective value is decided by an OpenTelemetry setting, which is only known after every source
    otel_decided = False
    for source, origin in sources:
        unhidden_sources.append(source)
        for otel_env_name in otel_envs:
            setting = otel_settings[otel_env_name]
            if setting is None or setting.source is not source or setting.mapped_value == NO_OVERRIDE:
                continue
            val = setting.mapped_value
            if modifier:
                val = modifier(val)

            if otel_env_name in OTEL_EXPORTER_ENV_VARS and has_ignored_exporter(setting.raw_value):
                _ignored_otel_exporters(otel_env_name)
            effective_val = val
            otel_decided = True

        for env_name in envs:
            if env_name in source:
                val = source[env_name]
                if modifier:
                    val = modifier(val)

                if report_telemetry:
                    telemetry_writer.add_configuration(telemetry_name, val, origin, _config_id(source, env_name))
                    for otel_env_name in otel_envs:
                        # A hidden setting is counted once, with its value of the highest precedence
                        hidden_source = next(
                            (hidden for hidden in reversed(unhidden_sources) if is_otel_set(hidden, otel_env_name)),
                            None,
                        )
                        if hidden_source is not None:
                            _hiding_otel_config(otel_env_name, env_name, hidden_source[otel_env_name])
                unhidden_sources.clear()
                effective_val = val
                otel_decided = False
                break

    if report_telemetry and otel_decided:
        telemetry_writer.add_configuration(telemetry_name, effective_val, "calculated")
    return effective_val


def _config_id(source: t.Mapping[str, str], name: str) -> t.Optional[str]:
    """The identifier of the fleet configuration that sets name, when the source is the fleet stable configuration."""
    return FLEET_CONFIG_IDS.get(name) if source is FLEET_CONFIG else None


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


def _invalid_otel_config(otel_env, otel_value):
    log.warning(
        "Setting %s to %s is not supported by ddtrace, this configuration will be ignored.",
        otel_env,
        otel_value,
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
    user_envs = dict.fromkeys(key.upper() for source, _ in _sources() for key in source)
    for otel_env in user_envs:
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
    """Report the OpenTelemetry settings mapped onto Datadog settings, under their own names, with the origin of every
    source that sets them, including the values ddtrace doesn't support.

    The value ddtrace reads, from the source of the highest precedence that sets a supported value, is reported last so
    that it is the one in effect.
    """
    sources = _sources()
    for otel_env in ENV_VAR_MAPPINGS:
        if not is_reportable(otel_env):
            continue
        # The readers of the setting already log what they ignore in its value
        setting = parse_otel_setting(otel_env, [source for source, _ in reversed(sources)], warn=False)
        read_source = setting.source if setting is not None else None
        # sorted is stable: the other sources keep their order of precedence
        for source, origin in sorted(sources, key=lambda source_origin: source_origin[0] is read_source):
            if is_otel_set(source, otel_env):
                telemetry_writer.add_configuration(otel_env, source[otel_env], origin, _config_id(source, otel_env))


def validate_and_report_otel_metrics_exporter_enabled():
    name = "OTEL_METRICS_EXPORTER"
    setting = parse_otel_setting(name, [source for source, _ in reversed(_sources())], _invalid_otel_config)
    if setting is None:
        # Without a supported exporter, the setting is ignored like an unset one: metrics keep the otlp default.
        return True
    # Logs the entries of the list that are ignored
    select_exporter(name, setting.raw_value, warn=True)
    if has_ignored_exporter(setting.raw_value):
        _ignored_otel_exporters(name)
    return setting.mapped_value != "False"


def _hiding_otel_config(otel_env, dd_env, otel_value):
    log.debug(
        "Datadog configuration %s is already set. OpenTelemetry configuration will be ignored: %s=%s",
        dd_env,
        otel_env,
        otel_value,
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
