"""Extracted from dd-trace-py (``ddtrace/internal/settings/third_party.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from _ddtrace_internal.settings._core import DDConfig


class ThirdPartyDetectionConfig(DDConfig):
    __prefix__ = "dd.third_party_detection"

    excludes = DDConfig.v(
        set,
        "excludes",
        help="List of packages that should not be treated as third-party",
        help_type="List",
        default=set(),
    )
    includes = DDConfig.v(
        set,
        "includes",
        help="Additional packages to treat as third-party",
        help_type="List",
        default=set(),
    )


config = ThirdPartyDetectionConfig()
