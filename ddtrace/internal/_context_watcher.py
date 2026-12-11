import sys

from ddtrace.internal import core
from ddtrace.internal.compat import is_at_least_py


PYTHON_CONTEXT_SWITCH_EVENT = "python.context.switch"

# Dispatched when the listeners for PYTHON_CONTEXT_SWITCH_EVENT change, so integrations that
# skipped their context-switch fallback at patch time, when publication was not needed yet,
# install it once it is. Handlers re-check context_switches_require_fallback() first.
PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED = "python.context.switch.listeners_changed"


if sys.implementation.name == "cpython" and is_at_least_py(3, 14):
    from ddtrace.internal.native._native import is_context_watcher_registered as is_context_watcher_registered
    from ddtrace.internal.native._native import register_context_watcher as register_context_watcher

else:

    def is_context_watcher_registered() -> bool:
        return False

    def register_context_watcher() -> bool:
        return False


def context_switches_require_fallback() -> bool:
    """Whether integrations must publish context switches that the native watcher cannot observe."""
    return core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT) and not is_context_watcher_registered()
