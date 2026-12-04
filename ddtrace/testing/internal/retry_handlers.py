"""Bridge: this module *is* ``_ddtrace_testing.internal.retry_handlers``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from abc import ABC as ABC  # noqa: F401
    from abc import abstractmethod as abstractmethod  # noqa: F401
    from collections import defaultdict as defaultdict  # noqa: F401

    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.internal.constants import TAG_FALSE as TAG_FALSE  # noqa: F401
    from _ddtrace_testing.internal.constants import TAG_TRUE as TAG_TRUE  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import AttemptToFixHandler as AttemptToFixHandler  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import AutoTestRetriesHandler as AutoTestRetriesHandler  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import (
        EarlyFlakeDetectionHandler as EarlyFlakeDetectionHandler,  # noqa: F401
    )
    from _ddtrace_testing.internal.retry_handlers import RetryHandler as RetryHandler  # noqa: F401
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.test_data import Test as Test  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRun as TestRun  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestStatus as TestStatus  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.retry_handlers")
