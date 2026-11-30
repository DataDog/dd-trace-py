"""The version of the distribution that ships ddtrace.testing.

Like ddtrace.version, a module of its own to avoid circular imports. The test-event writer reports it as
every event's library_version, and the events must not depend on more of ddtrace than the distribution that
ships them: ddtrace in dd-trace-py, where ddtrace.testing still lives, and ddtrace-testing's own version
once the package is split out, without importing ddtrace or its telemetry.
"""

import importlib.metadata
import logging


log = logging.getLogger(__name__)

__all__ = ["__version__"]


def _shipping_distribution() -> str:
    """Return the name of the distribution that contains this module, ddtrace unless the metadata says otherwise."""
    # packages_distributions() is keyed by top-level import name only, so look up the package that contains this
    # module: ddtrace in dd-trace-py, the split package's own once it is extracted. It needs Python 3.10, and
    # dd-trace-py is the only place the module lives until the split, so older Pythons report ddtrace.
    packages_distributions = getattr(importlib.metadata, "packages_distributions", None)
    distributions = packages_distributions().get(__name__.partition(".")[0]) if packages_distributions else None
    return str(distributions[0]) if distributions else "ddtrace"


def _find_version() -> str:
    """Return the version of the distribution that ships this module, 0.0.0 when it can't be read."""
    # Direct lookups first: _shipping_distribution() scans every installed distribution, which is slow when
    # many are installed, and this module is imported at startup (pytest plugin autoload). Only a distribution
    # that ships the package under another name (ddtrace-serverless) needs the scan.
    for name in ("ddtrace-testing", "ddtrace", None):
        try:
            return importlib.metadata.version(name or _shipping_distribution())
        except Exception:
            log.debug("Distribution %s is not installed", name)
    return "0.0.0"


__version__ = _find_version()
