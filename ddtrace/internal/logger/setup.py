"""Keep the legacy import path for :mod:`_ddtrace_internal.logger.setup`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import logging as logging
    from os import path as path
    import sys as sys
    from typing import Optional as Optional

    from _ddtrace_internal.logger.setup import DEFAULT_FILE_SIZE_BYTES as DEFAULT_FILE_SIZE_BYTES
    from _ddtrace_internal.logger.setup import _add_file_handler as _add_file_handler
    from _ddtrace_internal.logger.setup import _configure_ddtrace_debug_logger as _configure_ddtrace_debug_logger
    from _ddtrace_internal.logger.setup import _configure_ddtrace_file_logger as _configure_ddtrace_file_logger
    from _ddtrace_internal.logger.setup import _configure_ddtrace_native_logger as _configure_ddtrace_native_logger
    from _ddtrace_internal.logger.setup import _emits_to_stderr as _emits_to_stderr
    from _ddtrace_internal.logger.setup import configure_ddtrace_logger as configure_ddtrace_logger
    from _ddtrace_internal.logger.setup import log as log

    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.telemetry import get_config as get_config
    from ddtrace.internal.utils.formats import asbool as asbool
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.logger.setup")
