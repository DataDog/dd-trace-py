"""Keep the legacy import path for :mod:`_ddtrace_internal.settings.process_tags`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.settings.process_tags import ProcessTagsConfig as ProcessTagsConfig
    from _ddtrace_internal.settings.process_tags import process_tags_config as process_tags_config

    from ddtrace.internal.settings._core import DDConfig as DDConfig
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings.process_tags")
