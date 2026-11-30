from importlib.metadata import entry_points
import typing as t

from ddtrace.internal.compat import is_at_least_py
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.entry_points import FIRST_PARTY_DISTRIBUTIONS
from ddtrace.internal.utils.entry_points import distribution_name
from ddtrace.internal.utils.entry_points import entry_point_module_path
from ddtrace.internal.utils.entry_points import is_first_party_module


log = get_logger(__name__)

# ddtrace's entry-point groups are internal-only. We reject plugins from any
# distribution outside the ddtrace product family to prevent supply-chain attacks
# where a malicious third-party package registers a plugin that would be
# automatically loaded into every instrumented process. The allowlists are shared
# with the settings registry and the telemetry stack, and live in
# ddtrace.internal.utils.entry_points; see there for what they contain and why the
# module-path check is the stronger guard.


if is_at_least_py(3, 10):

    def get_entry_points(group: str) -> list[t.Any]:
        return list(entry_points(group=group))

else:

    def get_entry_points(group: str) -> list[t.Any]:
        return [ep for _, eps in entry_points().items() for ep in eps if ep.group == group]


def is_trusted(plugin: t.Any) -> bool:
    """Whether an entry point belongs to a first-party ddtrace distribution, logging a warning if not."""
    # Check both the distribution name and the entry point module path. The
    # distribution name check is a fast first filter, but it is self-declared
    # and can be spoofed. The module path check is the stronger guard: a
    # plugin whose code does not live under a first-party namespace cannot be
    # part of those distributions.
    module_path = entry_point_module_path(plugin)
    trusted_module = is_first_party_module(module_path)
    # The legacy entry_points() API of Python < 3.10 gives no dist (the
    # attribute is absent or None): rely solely on the module path then.
    dist = getattr(plugin, "dist", None)
    dist_name: t.Optional[str] = None
    if dist is None:
        trusted_dist = True
    else:
        # Read the metadata once: Distribution.metadata parses the file on
        # every access. A missing name (malformed metadata) is untrusted.
        dist_name = distribution_name(dist)
        trusted_dist = dist_name in FIRST_PARTY_DISTRIBUTIONS
    if not (trusted_dist and trusted_module):
        log.warning(
            "Refusing to load %s plugin '%s' from untrusted distribution '%s' (module: %s)",
            plugin.group,
            plugin.name,
            dist_name,
            module_path,
        )
        return False
    return True
