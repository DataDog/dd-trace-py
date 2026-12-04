"""The distribution version reported by the test-event writer.

Extracted from dd-trace-py (``ddtrace/testing/internal/version.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import importlib.metadata
import logging


__all__ = ["__version__"]
from _ddtrace_internal.logger import (
    logger_name,
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too


log = logging.getLogger(
    logger_name(__name__)
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too


def _find_version() -> str:
    # Both wheel flavors ship this module under ddtrace.testing. A split package
    # supplies its own version when it ships its own writer.
    for name in ("ddtrace", "ddtrace-serverless", "ddtrace-testing"):  # port-deviation: this package ships the writer
        try:
            if version := importlib.metadata.version(name):
                return version
        except Exception:
            log.debug("Could not read version metadata for %s", name, exc_info=True)
    return "0.0.0"


__version__ = _find_version()
