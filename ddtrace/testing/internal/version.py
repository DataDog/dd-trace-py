"""The version of the distribution that ships ddtrace.testing.

Like ddtrace.version, a module of its own to avoid circular imports. The test-event writer reports it as
every event's library_version, and the events must not depend on more of ddtrace than the distribution that
ships them: ddtrace in dd-trace-py, where ddtrace.testing still lives, and ddtrace-testing's own version
once the package is split out, without importing ddtrace or its telemetry.
"""

import importlib.metadata


__all__ = ["__version__"]

__version__: str


def _shipping_distribution() -> str:
    """Return the name of the distribution that contains this module, ddtrace unless the metadata says otherwise."""
    # packages_distributions() is keyed by top-level import name only, so look up the package that contains this
    # module: ddtrace in dd-trace-py, the split package's own once it is extracted. It needs Python 3.10, and
    # dd-trace-py is the only place the module lives until the split, so older Pythons report ddtrace.
    packages_distributions = getattr(importlib.metadata, "packages_distributions", None)
    distributions = packages_distributions().get(__name__.partition(".")[0]) if packages_distributions else None
    return str(distributions[0]) if distributions else "ddtrace"


try:
    __version__ = importlib.metadata.version("ddtrace-testing")
except Exception:
    try:
        __version__ = importlib.metadata.version(_shipping_distribution())
    except Exception:
        __version__ = "0.0.0"
