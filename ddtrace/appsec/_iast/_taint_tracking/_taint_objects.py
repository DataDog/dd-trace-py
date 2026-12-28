from collections.abc import Callable
from collections.abc import Sequence
import itertools
from operator import contains
from typing import Optional
from typing import Union
from typing import overload

from ddtrace.appsec._iast._constants import IAST
from ddtrace.appsec._iast._constants import IAST_SPAN_TAGS
from ddtrace.appsec._iast._iast_env import _get_iast_env
from ddtrace.appsec._iast._logs import iast_propagation_debug_log
from ddtrace.appsec._iast._metrics import _set_metric_iast_executed_source
from ddtrace.appsec._iast._span_metrics import increment_iast_span_metric
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import set_ranges
from ddtrace.appsec._iast._taint_tracking._native.taint_tracking import TaintRange_
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import _SourceText
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import _taint_pyobject_base
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import _Text
from ddtrace.appsec._iast_context import _get_iast_context_id
from ddtrace.internal.logger import get_logger
from ddtrace.internal.security._taint_sources import _is_iast_taint_source_enabled


log = get_logger(__name__)


@overload
def taint_pyobject(
    pyobject: _Text,
    source_name: Union[_SourceText, OriginType],
    source_value: _SourceText,
    source_origin: Optional[OriginType] = None,
) -> _Text: ...


@overload
def taint_pyobject(
    pyobject: object,
    source_name: Union[_SourceText, OriginType],
    source_value: _SourceText,
    source_origin: Optional[OriginType] = None,
) -> object: ...


def taint_pyobject(
    pyobject: object,
    source_name: Union[_SourceText, OriginType],
    source_value: _SourceText,
    source_origin: Optional[OriginType] = None,
) -> object:
    try:
        if (contextid := _get_iast_context_id()) is not None and _is_iast_taint_source_enabled():
            if source_origin is None:
                source_origin = OriginType.PARAMETER
            res = _taint_pyobject_base(pyobject, source_name, source_value, source_origin, contextid)
            if res is not pyobject and isinstance(res, (str, bytes)):
                if env := _get_iast_env():
                    env.iast_taint_source_objects[id(res)] = res
            _set_metric_iast_executed_source(source_origin)
            increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SOURCE, source_origin)
            return res
    except ValueError:
        iast_propagation_debug_log(f"taint_pyobject error (pyobject type {type(pyobject)})", exc_info=True)
    return pyobject


@overload
def copy_ranges_to_string(pyobject: _Text, ranges: Sequence[TaintRange_]) -> _Text: ...


@overload
def copy_ranges_to_string(pyobject: object, ranges: Sequence[TaintRange_]) -> object: ...


def copy_ranges_to_string(pyobject: object, ranges: Sequence[TaintRange_]) -> object:
    if (contextid := _get_iast_context_id()) is not None:
        if not isinstance(pyobject, IAST.TAINTEABLE_TYPES):
            return pyobject

        for r in ranges:
            _is_string_in_source_value = False
            if r.source.value:
                candidate: object
                if isinstance(pyobject, (bytes, bytearray)):
                    candidate = str(pyobject, encoding="utf8", errors="ignore")
                else:
                    candidate = pyobject
                _is_string_in_source_value = contains(r.source.value, candidate)

            if _is_string_in_source_value:
                pyobject = _taint_pyobject_base(
                    pyobject=pyobject,
                    source_name=r.source.name,
                    source_value=r.source.value,
                    source_origin=r.source.origin,
                    contextid=contextid,
                )
                break
        else:
            # no total match found, maybe partial match, just take the first one
            pyobject = _taint_pyobject_base(
                pyobject=pyobject,
                source_name=ranges[0].source.name,
                source_value=ranges[0].source.value,
                source_origin=ranges[0].source.origin,
                contextid=contextid,
            )
    return pyobject


def copy_ranges_to_iterable_with_strings(
    iterable: Sequence[object],
    ranges: Sequence[TaintRange_],
    rebuild: Callable[[list[object]], Sequence[object]],
) -> Sequence[object]:
    new_result: list[object] = []
    # do this so it doesn't consume a potential generator
    items, items_backup = itertools.tee(iterable)
    for i in items_backup:
        i = copy_ranges_to_string(i, ranges)
        new_result.append(i)

    return rebuild(new_result)


def taint_pyobject_with_ranges(pyobject: object, ranges: Sequence[TaintRange_]) -> bool:
    if (contextid := _get_iast_context_id()) is None:
        return False
    if not isinstance(pyobject, IAST.TAINTEABLE_TYPES):
        return False
    return set_ranges(pyobject, ranges, contextid)
