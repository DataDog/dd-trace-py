"""Extracted from dd-trace-py (``ddtrace/internal/settings/process_tags.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from _ddtrace_internal.settings._core import DDConfig


class ProcessTagsConfig(DDConfig):
    __prefix__ = "dd"

    enabled = DDConfig.v(
        bool,
        "experimental.propagate.process.tags.enabled",
        default=True,
        help="Enables process tags in products payload",
    )


process_tags_config = ProcessTagsConfig()
