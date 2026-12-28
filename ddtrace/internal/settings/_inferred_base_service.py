"""Keep the legacy import path for :mod:`_ddtrace_internal.settings._inferred_base_service`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import fnmatch as fnmatch
    import importlib as importlib
    import os as os
    import pathlib as pathlib
    import re as re
    import sys as sys
    from typing import Optional as Optional

    from _ddtrace_internal.settings._inferred_base_service import ALL_PY_FILES as ALL_PY_FILES
    from _ddtrace_internal.settings._inferred_base_service import CACHE as CACHE
    from _ddtrace_internal.settings._inferred_base_service import INIT_PY as INIT_PY
    from _ddtrace_internal.settings._inferred_base_service import PythonDetector as PythonDetector
    from _ddtrace_internal.settings._inferred_base_service import ServiceMetadata as ServiceMetadata
    from _ddtrace_internal.settings._inferred_base_service import _is_executable as _is_executable
    from _ddtrace_internal.settings._inferred_base_service import _module_exists as _module_exists
    from _ddtrace_internal.settings._inferred_base_service import detect_service as detect_service
    from _ddtrace_internal.settings._inferred_base_service import log as log

    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.settings import env as env
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._inferred_base_service")
