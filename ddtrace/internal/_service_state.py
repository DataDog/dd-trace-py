"""Bridge: this module *is* ``_ddtrace_internal._service_state``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Mapping as Mapping  # noqa: F401

    from _ddtrace_internal._service_state import _is_user_provided_service as _is_user_provided_service  # noqa: F401
    from _ddtrace_internal._service_state import _service_in_source as _service_in_source  # noqa: F401
    from _ddtrace_internal._service_state import _service_provided_early as _service_provided_early  # noqa: F401
    from _ddtrace_internal._service_state import is_user_provided_service as is_user_provided_service  # noqa: F401
    from _ddtrace_internal._service_state import (
        set_is_user_provided_service as set_is_user_provided_service,  # noqa: F401
    )
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.settings._core import FLEET_CONFIG as FLEET_CONFIG  # noqa: F401
    from _ddtrace_internal.settings._core import LOCAL_CONFIG as LOCAL_CONFIG  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal._service_state")
