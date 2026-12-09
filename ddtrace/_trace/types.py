from collections.abc import Mapping
from collections.abc import Sequence
from typing import Union


_AttributeValueType = Union[
    str,
    bool,
    int,
    float,
    Sequence[str],
    Sequence[bool],
    Sequence[int],
    Sequence[float],
]

_TagValueType = Union[
    str,
    bool,
    int,
    float,
    bytes,
    Sequence["_TagValueType"],
    Mapping[str, "_TagValueType"],
    None,
]
