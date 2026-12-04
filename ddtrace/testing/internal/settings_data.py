"""Bridge: this module *is* ``_ddtrace_testing.internal.settings_data``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from dataclasses import dataclass as dataclass  # noqa: F401
    from dataclasses import field as field  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.internal.settings_data import AutoTestRetriesSettings as AutoTestRetriesSettings  # noqa: F401
    from _ddtrace_testing.internal.settings_data import (
        EarlyFlakeDetectionSettings as EarlyFlakeDetectionSettings,  # noqa: F401
    )
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.settings_data import TestManagementSettings as TestManagementSettings  # noqa: F401
    from _ddtrace_testing.internal.settings_data import TestProperties as TestProperties  # noqa: F401
    from _ddtrace_testing.internal.settings_data import log as log  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.settings_data")
