from typing import Callable
from typing import overload

from ddtrace.appsec._iast._iast_request_context_base import is_iast_request_enabled
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import _Text
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges

from ..constants import DEFAULT_SOURCE_IO_FUNCTIONS


@overload
def ast_function(
    func: Callable[..., _Text],
    flag_added_args: int,
    /,
    *args: object,
    **kwargs: object,
) -> _Text: ...


@overload
def ast_function(
    func: Callable[..., object],
    flag_added_args: int,
    /,
    *args: object,
    **kwargs: object,
) -> object: ...


def ast_function(
    func: Callable[..., object],
    flag_added_args: int,
    /,
    *args: object,
    **kwargs: object,
) -> object:
    instance = getattr(func, "__self__", None)
    func_name = getattr(func, "__name__", None)
    cls_name = ""
    if instance is not None and func_name:
        try:
            cls_name = instance.__class__.__name__
        except AttributeError:
            pass

    if flag_added_args > 0:
        args = args[flag_added_args:]

    module_name = instance.__class__.__module__
    result = func(*args, **kwargs)
    if (
        module_name == "_io"
        and cls_name in ("BytesIO", "StringIO")
        and func_name in DEFAULT_SOURCE_IO_FUNCTIONS[module_name]
    ):
        if is_iast_request_enabled():
            ranges = get_tainted_ranges(instance)
            if len(ranges) > 0:
                source = ranges[0].source
                result = taint_pyobject(
                    pyobject=result,
                    source_name=source.name,
                    source_value=source.value,
                    source_origin=source.origin,
                )
    return result
