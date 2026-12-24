"""Keep the legacy import path for :mod:`_ddtrace_internal.utils.entry_points`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from importlib.metadata import Distribution as Distribution
    from importlib.metadata import EntryPoint as EntryPoint
    import logging as logging
    import re as re
    import sys as sys
    import typing as t  # noqa: F401

    from _ddtrace_internal.utils.entry_points import _ENTRY_POINT_HAS_DIST as _ENTRY_POINT_HAS_DIST
    from _ddtrace_internal.utils.entry_points import FIRST_PARTY_DISTRIBUTIONS as FIRST_PARTY_DISTRIBUTIONS
    from _ddtrace_internal.utils.entry_points import FIRST_PARTY_MODULE_PREFIXES as FIRST_PARTY_MODULE_PREFIXES
    from _ddtrace_internal.utils.entry_points import _normalize as _normalize
    from _ddtrace_internal.utils.entry_points import distribution_name as distribution_name
    from _ddtrace_internal.utils.entry_points import entry_point_module_path as entry_point_module_path
    from _ddtrace_internal.utils.entry_points import entry_points_with_distributions as entry_points_with_distributions
    from _ddtrace_internal.utils.entry_points import first_party_entry_points as first_party_entry_points
    from _ddtrace_internal.utils.entry_points import is_first_party_module as is_first_party_module
    from _ddtrace_internal.utils.entry_points import is_trusted_entry_point as is_trusted_entry_point
    from _ddtrace_internal.utils.entry_points import log as log

    from ddtrace.internal.logger import logger_name as logger_name
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.entry_points")
