"""Bridge: this module *is* ``_ddtrace_internal.logger``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import os
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from dataclasses import dataclass as dataclass  # noqa: F401
    from dataclasses import field as field  # noqa: F401

    from _ddtrace_internal.logger import _MINF as _MINF  # noqa: F401
    from _ddtrace_internal.logger import _PACKAGE_PATHS as _PACKAGE_PATHS  # noqa: F401
    from _ddtrace_internal.logger import _PACKAGE_PREFIX as _PACKAGE_PREFIX  # noqa: F401
    from _ddtrace_internal.logger import _RATE_LIMITS as _RATE_LIMITS  # noqa: F401
    from _ddtrace_internal.logger import DAY as DAY  # noqa: F401
    from _ddtrace_internal.logger import HOUR as HOUR  # noqa: F401
    from _ddtrace_internal.logger import LOG_LEVEL_TRIE as LOG_LEVEL_TRIE  # noqa: F401
    from _ddtrace_internal.logger import MINUTE as MINUTE  # noqa: F401
    from _ddtrace_internal.logger import SECOND as SECOND  # noqa: F401
    from _ddtrace_internal.logger import LoggerPrefix as LoggerPrefix  # noqa: F401
    from _ddtrace_internal.logger import LoggingBucket as LoggingBucket  # noqa: F401
    from _ddtrace_internal.logger import LogInjectionState as LogInjectionState  # noqa: F401
    from _ddtrace_internal.logger import _buckets as _buckets  # noqa: F401
    from _ddtrace_internal.logger import _rate_limit as _rate_limit  # noqa: F401
    from _ddtrace_internal.logger import format_stack as format_stack  # noqa: F401
    from _ddtrace_internal.logger import get_log_injection_state as get_log_injection_state  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.logger import key_type as key_type  # noqa: F401
    from _ddtrace_internal.logger import log_filter as log_filter  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.logger import set_tag_rate_limit as set_tag_rate_limit  # noqa: F401
    from _ddtrace_internal.settings.env import dd_environ as env  # noqa: F401
else:
    _module = import_module("_ddtrace_internal.logger")
    # dd-trace-py keeps its own submodules in this package: keep them importable under its name.
    _module.__path__.append(os.path.dirname(__file__))
    sys.modules[__name__] = _module
