"""Bridge: this module *is* ``_ddtrace_internal.settings._core``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from enum import Enum as Enum  # noqa: F401

    from _ddtrace_internal.settings._core import FLEET_CONFIG as FLEET_CONFIG  # noqa: F401
    from _ddtrace_internal.settings._core import FLEET_CONFIG_IDS as FLEET_CONFIG_IDS  # noqa: F401
    from _ddtrace_internal.settings._core import LOCAL_CONFIG as LOCAL_CONFIG  # noqa: F401
    from _ddtrace_internal.settings._core import DDConfig as DDConfig  # noqa: F401
    from _ddtrace_internal.settings._core import ValueSource as ValueSource  # noqa: F401
    from envier import Env as Env  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._core")
