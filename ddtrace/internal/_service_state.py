"""Keep the legacy import path for :mod:`_ddtrace_internal._service_state`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Mapping as Mapping
    from typing import Optional as Optional

    from _ddtrace_internal._service_state import _is_user_provided_service as _is_user_provided_service
    from _ddtrace_internal._service_state import _service_in_source as _service_in_source
    from _ddtrace_internal._service_state import _service_provided_early as _service_provided_early
    from _ddtrace_internal._service_state import is_user_provided_service as is_user_provided_service
    from _ddtrace_internal._service_state import set_is_user_provided_service as set_is_user_provided_service

    from ddtrace.internal.settings import env as env
    from ddtrace.internal.settings._core import FLEET_CONFIG as FLEET_CONFIG
    from ddtrace.internal.settings._core import LOCAL_CONFIG as LOCAL_CONFIG
else:
    sys.modules[__name__] = import_module("_ddtrace_internal._service_state")
