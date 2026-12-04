"""Bridge: this module *is* ``_ddtrace_internal.settings.process_tags``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.settings._core import DDConfig as DDConfig  # noqa: F401
    from _ddtrace_internal.settings.process_tags import ProcessTagsConfig as ProcessTagsConfig  # noqa: F401
    from _ddtrace_internal.settings.process_tags import process_tags_config as process_tags_config  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings.process_tags")
