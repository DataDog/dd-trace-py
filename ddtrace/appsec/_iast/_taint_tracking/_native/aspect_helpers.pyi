from collections.abc import Sequence
from typing import Any
from typing import TypeVar
from typing import overload

from .taint_tracking import TagMappingMode
from .taint_tracking import TaintRange_

_Text = TypeVar("_Text", str, bytes, bytearray)
_RangeMapping = dict[TaintRange_, TaintRange_]

def _convert_escaped_text_to_tainted_text(taint_escaped_text: _Text, ranges_orig: Sequence[TaintRange_]) -> _Text: ...
def are_all_text_all_ranges(
    candidate_text: object, parameter_list: list[Any] | tuple[object, ...]
) -> tuple[list[TaintRange_], list[TaintRange_]]: ...
@overload
def as_formatted_evidence(
    text: str,
    text_ranges: Sequence[TaintRange_] | None = None,
    tag_mapping_function: TagMappingMode | None = None,
    new_ranges: _RangeMapping | None = None,
) -> str: ...
@overload
def as_formatted_evidence(
    text: bytearray,
    text_ranges: Sequence[TaintRange_] | None = None,
    tag_mapping_function: TagMappingMode | None = None,
    new_ranges: _RangeMapping | None = None,
) -> bytearray: ...
@overload
def as_formatted_evidence(
    text: bytes,
    text_ranges: Sequence[TaintRange_] | None = None,
    tag_mapping_function: TagMappingMode | None = None,
    new_ranges: _RangeMapping | None = None,
) -> bytes: ...
@overload
def common_replace(string_method: str, candidate_text: str, *args: object, **kwargs: object) -> str: ...
@overload
def common_replace(string_method: str, candidate_text: bytearray, *args: object, **kwargs: object) -> bytearray: ...
@overload
def common_replace(string_method: str, candidate_text: bytes, *args: object, **kwargs: object) -> bytes: ...
def has_pyerr() -> bool: ...
def has_pyerr_as_string() -> str: ...
def parse_params(
    position: int, keyword_name: str, default_value: object, /, *args: object, **kwargs: object
) -> Any: ...
def set_ranges_on_splitted(
    source_str: str | bytes | bytearray,
    source_ranges: Sequence[TaintRange_],
    split_result: list[Any],
    include_separator: bool,
    context_id: int,
) -> bool: ...
