"""Bridge: this module *is* ``_ddtrace_internal.safety``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterator as Iterator  # noqa: F401

    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py  # noqa: F401
    from _ddtrace_internal.safety import IS_312_OR_NEWER as IS_312_OR_NEWER  # noqa: F401
    from _ddtrace_internal.safety import NoneType as NoneType  # noqa: F401
    from _ddtrace_internal.safety import SafeObjectProxy as SafeObjectProxy  # noqa: F401
    from _ddtrace_internal.safety import _isinstance as _isinstance  # noqa: F401
    from _ddtrace_internal.safety import _maybe_slots as _maybe_slots  # noqa: F401
    from _ddtrace_internal.safety import _slots as _slots  # noqa: F401
    from _ddtrace_internal.safety import get_slots as get_slots  # noqa: F401
    from _ddtrace_internal.utils.attrdict import AttrDict as AttrDict  # noqa: F401
    from _ddtrace_internal.utils.cache import cached as cached  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.safety")
