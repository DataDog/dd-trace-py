"""Find the entry points of a group, each with the distribution that declares it.

Code moving to ddtrace-internal finds what dd-trace-py provides through entry points: the declaring distribution
names the provider without importing it. This module imports only the standard library, so it is usable from
modules that load before the logger, such as ``settings.env``.

It also owns the trust policy for every internal entry-point group (the settings registry, the library identity,
the products, the telemetry providers): the allowlists below and :func:`first_party_entry_points` are the single
source of it.
"""

import logging
import re
import sys
import typing as t


if t.TYPE_CHECKING:
    from importlib.metadata import Distribution
    from importlib.metadata import EntryPoint

# Stdlib logging, like the other imports: this module loads before the ddtrace logger does.
log = logging.getLogger(__name__)

# EntryPoint.dist was added in Python 3.10. Annotated as a plain bool so type checkers keep both paths.
_ENTRY_POINT_HAS_DIST: bool = sys.version_info >= (3, 10)

# The distributions of the ddtrace product family, the only ones allowed to provide an internal entry-point
# group: loading an entry point runs the provider's module, and the internal groups are read while ddtrace itself
# imports, so an unrelated installed distribution must not run code merely because ddtrace starts. ddtrace and
# ddtrace-serverless publish the ddtrace package (setup.py PACKAGE_NAME); the others are the packages dd-trace-py
# is split into (the datadog-apm-python repository), existing ones and the planned ones, each shipping the import
# namespaces listed in FIRST_PARTY_MODULE_PREFIXES.
FIRST_PARTY_DISTRIBUTIONS = frozenset(
    {
        "ddtrace",
        "ddtrace-serverless",
        "ddtrace-internal",
        "ddtrace-internal-native",
        "ddtrace-native",
        "ddtrace-native-serverless",
        "ddtrace-telemetry",
        "ddtrace-coverage",
        "ddtrace-testing",
    }
)

# The module namespaces the family ships, paired with the distribution names by the split's naming scheme: each
# package owns a `_ddtrace_<name>` namespace, and modules that keep their public path stay under `ddtrace.`
# (ddtrace-testing, for instance, ships `ddtrace.testing`). Every prefix ends with the package separator, so a
# lookalike module name (ddtracefoo, _ddtrace_testingevil) matches none of them.
FIRST_PARTY_MODULE_PREFIXES = frozenset(
    {
        "ddtrace.",
        "_ddtrace_internal.",
        "_ddtrace_internal_native.",
        "_ddtrace_native.",
        "_ddtrace_telemetry.",
        "_ddtrace_coverage.",
        "_ddtrace_testing.",
    }
)


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def distribution_name(dist: "Distribution") -> str:
    """Return the PEP 503 normalized name of dist, e.g. ddtrace-testing, or "" when its metadata has none."""
    # Check before indexing: indexing a missing key warns (DeprecationWarning, Python 3.12+) and raises KeyError
    # from importlib_metadata 8 on. Bound once, as each dist.metadata access re-reads the file.
    metadata = dist.metadata
    return _normalize((metadata["Name"] if "Name" in metadata else None) or "")


def entry_point_module_path(entry_point: "EntryPoint") -> str:
    """Return the module named by ``entry_point``'s value, without its object part (``mod:obj`` → ``mod``)."""
    return entry_point.value.partition(":")[0]


def is_first_party_module(module_path: str) -> bool:
    """Return whether module_path lies under one of the FIRST_PARTY_MODULE_PREFIXES namespaces."""
    return any(module_path.startswith(prefix) for prefix in FIRST_PARTY_MODULE_PREFIXES)


def is_trusted_entry_point(entry_point: "EntryPoint", dist: "Distribution") -> bool:
    """Return whether ``entry_point`` may be loaded from ``dist``.

    Both the declaring distribution (a FIRST_PARTY_DISTRIBUTIONS name, normalized) and the module the entry
    point resolves into (under a FIRST_PARTY_MODULE_PREFIXES prefix) must be trusted. The module-path check is
    the stronger guard: a distribution name is self-declared metadata and can be spoofed, while code outside
    the family's namespaces cannot be part of its distributions. Use this before ``entry_point.load()``.
    """
    return distribution_name(dist) in FIRST_PARTY_DISTRIBUTIONS and is_first_party_module(
        entry_point_module_path(entry_point)
    )


def entry_points_with_distributions(group: str) -> list[tuple["EntryPoint", "Distribution"]]:
    """Return the entry points of ``group`` with their distributions, in ``sys.path`` order.

    Like ``importlib.metadata.entry_points()``, a distribution installed twice counts once: the first on the path.
    Reads only metadata; no entry point is loaded.
    """
    # Imported lazily: IAST drops importlib.metadata after boot, for gevent.
    import importlib.metadata as importlib_metadata

    if _ENTRY_POINT_HAS_DIST:
        return [(ep, ep.dist) for ep in importlib_metadata.entry_points(group=group) if ep.dist is not None]

    # No EntryPoint.dist: walk the distributions instead.
    found: list[tuple[EntryPoint, Distribution]] = []
    seen: set[str] = set()
    for dist in importlib_metadata.distributions():
        name = distribution_name(dist)
        if name in seen:
            continue
        seen.add(name)
        found.extend((ep, dist) for ep in dist.entry_points if ep.group == group)
    return found


def first_party_entry_points(group: str) -> list[tuple["EntryPoint", "Distribution"]]:
    """Return the entry points of ``group`` that a first-party distribution declares, in ``sys.path`` order.

    Every other declaration is refused with a warning, whatever its group: loading an entry point runs its
    module, and the internal groups are read while ddtrace imports, so an unrelated installed distribution must
    not run code merely because ddtrace starts. The caller decides what an empty result means; reading this
    loads no entry point.
    """
    trusted = []
    for entry_point, dist in entry_points_with_distributions(group):
        if is_trusted_entry_point(entry_point, dist):
            trusted.append((entry_point, dist))
        else:
            log.warning(
                "Refusing to load %s entry point '%s' from untrusted distribution '%s' (module: %s)",
                group,
                entry_point.name,
                distribution_name(dist),
                entry_point.value,
            )
    return trusted
