"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest._protocols``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_testing.internal.pytest._protocols import TestOptPluginProtocol as TestOptPluginProtocol  # noqa: F401
    from _ddtrace_testing.internal.session_manager import SessionManager as SessionManager  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSession as TestSession  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest._protocols")
