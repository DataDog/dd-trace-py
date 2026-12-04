"""Bridge: this module *is* ``_ddtrace_testing.internal.utils``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_native import rand64bits as rand64bits  # noqa: F401
    from _ddtrace_testing.internal.utils import _RE_URL as _RE_URL  # noqa: F401
    from _ddtrace_testing.internal.utils import (
        DDTESTOPT_ROOT_SPAN_RESOURCE as DDTESTOPT_ROOT_SPAN_RESOURCE,  # noqa: F401
    )
    from _ddtrace_testing.internal.utils import DDTraceTestContext as DDTraceTestContext  # noqa: F401
    from _ddtrace_testing.internal.utils import PlainTestContext as PlainTestContext  # noqa: F401
    from _ddtrace_testing.internal.utils import Span as Span  # noqa: F401
    from _ddtrace_testing.internal.utils import TestContext as TestContext  # noqa: F401
    from _ddtrace_testing.internal.utils import _filter_sensitive_info as _filter_sensitive_info  # noqa: F401
    from _ddtrace_testing.internal.utils import _gen_item_id as _gen_item_id  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
    from _ddtrace_testing.internal.utils import ensure_text as ensure_text  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.utils")
