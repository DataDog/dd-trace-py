"""Bridge: this module *is* ``_ddtrace_internal.utils.signals``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.utils.signals import _exit_handlers_installed as _exit_handlers_installed  # noqa: F401
    from _ddtrace_internal.utils.signals import _install_exit_handler as _install_exit_handler  # noqa: F401
    from _ddtrace_internal.utils.signals import _raise_default as _raise_default  # noqa: F401
    from _ddtrace_internal.utils.signals import handle_signal as handle_signal  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.signals")
