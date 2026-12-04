"""Extracted from dd-trace-py (``ddtrace/testing/internal/platform.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import platform


class PlatformTag:
    # Architecture
    OS_ARCHITECTURE = "os.architecture"

    # Platform
    OS_PLATFORM = "os.platform"

    # Version
    OS_VERSION = "os.version"

    # Runtime Name
    RUNTIME_NAME = "runtime.name"

    # Runtime Version
    RUNTIME_VERSION = "runtime.version"


def get_platform_tags() -> dict[str, str]:
    """Extract configuration facet tags for OS and Python runtime."""
    return {
        PlatformTag.OS_ARCHITECTURE: platform.machine(),
        PlatformTag.OS_PLATFORM: platform.system(),
        PlatformTag.OS_VERSION: platform.release(),
        PlatformTag.RUNTIME_NAME: platform.python_implementation(),
        PlatformTag.RUNTIME_VERSION: platform.python_version(),
    }
