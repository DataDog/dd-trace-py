"""The distribution version reported by the test-event writer."""

import importlib.metadata
import logging

from ddtrace.internal.logger import logger_name


__all__ = ["__version__"]
log = logging.getLogger(logger_name(__name__))


def _find_version() -> str:
    # Both wheel flavors ship this module under ddtrace.testing. A split package
    # supplies its own version when it ships its own writer.
    for name in ("ddtrace", "ddtrace-serverless"):
        try:
            if version := importlib.metadata.version(name):
                return version
        except Exception:
            log.debug("Could not read version metadata for %s", name, exc_info=True)
    return "0.0.0"


__version__ = _find_version()
