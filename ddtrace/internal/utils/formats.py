"""Bridge: this module *is* ``_ddtrace_internal.utils.formats``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.compat import ensure_text as ensure_text  # noqa: F401
    from _ddtrace_internal.constants import MAX_UINT_64BITS as MAX_UINT_64BITS  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.formats import CMD_MAX_LEN as CMD_MAX_LEN  # noqa: F401
    from _ddtrace_internal.utils.formats import VALUE_MAX_LEN as VALUE_MAX_LEN  # noqa: F401
    from _ddtrace_internal.utils.formats import VALUE_PLACEHOLDER as VALUE_PLACEHOLDER  # noqa: F401
    from _ddtrace_internal.utils.formats import VALUE_TOO_LONG_MARK as VALUE_TOO_LONG_MARK  # noqa: F401
    from _ddtrace_internal.utils.formats import T as T  # noqa: F401
    from _ddtrace_internal.utils.formats import _get_attr as _get_attr  # noqa: F401
    from _ddtrace_internal.utils.formats import (
        _unserializable_default_repr as _unserializable_default_repr,  # noqa: F401
    )
    from _ddtrace_internal.utils.formats import asbool as asbool  # noqa: F401
    from _ddtrace_internal.utils.formats import deep_getattr as deep_getattr  # noqa: F401
    from _ddtrace_internal.utils.formats import flatten_key_value as flatten_key_value  # noqa: F401
    from _ddtrace_internal.utils.formats import format_trace_id as format_trace_id  # noqa: F401
    from _ddtrace_internal.utils.formats import get_test_session_token as get_test_session_token  # noqa: F401
    from _ddtrace_internal.utils.formats import is_sequence as is_sequence  # noqa: F401
    from _ddtrace_internal.utils.formats import log as log  # noqa: F401
    from _ddtrace_internal.utils.formats import parse_tags_str as parse_tags_str  # noqa: F401
    from _ddtrace_internal.utils.formats import safe_json as safe_json  # noqa: F401
    from _ddtrace_internal.utils.formats import safe_load_json as safe_load_json  # noqa: F401
    from _ddtrace_internal.utils.formats import stringify_cache_args as stringify_cache_args  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.formats")
