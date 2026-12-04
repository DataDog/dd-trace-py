"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest._xdist``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_testing.internal.dynamic_atr_retries import (
        dynamic_retries_for_duration as dynamic_retries_for_duration,
    )  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import get_retries_buckets as get_retries_buckets  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        is_dynamic_retries_enabled as is_dynamic_retries_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest._protocols import TestOptPluginProtocol as TestOptPluginProtocol  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        _CRASH_RETRY_READY_WORKER_INPUT as _CRASH_RETRY_READY_WORKER_INPUT,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import _CRASH_RETRY_REASON as _CRASH_RETRY_REASON  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        _CRASH_RETRY_STATE_WORKER_INPUT as _CRASH_RETRY_STATE_WORKER_INPUT,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        _DD_COVERAGE_UPLOAD_DELEGATED_WORKER_INPUT as _DD_COVERAGE_UPLOAD_DELEGATED_WORKER_INPUT,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import CrashRetryBudget as CrashRetryBudget  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import XdistTestOptPlugin as XdistTestOptPlugin  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import no_auto_retry_path as no_auto_retry_path  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        read_atr_crash_retry_state as read_atr_crash_retry_state,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.xdist import is_xdist_worker_process as is_xdist_worker_process  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import AutoTestRetriesHandler as AutoTestRetriesHandler  # noqa: F401
    from _pytest.reports import TestReport as TestReport  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest._xdist")
