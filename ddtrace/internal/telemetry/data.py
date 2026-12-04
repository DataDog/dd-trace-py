"""Bridge: this module *is* ``_ddtrace_internal.telemetry.data``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal import process_tags as process_tags  # noqa: F401
    from _ddtrace_internal.constants import DEFAULT_SERVICE_NAME as DEFAULT_SERVICE_NAME  # noqa: F401
    from _ddtrace_internal.container import get_container_info as get_container_info  # noqa: F401
    from _ddtrace_internal.hostname import get_hostname as get_hostname  # noqa: F401
    from _ddtrace_internal.telemetry.data import _format_version_info as _format_version_info  # noqa: F401
    from _ddtrace_internal.telemetry.data import _get_application as _get_application  # noqa: F401
    from _ddtrace_internal.telemetry.data import _get_container_id as _get_container_id  # noqa: F401
    from _ddtrace_internal.telemetry.data import _get_os_version as _get_os_version  # noqa: F401
    from _ddtrace_internal.telemetry.data import _get_sysconfig_var as _get_sysconfig_var  # noqa: F401
    from _ddtrace_internal.telemetry.data import get_application as get_application  # noqa: F401
    from _ddtrace_internal.telemetry.data import get_host_info as get_host_info  # noqa: F401
    from _ddtrace_internal.telemetry.data import get_python_config_vars as get_python_config_vars  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_library as get_library  # noqa: F401
    from _ddtrace_internal.utils.cache import cached as cached  # noqa: F401
    from _ddtrace_internal.utils.cache import callonce as callonce  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.data")
