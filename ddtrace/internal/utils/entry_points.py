"""Bridge: this module *is* ``_ddtrace_internal.utils.entry_points``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from importlib.metadata import Distribution as Distribution  # noqa: F401
    from importlib.metadata import EntryPoint as EntryPoint  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.utils.entry_points import _ENTRY_POINT_HAS_DIST as _ENTRY_POINT_HAS_DIST  # noqa: F401
    from _ddtrace_internal.utils.entry_points import (
        FIRST_PARTY_DISTRIBUTIONS as FIRST_PARTY_DISTRIBUTIONS,  # noqa: F401
    )
    from _ddtrace_internal.utils.entry_points import (
        FIRST_PARTY_MODULE_PREFIXES as FIRST_PARTY_MODULE_PREFIXES,  # noqa: F401
    )
    from _ddtrace_internal.utils.entry_points import _normalize as _normalize  # noqa: F401
    from _ddtrace_internal.utils.entry_points import distribution_name as distribution_name  # noqa: F401
    from _ddtrace_internal.utils.entry_points import entry_point_module_path as entry_point_module_path  # noqa: F401
    from _ddtrace_internal.utils.entry_points import (
        entry_points_with_distributions as entry_points_with_distributions,  # noqa: F401
    )
    from _ddtrace_internal.utils.entry_points import first_party_entry_points as first_party_entry_points  # noqa: F401
    from _ddtrace_internal.utils.entry_points import is_first_party_module as is_first_party_module  # noqa: F401
    from _ddtrace_internal.utils.entry_points import is_trusted_entry_point as is_trusted_entry_point  # noqa: F401
    from _ddtrace_internal.utils.entry_points import log as log  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.entry_points")
