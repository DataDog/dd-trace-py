import importlib
import typing as t

from ddtrace.internal._entry_points_snapshot import ENTRY_POINTS as _SNAPSHOT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.entry_points import distribution_name
from ddtrace.internal.utils.entry_points import entry_points_with_distributions
from ddtrace.internal.utils.entry_points import is_trusted_entry_point


log = get_logger(__name__)

# ddtrace's entry-point groups are internal-only. We reject plugins from any
# distribution outside the ddtrace product family to prevent supply-chain attacks
# where a malicious third-party package registers a plugin that would be
# automatically loaded into every instrumented process. The allowlists are shared
# by every internal entry-point group and live in ddtrace.internal.utils.entry_points;
# see there for what they contain and why the module-path check is the stronger
# guard.


class _SnapshotDistribution:
    """Stands in for ddtrace's distribution for the entry points of _entry_points_snapshot."""

    metadata = {"Name": "ddtrace"}


class _SnapshotEntryPoint:
    """An entry point of ddtrace's own pyproject.toml, loadable without package metadata."""

    __slots__ = ("name", "value", "group")

    def __init__(self, name: str, value: str, group: str) -> None:
        self.name = name
        self.value = value
        self.group = group

    def load(self) -> t.Any:
        module_name, _, attribute = self.value.partition(":")
        loaded: t.Any = importlib.import_module(module_name)
        for part in attribute.split(".") if attribute else ():
            loaded = getattr(loaded, part)
        return loaded


_SNAPSHOT_DISTRIBUTION = _SnapshotDistribution()

# The distributions built from this repository's pyproject.toml (setup.py PACKAGE_NAME): their metadata declares
# exactly what the snapshot holds, so the snapshot replaces it.
_SNAPSHOT_SOURCE_DISTRIBUTIONS = frozenset({"ddtrace", "ddtrace-serverless"})


def get_entry_points(group: str) -> list[tuple[t.Any, t.Any]]:
    """Return the entry points of group, each with the distribution that declares it."""
    # ddtrace's own entry points come from the snapshot generated from its pyproject.toml, which always matches
    # the code that is running. Installed metadata can be missing (frozen apps, vendored copies) or stale (an
    # editable install made before an entry point was added), so the snapshot replaces the metadata entries of
    # the distributions built from that pyproject.toml; other distributions are still discovered through their
    # metadata.
    snapshot = [
        (_SnapshotEntryPoint(name, value, group), _SNAPSHOT_DISTRIBUTION) for name, value in _SNAPSHOT.get(group, ())
    ]
    try:
        # Each entry point is paired with its declaring distribution here, not read
        # from EntryPoint.dist: that attribute is absent from the legacy
        # entry_points() API of Python 3.9, the minimum we support, and a plugin
        # must never be trusted on its module path alone.
        found = entry_points_with_distributions(group)
    except Exception:
        if not snapshot:
            raise
        log.debug("Failed to read %s entry points from package metadata", group, exc_info=True)
        found = []
    if snapshot:
        found = [
            (entry_point, dist)
            for entry_point, dist in found
            if distribution_name(dist) not in _SNAPSHOT_SOURCE_DISTRIBUTIONS
        ]
    return snapshot + found


def is_trusted(entry_point: t.Any, dist: t.Any) -> bool:
    """Whether an entry point belongs to a first-party ddtrace distribution, logging a warning if not."""
    # Check both the declaring distribution and the entry point module path. The
    # distribution name check is a fast first filter, but it is self-declared
    # and can be spoofed. The module path check is the stronger guard: a
    # plugin whose code does not live under a first-party namespace cannot be
    # part of those distributions. Both must pass: neither alone is enough.
    if is_trusted_entry_point(entry_point, dist):
        return True
    log.warning(
        "Refusing to load %s plugin '%s' from untrusted distribution '%s' (module: %s)",
        entry_point.group,
        entry_point.name,
        distribution_name(dist),
        entry_point.value,
    )
    return False
