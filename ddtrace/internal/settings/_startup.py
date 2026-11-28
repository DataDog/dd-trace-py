import math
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
from ddtrace.internal.settings.env import _get_env_value
from ddtrace.internal.utils.formats import asbool


log = get_logger(__name__)

_StartupValue = t.Union[bool, int, float, str]
_STARTUP_MODIFIERS: dict[str, t.Callable[[str], _StartupValue]] = {"boolean": asbool, "int": int, "decimal": float}
_USE_MANIFEST_DEFAULT = object()


class StartupConfig:
    """Snapshot of the scalar values used to initialize the tracer singleton."""

    def __init__(self) -> None:
        self._settings: dict[str, t.Optional[tuple[_StartupValue, str]]] = {}
        self._sources: dict[str, list[tuple[_StartupValue, str, t.Optional[str]]]] = {}
        resolve = getattr(_native, "resolve_startup_config", None)
        if resolve is None:
            return

        layers = []
        fallback = set()
        fleet = _core.FLEET_CONFIG
        local = _core.LOCAL_CONFIG
        for origin, lookup in (
            ("local_stable_config", local.get if local else None),
            ("env_var", _get_env_value),
            ("fleet_stable_config", fleet.get if fleet else None),
        ):
            if lookup is None:
                continue
            entries = []
            for property_name, (canonical, kind, _) in STARTUP_CONFIGURATIONS.items():
                name = canonical
                raw = lookup(name)
                if raw is None:
                    for name in CONFIGURATION_ALIASES.get(canonical, ()):
                        raw = lookup(name)
                        if raw is not None:
                            break
                    else:
                        continue

                if kind == "string":
                    value: _StartupValue = raw
                elif kind == "boolean":
                    value = asbool(raw)
                else:
                    try:
                        number = int(raw) if kind == "int" else float(raw)
                    except (ValueError, OverflowError):
                        fallback.add(property_name)
                        continue
                    # The host read preserves Python's exception timing and numbers outside the native value range.
                    if (kind == "int" and not -(1 << 63) <= number < (1 << 63)) or (
                        kind == "decimal" and not math.isfinite(number)
                    ):
                        fallback.add(property_name)
                        continue
                    value = number
                config_id = _core.FLEET_CONFIG_IDS.get(name) if origin == "fleet_stable_config" else None
                entries.append((name, value, config_id))
            if entries:
                layers.append((origin, entries))

        try:
            settings, sources = resolve(STARTUP_CONFIG_MANIFEST, layers, telemetry.telemetry_enabled)
        except UnicodeEncodeError:
            # os.environ can contain surrogate escapes for bytes that are invalid in UTF-8.
            log.debug("Unable to encode startup configuration for libdatadog")
            return
        except ValueError as error:
            log.debug("Unable to resolve startup configuration with libdatadog: %s", error)
            return

        for property_name in fallback:
            settings.pop(property_name, None)
        self._settings = settings
        for name, value, origin, config_id in sources:
            self._sources.setdefault(name, []).append((value, origin, config_id))

    def read(
        self,
        property_name: str,
        default: t.Any = _USE_MANIFEST_DEFAULT,
        otel_env: t.Optional[t.Union[str, list[str]]] = None,
        report_telemetry: bool = True,
    ) -> t.Any:
        canonical, kind, manifest_default = STARTUP_CONFIGURATIONS[property_name]
        use_manifest_default = default is _USE_MANIFEST_DEFAULT
        if use_manifest_default:
            default = manifest_default
        otel_envs = [otel_env] if isinstance(otel_env, str) else otel_env or []
        if property_name not in self._settings or any(is_otel_env_set(name) for name in otel_envs):
            return telemetry.get_config(canonical, default, _STARTUP_MODIFIERS.get(kind), otel_env, report_telemetry)

        resolved = self._settings[property_name]
        if report_telemetry and telemetry.telemetry_enabled and canonical not in SENSITIVE_CONFIGURATIONS:
            sources = self._sources.get(canonical)
            if use_manifest_default and sources and sources[0][1] == "default":
                default = sources[0][0]
            telemetry.telemetry_writer.add_configuration(canonical, default, "default")
            for value, origin, config_id in sources or ():
                if origin == "default":
                    continue
                if origin == "fleet_stable_config":
                    telemetry.telemetry_writer.add_configuration(canonical, value, origin, config_id)
                else:
                    telemetry.telemetry_writer.add_configuration(canonical, value, origin)
        if resolved is None or (resolved[1] == "default" and not use_manifest_default):
            return default
        return resolved[0]
