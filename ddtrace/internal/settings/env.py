"""Bridge to ``_ddtrace_internal.settings.env`` from the ``ddtrace-internal`` package.

The package module replaces this one in ``sys.modules`` at import time, so both import paths name the
same module object: one copy of its state, and patching either path patches both. ``import_module`` is
used rather than ``import a.b as c``, which can return a package attribute instead of the submodule
(``ddtrace.internal.settings.env`` is shadowed that way). The ``TYPE_CHECKING`` block only declares
the module's names for type checkers.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.settings.env import EnvConfig as EnvConfig
    from _ddtrace_internal.settings.env import _get_env_value as _get_env_value
    from _ddtrace_internal.settings.env import _Registry as _Registry
    from _ddtrace_internal.settings.env import _registry as _registry
    from _ddtrace_internal.settings.env import _validate_key as _validate_key
    from _ddtrace_internal.settings.env import _warned_keys as _warned_keys
    from _ddtrace_internal.settings.env import dd_environ as dd_environ
    from _ddtrace_internal.settings.env import get_aliases as get_aliases
    from _ddtrace_internal.settings.env import is_reportable as is_reportable
    from _ddtrace_internal.settings.env import is_sensitive as is_sensitive
    from _ddtrace_internal.settings.env import logger as logger
    from _ddtrace_internal.settings.env import register_supported_configurations as register_supported_configurations
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings.env")
