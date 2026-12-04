"""Bridge: this module *is* ``_ddtrace_internal.uwsgi``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.uwsgi import check_uwsgi as check_uwsgi  # noqa: F401
    from _ddtrace_internal.uwsgi import forked_without_fork_hooks as forked_without_fork_hooks  # noqa: F401
    from _ddtrace_internal.uwsgi import should_register_atexit as should_register_atexit  # noqa: F401
    from _ddtrace_internal.uwsgi import uWSGIConfigDeprecationWarning as uWSGIConfigDeprecationWarning  # noqa: F401
    from _ddtrace_internal.uwsgi import uWSGIConfigError as uWSGIConfigError  # noqa: F401
    from _ddtrace_internal.uwsgi import uWSGIMasterProcess as uWSGIMasterProcess  # noqa: F401
    from _ddtrace_internal.uwsgi import will_fork_without_fork_hooks as will_fork_without_fork_hooks  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.uwsgi")
