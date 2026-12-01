from importlib.metadata import entry_points
import typing as t

from ddtrace.internal import forksafe
from ddtrace.internal.compat import is_at_least_py
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.env import after_fork_in_child
from ddtrace.internal.utils.entry_points import FIRST_PARTY_DISTRIBUTIONS
from ddtrace.internal.utils.entry_points import FIRST_PARTY_MODULE_PREFIXES
from ddtrace.internal.utils.entry_points import distribution_name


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
    module_path, _, _ = plugin.value.partition(":")
    # dist may be absent on Python < 3.10 with the legacy entry_points() API;
    # in that case skip the dist check and rely solely on the module path. A
    # dist name that is explicitly None (malformed metadata) is treated as
    # untrusted.
    dist = getattr(plugin, "dist", None)
    # Three cases:
    #  - dist attribute absent (Python < 3.10): no dist info, skip dist check
    #  - dist is None: no dist info available, skip dist check
    #  - dist present and not None: check Name; None Name means malformed metadata → reject
    dist_name: t.Optional[str] = None
    if not hasattr(plugin, "dist") or dist is None:
        trusted_dist = True
    else:
        dist_name = dist.metadata["Name"]
        trusted_dist = dist_name is not None and distribution_name(dist) in FIRST_PARTY_DISTRIBUTIONS
    trusted_module = any(module_path.startswith(p) for p in FIRST_PARTY_MODULE_PREFIXES)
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


# env.py owns a fork reset for its registry-resolution state (the re-entry flag and the install lock) but
# cannot register it through forksafe: it loads before the logger, and forksafe's imports reach the native
# and settings packages, which would cycle there. env.py registers the reset with the stdlib
# os.register_at_fork hook itself, which covers ordinary os.fork, including one while ddtrace is still
# importing. Registering it here too puts it in the shared child-hook registry, so fork paths that run
# ddtrace's hooks instead of os.fork — uWSGI spawns workers with a C-level fork and runs
# forksafe.ddtrace_after_in_child in them — reset it as well. This module is imported before those
# consumers: products and the integration hooks load it first. The reset is idempotent, so an os.fork
# child that runs both registrations is unaffected.
forksafe.register(after_fork_in_child)
