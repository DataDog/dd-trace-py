"""Extracted from dd-trace-py (``ddtrace/internal/settings/third_party.pyi`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from _ddtrace_internal.settings._core import DDConfig

class ThirdPartyDetectionConfig(DDConfig):
    excludes: set[str]
    includes: set[str]

config: ThirdPartyDetectionConfig
