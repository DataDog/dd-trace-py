"""Keep the legacy import path for :mod:`_ddtrace_internal.uwsgi`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import os as os
    from typing import Callable as Callable
    from typing import Optional as Optional

    from _ddtrace_internal.uwsgi import check_uwsgi as check_uwsgi
    from _ddtrace_internal.uwsgi import forked_without_fork_hooks as forked_without_fork_hooks
    from _ddtrace_internal.uwsgi import should_register_atexit as should_register_atexit
    from _ddtrace_internal.uwsgi import uWSGIConfigDeprecationWarning as uWSGIConfigDeprecationWarning
    from _ddtrace_internal.uwsgi import uWSGIConfigError as uWSGIConfigError
    from _ddtrace_internal.uwsgi import uWSGIMasterProcess as uWSGIMasterProcess
    from _ddtrace_internal.uwsgi import will_fork_without_fork_hooks as will_fork_without_fork_hooks
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.uwsgi")
