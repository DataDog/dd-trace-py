"""Centralized environment variable access for dd-trace-py.

This module provides a configuration-aware view of os.environ, enabling
centralized control and validation of all environment variable access in
ddtrace.

All DD_*/_DD_*/OTEL_*/DATADOG_* environment variable accesses are validated
against the registry in supported-configurations.json. Unregistered variables
produce a debug log.

Reads also honor ``CONFIGURATION_ALIASES`` from the registry: a read for a
canonical name falls back to its registered legacy aliases if the canonical
is unset. Aliases registered here must be pure renames (same value space) —
translations like OTEL→DD belong in ``_otel_remapper.py`` instead.

dd-trace-py owns the bundled registry and registers it in ddtrace.internal's
package initializer, before SDK startup reads configuration. Other packages
that share this accessor must not install partial registries. Until the owner
registers it, reads use the exact key in os.environ and do not validate keys.
This module never discovers or imports a registry.

The registry also lists the sensitive configurations, whose values must never be reported (e.g. in
telemetry). is_reportable fails closed: until the owner registers, nothing is reportable.

Extracted from dd-trace-py (``ddtrace/internal/settings/env.py`` at
DataDog/dd-trace-py@d34e28d361ff312b5314456c61f25194e65c002c).
"""

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence
import logging
import os
from types import MappingProxyType
from typing import NamedTuple
from typing import Optional


# Use stdlib logging here instead of ddtrace.internal.logger.get_logger.
# The ddtrace logger imports this module before it is configured.
logger = logging.getLogger(
    "ddtrace.internal.settings.env"
)  # port-deviation: __name__ is _ddtrace_internal.settings.env here, outside the ddtrace logger


class _Registry(NamedTuple):
    supported: frozenset[str]
    aliases: Mapping[str, tuple[str, ...]]
    alias_targets: frozenset[str]
    deprecated: frozenset[str]
    sensitive: frozenset[str]


_registry: dict[None, _Registry] = {}
_warned_keys: set[str] = set()


def register_supported_configurations(
    supported: Iterable[str],
    aliases: Mapping[str, Sequence[str]],
    deprecated: Iterable[str],
    sensitive: Iterable[str] = (),
) -> bool:
    """Install the registry once and return whether this call installed it."""
    if _registry:
        return False

    frozen_aliases = {name: tuple(names) for name, names in aliases.items()}
    registry = _Registry(
        supported=frozenset(supported),
        aliases=MappingProxyType(frozen_aliases),
        alias_targets=frozenset(alias for names in frozen_aliases.values() for alias in names),
        deprecated=frozenset(deprecated),
        sensitive=frozenset(sensitive),
    )
    # With a fixed built-in key, setdefault publishes the fully built snapshot atomically
    # on CPython, including free-threaded builds. There is no application lock or
    # partially installed registry for a forked child to inherit.
    return _registry.setdefault(None, registry) is registry


def get_aliases(name: str) -> Sequence[str]:
    """Return the registered legacy names for name, or an empty sequence."""
    registry = _registry.get(None)
    return registry.aliases.get(name, ()) if registry is not None else ()


def is_sensitive(name: str) -> bool:
    """Return whether name is registered as sensitive; an unknown key is not classified."""
    registry = _registry.get(None)
    return registry is not None and name in registry.sensitive


def is_reportable(name: str) -> bool:
    """Return whether the value of the configuration name may be reported, e.g. in telemetry.

    Unlike not is_sensitive(name), this fails closed: without a registry nothing is known to be safe, so
    nothing is reportable.
    """
    registry = _registry.get(None)
    return registry is not None and name not in registry.sensitive


def _get_env_value(key: str) -> Optional[str]:
    """Return the environment value, masking empty values for OTel config variables (OTel specification requirement)"""
    value = os.environ.get(key)

    if key.startswith("OTEL_") and value == "":
        return None
    return value


def _validate_key(key: str, registry: Optional[_Registry]) -> None:
    """Log unsupported or deprecated configuration names when a registry is installed."""
    if registry is None or not key.startswith(("DD_", "_DD_", "OTEL_", "DATADOG_")) or key in _warned_keys:
        return

    if key not in registry.supported and key not in registry.alias_targets:
        _warned_keys.add(key)
        logger.debug("Unsupported Datadog configuration variable accessed: %s", key)
    elif key in registry.deprecated:
        _warned_keys.add(key)
        logger.debug("Deprecated Datadog configuration variable accessed: %s", key)


class EnvConfig(MutableMapping[str, str]):
    """A MutableMapping wrapper around os.environ.

    Serves as the centralized entry point for all environment variable access
    in dd-trace-py. Empty OTEL_* values are excluded from reads and iteration.
    Writes and deletes operate directly on os.environ.

    Validates that DD_*/_DD_*/OTEL_*/DATADOG_* accesses use registered
    configuration variables from supported-configurations.json.
    """

    def __getitem__(self, key: str) -> str:
        registry = _registry.get(None)
        _validate_key(key, registry)
        if (value := _get_env_value(key)) is not None:
            return value
        if registry is not None:
            for alias in registry.aliases.get(key, ()):
                if (value := _get_env_value(alias)) is not None:
                    return value
        raise KeyError(key)

    def __setitem__(self, key: str, value: str) -> None:
        _validate_key(key, _registry.get(None))
        os.environ[key] = value

    def __delitem__(self, key: str) -> None:
        del os.environ[key]

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            registry = _registry.get(None)
            _validate_key(key, registry)
            if _get_env_value(key) is not None:
                return True
            return registry is not None and any(
                _get_env_value(alias) is not None for alias in registry.aliases.get(key, ())
            )
        return key in os.environ

    def __iter__(self) -> Iterator[str]:
        return (key for key in os.environ if _get_env_value(key) is not None)

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def copy(self) -> dict[str, str]:
        return dict(self)


dd_environ = EnvConfig()
