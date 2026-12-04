"""Format version strings as the SemVer the Agent expects.

Only the standard library is imported, so modules that must not pull in the rest of ddtrace's startup — the
vendored packaging, ddtrace.version — format versions exactly like ddtrace.internal.utils.version does.


Extracted from dd-trace-py (``ddtrace/internal/utils/semver.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""


def pep440_to_semver(version: str) -> str:
    """Format a PEP 440 version as the SemVer the Agent expects, e.g. 1.7.1rc2 as 1.7.1-rc2.

    The library uses a PEP 440-compliant versioning scheme, but the Agent spec requires a SemVer-compliant
    one, and versions like 1.7.1rc2.dev3+gf258c7d9 are not. The easiest fix is to replace the first occurrence
    of "rc" or ".dev" with "-rc" or "-dev": other than X.Y.Z, SemVer allows -<pre-release>+<build identifier>,
    so e.g. 1.7.1-rc2.dev3+gf258c7d9 is valid.
    """
    if "rc" in version and "-rc" not in version:
        return version.replace("rc", "-rc", 1)
    if ".dev" in version:
        return version.replace(".dev", "-dev", 1)
    return version
