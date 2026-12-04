"""Dynamic Auto Test Retries policy using duration-based retry budgets.

Extracted from dd-trace-py (``ddtrace/testing/internal/dynamic_atr_retries.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from __future__ import annotations

from functools import lru_cache
import logging
import typing as t

from _ddtrace_internal.logger import (
    logger_name,
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too
from _ddtrace_internal.settings import env
from _ddtrace_testing.internal.retry_handlers import AutoTestRetriesHandler
from _ddtrace_testing.internal.settings_data import Settings
from _ddtrace_testing.internal.test_data import Test
from _ddtrace_testing.internal.test_data import TestStatus
from _ddtrace_testing.internal.utils import asbool


log = logging.getLogger(
    logger_name(__name__)
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too

DYNAMIC_ATR_ENABLED_ENV = "DD_CIVISIBILITY_DYNAMIC_ATR_ENABLED"
DYNAMIC_ATR_BUCKETS_ENV = "DD_CIVISIBILITY_DYNAMIC_ATR_BUCKETS"
_RETRY_BUCKET_COUNT = 5
_MAX_RETRIES_PER_BUCKET = 20


def is_dynamic_retries_enabled() -> bool:
    """Return whether duration-based ATR retry budgets are enabled."""
    return asbool(env.get(DYNAMIC_ATR_ENABLED_ENV))


def get_retries_buckets() -> t.Optional[tuple[int, int, int, int, int]]:
    """Return configured ATR retry buckets, or None to use the EFD retry settings."""
    raw_buckets = env.get(DYNAMIC_ATR_BUCKETS_ENV)
    if raw_buckets is None or raw_buckets == "":
        return None

    try:
        buckets = tuple(int(value.strip()) for value in raw_buckets.split(","))
    except ValueError:
        buckets = ()

    if len(buckets) != _RETRY_BUCKET_COUNT or any(value < 1 or value > _MAX_RETRIES_PER_BUCKET for value in buckets):
        log.warning(
            "Invalid %s value %r; expected five comma-separated integers in [1, %d]",
            DYNAMIC_ATR_BUCKETS_ENV,
            raw_buckets,
            _MAX_RETRIES_PER_BUCKET,
        )
        return None

    return t.cast(tuple[int, int, int, int, int], buckets)


class DynamicATRRetriesHandler(AutoTestRetriesHandler):
    """Apply dynamic, duration-based ATR retry budgets instead of the flat per-test retry limit."""

    def __init__(self, settings: Settings, retries_buckets: t.Optional[tuple[int, int, int, int, int]] = None) -> None:
        super().__init__(settings)
        self._retries_buckets = retries_buckets
        self._max_retries_for = lru_cache(maxsize=1024)(self._get_max_retries_for)

    def _get_max_retries_for(self, test: Test) -> int:
        """Cache the initial-duration classification for every retry of a test."""
        return dynamic_retries_for_duration(
            self.settings,
            self._retries_buckets,
            test.test_runs[0].seconds_so_far(),
        )

    def should_retry(self, test: Test) -> bool:
        if test.has_passed():
            return False

        return test.last_test_run.get_status() == TestStatus.FAIL and self._retries_so_far(
            test
        ) < self._retry_limit_for(test)

    def _retry_limit_for(self, test: Test) -> int:
        if test in self._external_retry_budgets:
            return super()._retry_limit_for(test)
        return self._max_retries_for(test)


def dynamic_retries_for_duration(
    settings: Settings,
    retries_buckets: t.Optional[tuple[int, int, int, int, int]],
    duration: float,
) -> int:
    """Return the dynamic ATR retry budget selected by an initial attempt's duration."""
    efd_settings = settings.early_flake_detection
    if retries_buckets is None:
        duration_retries = efd_settings.retries_for_duration(duration)
    else:
        duration_retries = retries_buckets[efd_settings.retry_bucket_index_for_duration(duration)]
    return max(1, duration_retries)
