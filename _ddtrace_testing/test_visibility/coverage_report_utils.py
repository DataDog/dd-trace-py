"""Shared utilities for coverage report uploads across V2 and V3 plugins.

Extracted from dd-trace-py (``ddtrace/internal/test_visibility/coverage_report_utils.py`` at
DataDog/dd-trace-py@d18dfc7dcf0f9804cb27909ca43c86e818e601c3).
"""

import logging
import time
import typing as t

from _ddtrace_internal.logger import logger_name
from _ddtrace_internal.settings import env
from _ddtrace_internal.utils.cache import cached


# Use stdlib logging here, named with logger_name so it stays under the ddtrace logger once this module moves.
log = logging.getLogger(logger_name(__name__))

_CODE_COVERAGE_FLAGS_ENV_VAR = "DD_CODE_COVERAGE_FLAGS"
_MAX_CODE_COVERAGE_FLAGS = 32


def _parse_code_coverage_flags(raw_flags: t.Optional[str]) -> tuple[str, ...]:
    if not raw_flags:
        return ()

    flags = tuple(flag.strip() for flag in raw_flags.split(",") if flag.strip())
    if len(flags) > _MAX_CODE_COVERAGE_FLAGS:
        log.warning(
            "Code coverage report flags will be omitted because %d flags were provided, exceeding the maximum of %d",
            len(flags),
            _MAX_CODE_COVERAGE_FLAGS,
        )
        return ()

    return flags


@cached(maxsize=1)
def _get_code_coverage_flags() -> tuple[str, ...]:
    return _parse_code_coverage_flags(env.get(_CODE_COVERAGE_FLAGS_ENV_VAR))


def create_coverage_report_event(
    coverage_format: str,
    tags: t.Optional[dict[str, str]] = None,
) -> dict[str, t.Any]:
    """
    Create the event JSON payload for coverage report upload.

    This function is used by Pytest plugins V2 (CI Visibility), V3 (Testing)

    Args:
        coverage_format: The format of the coverage report (e.g., 'lcov', 'cobertura')
        tags: Tags to include. Only git.*, ci.*, and pr.* prefixed tags are included in the event.

    Returns:
        Dictionary with event data ready for upload
    """
    event: dict[str, t.Any] = {
        "type": "coverage_report",
        "format": coverage_format,
        "timestamp": int(time.time() * 1000),
    }

    flags = _get_code_coverage_flags()
    if flags:
        event["report.flags"] = list(flags)

    # Add only git.*, ci.*, and pr.* tags.
    if tags:
        for key, value in tags.items():
            if not value:
                continue

            if key.startswith(("git.", "ci.", "pr.")):
                event[key] = value

    return event
