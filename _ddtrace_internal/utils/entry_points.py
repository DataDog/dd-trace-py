"""Find the entry points of a group, each with the distribution that declares it, and decide which may load.

Code moving to ddtrace-internal finds what dd-trace-py provides through entry points: the declaring distribution
names the provider without importing it. Besides the ddtrace logger, which itself imports only the standard
library and settings.env, this module imports only the standard library.

It is the single source of the trust policy for ddtrace's internal entry-point groups: the allowlists below,
is_trusted_entry_point and first_party_entry_points.


Extracted from dd-trace-py (``ddtrace/internal/utils/entry_points.py`` at
DataDog/dd-trace-py@d18dfc7dcf0f9804cb27909ca43c86e818e601c3).
"""

import logging
import re
import sys
import typing as t

from _ddtrace_internal.logger import logger_name


if t.TYPE_CHECKING:
    from importlib.metadata import Distribution
    from importlib.metadata import EntryPoint

log = logging.getLogger(logger_name(__name__))

# EntryPoint.dist was added in Python 3.10. Annotated as a plain bool so type checkers keep both paths.
_ENTRY_POINT_HAS_DIST: bool = sys.version_info >= (3, 10)

# The distributions of the ddtrace product family, the only ones allowed to provide an internal entry-point
# group: loading an entry point runs the provider's module, and the internal groups are read while ddtrace itself
# imports, so an unrelated installed distribution must not run code merely because ddtrace starts. ddtrace and
# ddtrace-serverless publish the ddtrace package (setup.py PACKAGE_NAME); ddtrace-internal is the first package
# dd-trace-py is split into (the datadog-apm-python repository). Only names Datadog already publishes are listed: an
# unregistered name could be published by anyone. Each split package adds its name here, and its namespace to
# FIRST_PARTY_MODULE_PREFIXES once its final name is registered.
#
# Listed in preference order, which first_party_entry_points keeps: when several installed distributions provide
# the same group, the first one found wins. The products (ddtrace, ddtrace-serverless) come before the packages
# split out of them, so a split package such as ddtrace-testing reports its own identity only when ddtrace is not
# installed. Insert a new name after the products that depend on it.
FIRST_PARTY_DISTRIBUTIONS = (
    "ddtrace",
    "ddtrace-serverless",
    "ddtrace-internal",
    "ddtrace-testing",  # port-deviation: the split package's distribution must be listed upstream
)

# The module namespaces the family ships, paired with the distribution names by the split's naming scheme: each
# split package owns a _ddtrace_<name> namespace, and modules that keep their public path stay under ddtrace.
# Every prefix ends with the package separator, so a lookalike module name (ddtracefoo, _ddtrace_internalfoo)
# matches none of them.
FIRST_PARTY_MODULE_PREFIXES = frozenset(
    {
        "ddtrace.",
        "_ddtrace_internal.",
        "_ddtrace_testing.",  # port-deviation: and its namespace
    }
)


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def distribution_name(dist: "Distribution") -> str:
    """Return the PEP 503 normalized name of dist, e.g. ddtrace-internal, or "" when its metadata has none."""
    # Check before indexing: indexing a missing key warns (DeprecationWarning, Python 3.12+) and raises KeyError
    # from importlib_metadata 8 on. Bound once, as each dist.metadata access re-reads the file.
    metadata = dist.metadata
    return _normalize((metadata["Name"] if "Name" in metadata else None) or "")


def entry_point_module_path(entry_point: "EntryPoint") -> str:
    """Return the module named by the entry point's value, without its object part (mod:obj gives mod)."""
    return entry_point.value.partition(":")[0]


def is_first_party_module(module_path: str) -> bool:
    """Return whether module_path lies under one of the FIRST_PARTY_MODULE_PREFIXES namespaces."""
    return any(module_path.startswith(prefix) for prefix in FIRST_PARTY_MODULE_PREFIXES)


def is_trusted_entry_point(entry_point: "EntryPoint", dist: "Distribution") -> bool:
    """Return whether entry_point may be loaded from dist.

    Both the declaring distribution (a FIRST_PARTY_DISTRIBUTIONS name, normalized) and the module the entry
    point resolves into (under a FIRST_PARTY_MODULE_PREFIXES prefix) must be trusted. The module-path check is
    the stronger guard: a distribution name is self-declared metadata and can be spoofed, while code outside
    the family's namespaces cannot be part of its distributions. Use this before entry_point.load().
    """
    return distribution_name(dist) in FIRST_PARTY_DISTRIBUTIONS and is_first_party_module(
        entry_point_module_path(entry_point)
    )


def entry_points_with_distributions(group: str) -> list[tuple["EntryPoint", "Distribution"]]:
    """Return the entry points of group with their distributions, in sys.path order.

    Like importlib.metadata.entry_points(), a distribution installed twice counts once: the first on the path.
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
    """Return the trusted entry points of group, in FIRST_PARTY_DISTRIBUTIONS preference order.

    Each first-party distribution is looked up by name, so unrelated metadata is never read. Untrusted entry
    points they declare are refused with a warning; no entry point is loaded.
    """
    import importlib.metadata as importlib_metadata

    trusted = []
    for name in FIRST_PARTY_DISTRIBUTIONS:
        try:
            dist = importlib_metadata.distribution(name)
            candidates = [ep for ep in dist.entry_points if ep.group == group]
            for entry_point in candidates:
                if is_trusted_entry_point(entry_point, dist):
                    trusted.append((entry_point, dist))
                else:
                    log.warning("Refusing to load %s entry point '%s' from '%s'", group, entry_point.value, name)
        except importlib_metadata.PackageNotFoundError:
            continue
        except Exception:
            log.debug("Failed to read %s entry points from '%s'", group, name, exc_info=True)
    return trusted
