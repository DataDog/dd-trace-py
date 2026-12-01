"""Centralized environment variable access for dd-trace-py.

This module provides a configuration-aware view of os.environ, enabling
centralized control and validation of all environment variable access in
ddtrace.

All DD_*/_DD_*/OTEL_*/DATADOG_* environment variable accesses are validated
against the registry in supported-configurations.json. Unregistered variables
produce a debug log.

Reads also honor the registry's CONFIGURATION_ALIASES: a read for a
canonical name falls back to its registered legacy aliases if the canonical
is unset. Aliases registered here must be pure renames (same value space) —
translations like OTEL→DD belong in _otel_remapper.py instead.

The registry also lists the sensitive configurations, whose values must never be reported (e.g. in telemetry).
get_aliases, is_sensitive and is_reportable expose aliases and sensitivity to other shared code.

This module does not import the registry at import time. The registry is resolved lazily, the first time a
lookup needs it (validation, aliases or sensitivity), in this order of precedence:

1. An explicit register_supported_configurations call made before that first lookup. The first registration
   wins; later calls, and the entry point, are ignored.
2. The module named by the ddtrace_internal.supported_configurations entry point, which must provide
   SUPPORTED_CONFIGURATIONS, CONFIGURATION_ALIASES, DEPRECATED_CONFIGURATIONS and SENSITIVE_CONFIGURATIONS. It
   is looked up once and cached. Providers are only loaded when they are declared by a first-party ddtrace
   distribution and resolve into its module namespaces (the policy
   ddtrace.internal.utils.entry_points.first_party_entry_points applies to every internal group); other providers
   are skipped with a warning. If no trusted provider is found, or it fails to load, one message is logged and
   the registry stays unregistered.

The whole registry is installed with a single assignment, so a lookup sees either no registry or a complete one.
No lock is held while it loads: first lookups that race in different threads, or in different greenlets of one
thread, each run their own load, and the first complete registry installed wins. The duplicate load is cheap,
since the provider module is imported once and then cached in sys.modules. Only the loader's own lookups, made
while the provider module imports, proceed unregistered: a contextvars flag tells them apart, and it is per
execution context, so greenlets are told apart from each other exactly like threads, with or without gevent's
monkey-patching.

A racing lookup sees the complete registry as long as the provider import does not switch greenlets partway
through, the premise the load already relied on: it does only blocking file I/O, and its nested env reads do
none. If a resolver greenlet did switch mid-import, a sibling greenlet re-entering the import would get the
half-initialised provider module, since CPython's per-module import lock is reentrant on the OS-thread ident
the greenlets share. Its load then fails into the warning path, logging one warning with a traceback, and that
lookup reads unregistered; the resolver still installs the registry for the lookups that follow.

While unregistered, no key is validated (so nothing is logged), no aliases are applied, i.e. reads look up the
exact key in os.environ, and no configuration is known to be sensitive. Since that does not make them safe to
report, is_reportable fails closed: nothing is reportable without a registry.

The provider is found through installation metadata, so an environment without it — a source tree on sys.path
with no dist-info directories, or a bundle such as PyInstaller or a zipapp — provides no entry point and never
registers a registry: aliases, validation and sensitivity silently do not apply.
"""

from _thread import allocate_lock as _allocate_lock
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence
import contextvars
import logging
import os
from types import MappingProxyType
from typing import Any
from typing import NamedTuple
from typing import Optional


# Use stdlib logging here instead of ddtrace.internal.logger.get_logger.
# ddtrace/internal/logger.py imports ddtrace.internal.settings.env, so using
# get_logger() would create a circular import at module-load time.
logger = logging.getLogger(__name__)


class _Registry(NamedTuple):
    """The installed supported-configurations registry.

    It is only ever replaced as a whole, never updated in place: the set fields are frozensets, and the alias
    mapping is a read-only proxy over tuple copies of the registered alias lists (see _freeze_aliases).
    """

    supported: frozenset[str]
    deprecated: frozenset[str]
    aliases: Mapping[str, Sequence[str]]
    # Every registered alias, so that validation accepts the legacy names too.
    alias_targets: frozenset[str]
    sensitive: frozenset[str]


# None until a registry is installed. Readers take one snapshot of it per lookup, never a field from each of
# two different registries.
_registry: Optional[_Registry] = None
_warned_keys: set[str] = set()

ENTRY_POINT_GROUP = "ddtrace_internal.supported_configurations"
# Set once the registry has been resolved (from an explicit registration or the entry point), even if that
# found nothing, so that the entry point is looked up at most once per process in the common, uncontended case.
_resolved = False
# Marks this execution context as mid-load, so that the loader's own lookups (the provider module reads
# configuration as it imports) proceed unregistered instead of recursing into the load. A contextvars flag is
# per greenlet as well as per thread: other threads and sibling greenlets of the loader do not see it, and run
# their own load.
_resolving: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ddtrace_internal_settings_env_resolving", default=False
)
# Makes the check-then-assign in _install atomic, so that the first registration wins deterministically over an
# entry-point load in flight. The raw _thread lock (the unpatched C primitive ddtrace.internal.locks also uses)
# is taken deliberately: gevent's monkey-patched threading.Lock must not be shared with ddtrace's real threads,
# and this module loads before the logger, so it must not import anything that reaches the logger. It cannot
# deadlock greenlets: it is held only across pure assignments, with no I/O, import or call that could switch to
# another greenlet, so no other greenlet of the holding thread can run, let alone wait on it, while it is held.
_install_lock = _allocate_lock()


# A fork leaves only the forking thread in the child, so two pieces of resolution state can be stranded there.
# The install lock is held by another thread if the fork lands inside its short install window, and the child's
# next install would wait on it forever. And the context is copied across fork: a child forked from inside the
# load inherits the flag set, and if it never returns into the loader's frame (a fork-started multiprocessing
# child runs its target and exits), its lookups would proceed unregistered forever. Recreating the lock and
# clearing the flag lets the child resolve; _resolved and _registry are inherited untouched, so a registry that
# finished installing stays installed.
def after_fork_in_child() -> None:
    """Reset the resolution state in a forked child; idempotent, see the comments at the registration sites."""
    global _install_lock
    _install_lock = _allocate_lock()
    _resolving.set(False)


# Registered with the stdlib hook directly, not through ddtrace.internal.forksafe: the hazard window opens
# with the first resolution, which can happen while ddtrace itself is still importing (the registry module
# reads configuration as it loads), so the hook must exist from this module's import. And this module
# loads before the logger: forksafe's imports reach the native and settings packages, which would both cycle
# here and drag the native extension into the standalone future of this module. ddtrace.internal.entry_points
# registers this same reset with forksafe's shared child-hook registry too (see there), so fork paths that run
# ddtrace's hooks instead of os.fork — uWSGI spawns workers with a C-level fork — reset it as well. The reset
# is idempotent, so an ordinary os.fork child that runs both is unaffected. Like forksafe, register only
# where fork is.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=after_fork_in_child)


def _load_entry_point_module(group: str) -> Any:
    """Return the module the first first-party entry point of group declares, or None if there is none.

    Providers from any other distribution, or resolving outside the family's module namespaces, are refused with
    a warning: loading one would execute third-party code during ordinary ddtrace imports.
    """
    # Imported here, deliberately: this module must load on its own, without the ddtrace package (it is loaded
    # from its file before ddtrace exists, and moves to ddtrace-internal that way), and the helper lives under
    # ddtrace, whose import would otherwise pull the whole package in. The import costs nothing on startup: it
    # runs on the first registry lookup, which is already deferred, and imports only the standard library.
    from ddtrace.internal.utils.entry_points import first_party_entry_points

    if trusted := first_party_entry_points(group):
        return trusted[0][0].load()
    return None


def _freeze_aliases(aliases: Mapping[str, Sequence[str]]) -> Mapping[str, Sequence[str]]:
    """Return a read-only copy of aliases, with tuple values, detached from the caller's mapping and lists."""
    return MappingProxyType({name: tuple(names) for name, names in aliases.items()})


def _install(
    supported: Iterable[str],
    aliases: Mapping[str, Sequence[str]],
    deprecated: Iterable[str],
    sensitive: Iterable[str],
) -> bool:
    """Install the registry unless one is already installed; return whether this call installed it."""
    global _registry

    # Built before taking the lock: iterating the inputs may run arbitrary code.
    frozen_aliases = _freeze_aliases(aliases)
    registry = _Registry(
        supported=frozenset(supported),
        deprecated=frozenset(deprecated),
        aliases=frozen_aliases,
        alias_targets=frozenset(alias for names in frozen_aliases.values() for alias in names),
        sensitive=frozenset(sensitive),
    )
    with _install_lock:
        if _registry is not None:
            return False
        _registry = registry
        return True


def _resolve() -> None:
    """Resolve the registry from the entry point, unless one is already registered. Never raises.

    No lock is held across the load: concurrent first lookups each load and install the registry, and the first
    install wins (see the module docstring for when a racing lookup reads unregistered instead). Re-entry from the
    loader itself, the provider module performing an env lookup while it imports, returns immediately,
    unregistered, instead of recursing; the outer call installs the registry before it returns.
    """
    global _resolved

    if _resolved:
        return
    if _resolving.get():
        # This execution context is already loading the registry: the one it installs serves the next lookups.
        return
    token = _resolving.set(True)
    try:
        if _registry is None:
            try:
                module = _load_entry_point_module(ENTRY_POINT_GROUP)
                if module is not None:
                    # Skipped if a registration, or a concurrent resolution, installed a registry meanwhile.
                    _install(
                        module.SUPPORTED_CONFIGURATIONS,
                        module.CONFIGURATION_ALIASES,
                        module.DEPRECATED_CONFIGURATIONS,
                        module.SENSITIVE_CONFIGURATIONS,
                    )
            except Exception:
                logger.warning(
                    "Could not load the supported configurations registry; configurations are not validated",
                    exc_info=True,
                )
    finally:
        _resolving.reset(token)
        _resolved = True


def register_supported_configurations(
    supported: Iterable[str],
    aliases: Mapping[str, Sequence[str]],
    deprecated: Iterable[str],
    sensitive: Iterable[str] = (),
) -> bool:
    """Register the supported-configurations registry. The first registration wins.

    An explicit registration takes precedence over the ddtrace_internal.supported_configurations entry point,
    provided it happens before the first lookup that needs the registry, which resolves the entry point.

    Returns True if this call installed the registry, False if one was already registered or resolved from the
    entry point. A registration still succeeds after a lookup that found no entry point.
    """
    global _resolved

    if _registry is not None:
        return False
    if _resolving.get():
        # Called from inside the entry-point load: the registry it is installing wins.
        return False
    if not _install(supported, aliases, deprecated, sensitive):
        # A concurrent resolution or registration installed a registry first.
        return False
    _resolved = True
    return True


def get_aliases(name: str) -> Sequence[str]:
    """Return the registered legacy aliases of the canonical configuration name, or none."""
    if not _resolved:
        _resolve()
    registry = _registry
    return () if registry is None else registry.aliases.get(name, ())


def is_sensitive(name: str) -> bool:
    """Return whether the configuration name is registered as sensitive, i.e. its value must not be reported."""
    if not _resolved:
        _resolve()
    registry = _registry
    return registry is not None and name in registry.sensitive


def is_reportable(name: str) -> bool:
    """Return whether the value of the configuration name may be reported, e.g. in telemetry.

    Unlike not is_sensitive(name), this fails closed: without a registry nothing is known to be safe, so
    nothing is reportable.
    """
    if not _resolved:
        _resolve()
    registry = _registry
    return registry is not None and name not in registry.sensitive


def _get_env_value(key: str) -> Optional[str]:
    """Return the environment value, masking empty values for OTel config variables (OTel specification requirement)"""
    value = os.environ.get(key)

    if key.startswith("OTEL_") and value == "":
        return None
    return value


def _validate_key(key: str) -> None:
    """Warn if a DD_*/_DD_*/OTEL_*/DATADOG_* key is not in the supported-configurations registry.

    Keys that are registered aliases of a supported configuration are also accepted.
    Each unsupported key is warned about at most once per process.
    """
    if not _resolved:
        _resolve()
    registry = _registry
    if registry is None:
        return

    if not (key.startswith("DD_") or key.startswith("_DD_") or key.startswith("OTEL_") or key.startswith("DATADOG_")):
        return

    if key in _warned_keys:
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
        _validate_key(key)
        if (value := _get_env_value(key)) is not None:
            return value
        if (registry := _registry) is not None:  # resolved by _validate_key
            for alias in registry.aliases.get(key, ()):
                if (value := _get_env_value(alias)) is not None:
                    return value
        raise KeyError(key)

    def __setitem__(self, key: str, value: str) -> None:
        _validate_key(key)
        os.environ[key] = value

    def __delitem__(self, key: str) -> None:
        del os.environ[key]

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            _validate_key(key)
            if _get_env_value(key) is not None:
                return True
            if (registry := _registry) is None:  # resolved by _validate_key
                return False
            return any(_get_env_value(alias) is not None for alias in registry.aliases.get(key, ()))
        return key in os.environ

    def __iter__(self) -> Iterator[str]:
        return (key for key in os.environ if _get_env_value(key) is not None)

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def copy(self) -> dict[str, str]:
        return dict(self)


dd_environ = EnvConfig()
