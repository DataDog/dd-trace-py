"""Keep the legacy import path for :mod:`_ddtrace_internal.utils.fnv`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.utils.fnv import FNV1_64_INIT as FNV1_64_INIT
    from _ddtrace_internal.utils.fnv import FNV_64_PRIME as FNV_64_PRIME
    from _ddtrace_internal.utils.fnv import _get_byte as _get_byte
    from _ddtrace_internal.utils.fnv import fnv as fnv
    from _ddtrace_internal.utils.fnv import fnv1_64 as fnv1_64
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.fnv")
