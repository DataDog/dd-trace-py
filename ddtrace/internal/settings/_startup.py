from logging import Logger
import typing as t

from ddtrace.internal import telemetry
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import _native
from ddtrace.internal.settings import _core
from ddtrace.internal.settings._otel_remapper import is_otel_env_set
from ddtrace.internal.settings._supported_configurations import CONFIGURATION_ALIASES
from ddtrace.internal.settings._supported_configurations import SENSITIVE_CONFIGURATIONS
from ddtrace.internal.settings._supported_configurations import STARTUP_CONFIG_MANIFEST
from ddtrace.internal.settings._supported_configurations import STARTUP_CONFIGURATIONS
from ddtrace.internal.settings._supported_configurations import STARTUP_RAW_TELEMETRY
from ddtrace.internal.settings.env import _get_env_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import parse_tags_str


log = get_logger(__name__)

_StartupValue = t.Union[bool, int, float, str, dict[str, str], list[str]]


def _parse_array(raw: t.Optional[str]) -> list[str]:
    return [item for part in (raw or "").split(",") if (item := part.strip())]


_STARTUP_MODIFIERS: dict[str, t.Callable[[str], _StartupValue]] = {
    "boolean": asbool,
    "int": int,
    "decimal": float,
    "map": parse_tags_str,
    "array": _parse_array,
}
_USE_MANIFEST_DEFAULT = object()


class StartupConfig:
    """Snapshot of the explicit values used to initialize the tracer singleton."""

    def __init__(self) -> None:
        self.schema: t.Optional[_native.StartupConfigSchema] = None
        self._settings: t.Optional[dict[str, t.Optional[tuple[_StartupValue, str]]]] = {}
        self._sources: dict[str, list[tuple[_StartupValue, str, t.Optional[str]]]] = {}
        self._fallback: set[str] = set()
        layers = []
        fleet = _core.FLEET_CONFIG
        local = _core.LOCAL_CONFIG
        for origin, lookup in (
            ("local_stable_config", local.get if local else None),
            ("env_var", _get_env_value),
            ("fleet_stable_config", fleet.get if fleet else None),
        ):
            if lookup is None:
                continue
            entries: list[tuple[str, str, t.Optional[str]]] = []
            for canonical, kind, _ in STARTUP_CONFIGURATIONS.values():
                name = canonical
                raw = lookup(name)
                if raw is None:
                    for name in CONFIGURATION_ALIASES.get(canonical, ()):
                        raw = lookup(name)
                        if raw is not None:
                            break
                    else:
                        continue

                # NaN has no representation in a resolver snapshot. Keep the schema lazy for this host-only value.
                if kind == "decimal" and raw.strip().lower() in ("nan", "+nan", "-nan"):
                    self._fallback.add(canonical)
                    continue
                config_id = _core.FLEET_CONFIG_IDS.get(name) if origin == "fleet_stable_config" else None
                entries.append((canonical, raw, config_id))
            if entries:
                layers.append((origin, entries))

        if not layers:
            return

        try:
            self.schema, snapshot = _native.StartupConfigSchema.initialize(
                STARTUP_CONFIG_MANIFEST,
                layers,
                telemetry.telemetry_enabled,
                skip_defaults=True,
                raw_source_names=STARTUP_RAW_TELEMETRY if telemetry.telemetry_enabled else None,
            )
            self._settings, self._sources, rejected = snapshot
            self._fallback.update(rejected)
        except UnicodeEncodeError:
            # os.environ can contain surrogate escapes for bytes that are invalid in UTF-8.
            self._settings = None
            log.debug("Unable to encode startup configuration for libdatadog")
        except ValueError as error:
            self._settings = None
            log.debug("Unable to resolve startup configuration with libdatadog: %s", error)

    @staticmethod
    def compile_schema() -> _native.StartupConfigSchema:
        return _native.StartupConfigSchema(STARTUP_CONFIG_MANIFEST)

    def read(
        self,
        property_name: str,
        default: t.Any = _USE_MANIFEST_DEFAULT,
        otel_env: t.Optional[t.Union[str, list[str]]] = None,
        report_telemetry: bool = True,
        *,
        map_transform: t.Optional[t.Callable[[dict[str, str]], dict[str, str]]] = None,
    ) -> t.Any:
        canonical, kind, manifest_default = STARTUP_CONFIGURATIONS[property_name]
        if default is _USE_MANIFEST_DEFAULT:
            default = manifest_default
            if kind == "map":
                default = parse_tags_str(t.cast(t.Optional[str], manifest_default))
            elif kind == "array":
                default = _parse_array(t.cast(t.Optional[str], manifest_default))
        report_raw = canonical in STARTUP_RAW_TELEMETRY
        reported_default = manifest_default if report_raw else default
        otel_envs = [otel_env] if isinstance(otel_env, str) else otel_env
        settings = self._settings
        if (
            settings is None
            or canonical in self._fallback
            or (otel_envs and any(is_otel_env_set(name) for name in otel_envs))
        ):
            if report_raw:
                raw = telemetry.get_config(canonical, reported_default, None, otel_env, report_telemetry)
                if map_transform is not None:
                    return map_transform(parse_tags_str(raw))
                return _STARTUP_MODIFIERS[kind](raw)

            modifier = _STARTUP_MODIFIERS.get(kind)
            if map_transform is not None:

                def map_modifier(raw: str) -> dict[str, str]:
                    return map_transform(parse_tags_str(raw))

                modifier = map_modifier
            return telemetry.get_config(canonical, default, modifier, otel_env, report_telemetry)

        if report_telemetry and telemetry.telemetry_enabled and canonical not in SENSITIVE_CONFIGURATIONS:
            telemetry.telemetry_writer.add_configuration(canonical, reported_default, "default")
            for value, origin, config_id in self._sources.get(canonical, ()):
                if map_transform is not None and not report_raw:
                    value = map_transform(t.cast(dict[str, str], value))
                if origin == "fleet_stable_config":
                    telemetry.telemetry_writer.add_configuration(canonical, value, origin, config_id)
                else:
                    telemetry.telemetry_writer.add_configuration(canonical, value, origin)
        resolved = settings.get(property_name)
        if resolved is None:
            return default
        value = resolved[0]
        return map_transform(t.cast(dict[str, str], value)) if map_transform is not None else value

    def read_positive_int(self, property_name: str, logger: Logger) -> int:
        value = t.cast(int, self.read(property_name))
        if value > 0:
            return value

        canonical, _, default = STARTUP_CONFIGURATIONS[property_name]
        logger.warning("Invalid value %r provided for %s, only positive values allowed", value, canonical)
        return t.cast(int, default)
