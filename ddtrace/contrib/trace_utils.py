from typing import Any as _Any
from typing import Awaitable as _Awaitable
from typing import Callable as _Callable

from ddtrace.contrib.internal.redis_utils import MULTI_KEY_COMMANDS  # noqa: F401
from ddtrace.contrib.internal.redis_utils import ROW_RETURNING_COMMANDS  # noqa: F401
from ddtrace.contrib.internal.redis_utils import SINGLE_KEY_COMMANDS  # noqa: F401
from ddtrace.contrib.internal.redis_utils import determine_row_count  # noqa: F401
from ddtrace.contrib.internal.trace_utils import IP_PATTERNS  # noqa: F401
from ddtrace.contrib.internal.trace_utils import NORMALIZE_PATTERN  # noqa: F401
from ddtrace.contrib.internal.trace_utils import REQUEST  # noqa: F401
from ddtrace.contrib.internal.trace_utils import RESPONSE  # noqa: F401
from ddtrace.contrib.internal.trace_utils import USER_AGENT_PATTERNS  # noqa: F401
from ddtrace.contrib.internal.trace_utils import activate_distributed_headers  # noqa: F401
from ddtrace.contrib.internal.trace_utils import distributed_tracing_enabled  # noqa: F401
from ddtrace.contrib.internal.trace_utils import ext_service  # noqa: F401
from ddtrace.contrib.internal.trace_utils import extract_netloc_and_query_info_from_url  # noqa: F401
from ddtrace.contrib.internal.trace_utils import int_service  # noqa: F401
from ddtrace.contrib.internal.trace_utils import iswrapped  # noqa: F401
from ddtrace.contrib.internal.trace_utils import set_flattened_tags  # noqa: F401
from ddtrace.contrib.internal.trace_utils import set_http_meta  # noqa: F401
from ddtrace.contrib.internal.trace_utils import set_user  # noqa: F401
from ddtrace.contrib.internal.trace_utils import unwrap  # noqa: F401
from ddtrace.contrib.internal.trace_utils import with_traced_module as _with_traced_module
from ddtrace.contrib.internal.trace_utils import wrap  # noqa: F401
from ddtrace.contrib.internal.trace_utils_async import with_traced_module as _with_traced_module_async
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate


# TODO: Add trace utils that should not be public to the list below
_DEPRECATED_MODULE_ATTRIBUTES = []


def with_traced_module(func: _Callable[..., _Any]) -> _Callable[..., _Any]:
    """Wrap a tracing callback, passing ``None`` as its second argument."""

    def wrapper(
        mod: _Any, wrapped: _Callable[..., _Any], instance: _Any, args: tuple[_Any, ...], kwargs: dict[str, _Any]
    ) -> _Any:
        return func(mod, None, wrapped, instance, args, kwargs)

    return _with_traced_module(wrapper)


def with_traced_module_async(func: _Callable[..., _Awaitable[_Any]]) -> _Callable[..., _Any]:
    """Wrap an async tracing callback, passing ``None`` as its second argument."""

    async def wrapper(
        mod: _Any, wrapped: _Callable[..., _Any], instance: _Any, args: tuple[_Any, ...], kwargs: dict[str, _Any]
    ) -> _Any:
        return await func(mod, None, wrapped, instance, args, kwargs)

    return _with_traced_module_async(wrapper)


def __getattr__(name):
    if name in _DEPRECATED_MODULE_ATTRIBUTES:
        deprecate(
            ("%s.%s is deprecated" % (__name__, name)),
            category=DDTraceDeprecationWarning,
            removal_version="3.0.0",
        )

    if name in globals():
        return globals()[name]

    raise AttributeError("%s has no attribute %s", __name__, name)
