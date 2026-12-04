"""Bridge: this module *is* ``_ddtrace_testing.internal.dynamic_atr_retries``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from functools import lru_cache as lru_cache  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        _MAX_RETRIES_PER_BUCKET as _MAX_RETRIES_PER_BUCKET,  # noqa: F401
    )
    from _ddtrace_testing.internal.dynamic_atr_retries import _RETRY_BUCKET_COUNT as _RETRY_BUCKET_COUNT  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        DYNAMIC_ATR_BUCKETS_ENV as DYNAMIC_ATR_BUCKETS_ENV,  # noqa: F401
    )
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        DYNAMIC_ATR_ENABLED_ENV as DYNAMIC_ATR_ENABLED_ENV,  # noqa: F401
    )
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        DynamicATRRetriesHandler as DynamicATRRetriesHandler,  # noqa: F401
    )
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        dynamic_retries_for_duration as dynamic_retries_for_duration,
    )  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import get_retries_buckets as get_retries_buckets  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        is_dynamic_retries_enabled as is_dynamic_retries_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.dynamic_atr_retries import log as log  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import AutoTestRetriesHandler as AutoTestRetriesHandler  # noqa: F401
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.test_data import Test as Test  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestStatus as TestStatus  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.dynamic_atr_retries")
