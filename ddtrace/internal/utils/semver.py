"""Keep the legacy import path for :mod:`_ddtrace_internal.utils.semver`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.utils.semver import pep440_to_semver as pep440_to_semver
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.semver")
