"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.data`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import platform as platform
    import sys as sys
    import sysconfig as sysconfig

    from _ddtrace_internal.telemetry.data import _format_version_info as _format_version_info
    from _ddtrace_internal.telemetry.data import _get_application as _get_application
    from _ddtrace_internal.telemetry.data import _get_container_id as _get_container_id
    from _ddtrace_internal.telemetry.data import _get_os_version as _get_os_version
    from _ddtrace_internal.telemetry.data import _get_sysconfig_var as _get_sysconfig_var
    from _ddtrace_internal.telemetry.data import get_application as get_application
    from _ddtrace_internal.telemetry.data import get_host_info as get_host_info
    from _ddtrace_internal.telemetry.data import get_python_config_vars as get_python_config_vars

    from ddtrace.internal import process_tags as process_tags
    from ddtrace.internal.constants import DEFAULT_SERVICE_NAME as DEFAULT_SERVICE_NAME
    from ddtrace.internal.container import get_container_info as get_container_info
    from ddtrace.internal.telemetry.inputs import get_library as get_library
    from ddtrace.internal.utils.cache import cached as cached
    from ddtrace.internal.utils.cache import callonce as callonce

    from ..hostname import get_hostname as get_hostname
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.data")
