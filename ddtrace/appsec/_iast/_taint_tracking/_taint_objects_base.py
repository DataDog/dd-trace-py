from typing import Optional
from typing import TypeVar
from typing import Union
from typing import overload

from ddtrace.appsec._iast._constants import IAST
from ddtrace.appsec._iast._logs import iast_propagation_debug_log
from ddtrace.appsec._iast._logs import iast_propagation_error_log
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import get_ranges
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._context import is_in_taint_map
from ddtrace.appsec._iast._taint_tracking._native.taint_tracking import TaintRange_
from ddtrace.appsec._iast_context import _get_iast_context_id


_SourceText = Union[str, bytes, bytearray]
_Text = TypeVar("_Text", str, bytes, bytearray)


@overload
def _taint_pyobject_base(
    pyobject: _Text,
    source_name: Union[_SourceText, OriginType],
    source_value: _SourceText,
    source_origin: Optional[OriginType],
    contextid: int,
) -> _Text: ...


@overload
def _taint_pyobject_base(
    pyobject: object,
    source_name: Union[_SourceText, OriginType],
    source_value: _SourceText,
    source_origin: Optional[OriginType],
    contextid: int,
) -> object: ...


def _taint_pyobject_base(
    pyobject: object,
    source_name: Union[_SourceText, OriginType],
    source_value: _SourceText,
    source_origin: Optional[OriginType],
    contextid: int,
) -> object:
    """Mark a Python object as tainted with information about its origin.

    This function is the base for marking objects as tainted, setting their origin and range.
    It is optimized for:
    1. Early validations to avoid unnecessary operations
    2. Efficient type conversions
    3. Special case handling (empty objects)
    4. Robust error handling

    Performance optimizations:
    - Early return for disabled IAST or non-taintable types
    - Efficient string length calculation only when needed
    - Optimized bytes/bytearray to string conversion using decode()
    - Minimized object allocations and method calls

    Args:
        pyobject: The object to mark as tainted. Non-taintable objects are returned unchanged.
        source_name: Name of the taint source (e.g., parameter name).
        source_value: Original value that caused the taint.
        source_origin: Origin of the taint. Pass None to use PARAMETER.
        contextid: ID of the active taint context.

    Returns:
        The tainted object if the operation was successful, the original object otherwise.

    Note:
        - Only applies to taintable types defined in IAST.TAINTEABLE_TYPES
        - Returns unmodified object for empty strings
        - Automatically handles bytes/bytearray to str conversion
    """
    if not isinstance(pyobject, IAST.TAINTEABLE_TYPES) or not pyobject:
        return pyobject

    if isinstance(source_name, (bytes, bytearray)):
        source_name = source_name.decode("utf-8", errors="ignore")
    elif isinstance(source_name, OriginType):
        source_name = origin_to_str(source_name)

    if isinstance(source_value, (bytes, bytearray)):
        source_value = source_value.decode("utf-8", errors="ignore")

    if source_origin is None:
        source_origin = OriginType.PARAMETER

    try:
        pyobject_len = len(pyobject) if isinstance(pyobject, IAST.TEXT_TYPES) else 0
        return taint_pyobject(pyobject, pyobject_len, source_name, source_value, source_origin, contextid)
    except ValueError:
        iast_propagation_debug_log(f"Tainting object error (pyobject type {type(pyobject)})", exc_info=True)
        return pyobject


def get_tainted_ranges(pyobject: object) -> Union[list[TaintRange_], tuple[()]]:
    context_id = _get_iast_context_id()
    if context_id is None:
        return ()
    if not isinstance(pyobject, IAST.TAINTEABLE_TYPES):
        return ()
    try:
        return get_ranges(pyobject, context_id)
    except ValueError as e:
        iast_propagation_error_log("get_tainted_ranges error", exc=e)
    return ()


def is_pyobject_tainted(pyobject: object) -> bool:
    context_id = _get_iast_context_id()
    if context_id is None:
        return False

    if not isinstance(pyobject, IAST.TAINTEABLE_TYPES):
        return False

    try:
        return is_in_taint_map(pyobject, context_id)
    except ValueError as e:
        iast_propagation_error_log("Checking tainted object error", exc=e)
    return False
