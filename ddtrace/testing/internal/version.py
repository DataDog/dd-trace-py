"""The version of the distribution that ships ddtrace.testing.

Like ddtrace.version, a module of its own to avoid circular imports. The test-event writer reports it as
every event's library_version, and the events must not depend on more of ddtrace than the distribution that
ships them: ddtrace in dd-trace-py, where ddtrace.testing still lives, and ddtrace-testing's own version
once the package is split out, without importing ddtrace or its telemetry.
"""

import importlib.metadata


__all__ = ["__version__"]

__version__: str

try:
    __version__ = importlib.metadata.version("ddtrace-testing")
except Exception:
    try:
        # packages_distributions() is keyed by top-level import name only, so look up the package that
        # contains this module: ddtrace in dd-trace-py, the split package's own once it is extracted.
        _distributions = importlib.metadata.packages_distributions().get(__name__.partition(".")[0])
        __version__ = importlib.metadata.version(_distributions[0] if _distributions else "ddtrace")
    except Exception:
        __version__ = "0.0.0"
