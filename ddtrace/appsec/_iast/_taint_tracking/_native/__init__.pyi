from typing import Any

from . import ops as ops

# Other native exports are not typed yet.
def __getattr__(name: str) -> Any: ...
