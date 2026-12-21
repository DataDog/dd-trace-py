import typing as t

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


def get_entry_points(group: str) -> list[tuple[t.Any, t.Any]]:
    """Return the entry points of group, each with the distribution that declares it."""
    # Each entry point is paired with its declaring distribution here, not read
    # from EntryPoint.dist: that attribute is absent from the legacy
    # entry_points() API of Python 3.9, the minimum we support, and a plugin
    # must never be trusted on its module path alone.
    return entry_points_with_distributions(group)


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
