"""Bridge: this module *is* ``_ddtrace_internal.container``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from functools import lru_cache as lru_cache  # noqa: F401

    from _ddtrace_internal.constants import CONTAINER_ID_HEADER_NAME as CONTAINER_ID_HEADER_NAME  # noqa: F401
    from _ddtrace_internal.constants import ENTITY_ID_HEADER_NAME as ENTITY_ID_HEADER_NAME  # noqa: F401
    from _ddtrace_internal.constants import (
        EXTERNAL_ENV_ENVIRONMENT_VARIABLE as EXTERNAL_ENV_ENVIRONMENT_VARIABLE,  # noqa: F401
    )
    from _ddtrace_internal.constants import EXTERNAL_ENV_HEADER_NAME as EXTERNAL_ENV_HEADER_NAME  # noqa: F401
    from _ddtrace_internal.container import CGroupInfo as CGroupInfo  # noqa: F401
    from _ddtrace_internal.container import get_container_info as get_container_info  # noqa: F401
    from _ddtrace_internal.container import log as log  # noqa: F401
    from _ddtrace_internal.container import update_headers as update_headers  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.container")
