from collections import ChainMap
from enum import Enum
from typing import Optional
from typing import cast

from envier import Env

FLEET_CONFIG: dict[str, str]
LOCAL_CONFIG: dict[str, str]
FLEET_CONFIG_IDS: dict[str, str]
CONFIGURED_SOURCES: ChainMap[str, str]

class ValueSource(str, Enum):
    FLEET_STABLE_CONFIG = cast(str, ...)
    ENV_VAR = cast(str, ...)
    LOCAL_STABLE_CONFIG = cast(str, ...)
    CODE = cast(str, ...)
    DEFAULT = cast(str, ...)
    UNKNOWN = cast(str, ...)

class DDConfig(Env):  # type: ignore[misc]
    fleet_source: dict[str, str]
    local_source: dict[str, str]
    env_source: dict[str, str]
    _value_source: dict[str, str]
    _config_ids: dict[str, Optional[str]]

    def __init__(
        self,
        source: Optional[dict[str, str]] = None,
        parent: Optional[Env] = None,
        dynamic: Optional[dict[str, str]] = None,
    ) -> None: ...
    def value_source(self, env_name: str) -> str: ...
    def config_id(self, env_name: str) -> Optional[str]: ...
