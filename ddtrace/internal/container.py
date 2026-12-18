"""Keep the legacy import path for :mod:`_ddtrace_internal.container`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import errno as errno
    from functools import lru_cache as lru_cache
    import os as os
    import re as re
    from typing import Any as Any
    from typing import Literal as Literal
    from typing import Optional as Optional
    from typing import Union as Union

    from _ddtrace_internal.container import CGroupInfo as CGroupInfo
    from _ddtrace_internal.container import get_container_info as get_container_info
    from _ddtrace_internal.container import log as log
    from _ddtrace_internal.container import update_headers as update_headers

    from ddtrace.internal.constants import CONTAINER_ID_HEADER_NAME as CONTAINER_ID_HEADER_NAME
    from ddtrace.internal.constants import ENTITY_ID_HEADER_NAME as ENTITY_ID_HEADER_NAME
    from ddtrace.internal.constants import EXTERNAL_ENV_ENVIRONMENT_VARIABLE as EXTERNAL_ENV_ENVIRONMENT_VARIABLE
    from ddtrace.internal.constants import EXTERNAL_ENV_HEADER_NAME as EXTERNAL_ENV_HEADER_NAME
    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.settings import env as env
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.container")
