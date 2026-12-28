from typing import Any

from .taint_tracking import OriginType

def taint_pyobject(
    pyobject: object, length: int, source_name: str, source_value: str, source_origin: OriginType, context_id: int, /
) -> object: ...

# Other native exports are not typed yet.
def __getattr__(name: str) -> Any: ...
