"""Runtime setup of the `ddtrace` logger: handlers, levels and the native logger backend."""

import logging
from os import path
import sys
from typing import TYPE_CHECKING
from typing import Optional
from typing import TextIO

from ddtrace.internal.logger import get_logger
from ddtrace.internal.telemetry import get_config
from ddtrace.internal.utils.formats import asbool


if TYPE_CHECKING:
    import logging.handlers

    _StreamHandler = logging.StreamHandler[TextIO]
else:
    _StreamHandler = logging.StreamHandler


log = get_logger(__name__)

DEFAULT_FILE_SIZE_BYTES = 15 << 20  # 15 MB


class _DDTraceStreamHandler(_StreamHandler):
    def __init__(self) -> None:
        super().__init__()
        self._startup_handler = logging.StreamHandler(sys.stdout)
        self._startup_formatter = logging.Formatter("%(levelname)s:%(name)s:%(message)s")

    def handle(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "_ddtrace_startup_log", False):
            return super().handle(record)

        # getLogger takes the module lock, so resolve routing before Handler.handle takes its lock.
        logger: Optional[logging.Logger] = logging.getLogger(record.name)
        while logger is not None:
            # Application handlers own formatting, destinations and filtering when present.
            if any(handler is not self for handler in logger.handlers):
                return False
            if not logger.propagate:
                break
            logger = logger.parent

        return super().handle(record)

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "_ddtrace_startup_log", False):
            self._startup_handler.acquire()
            try:
                # setStream would flush a previous stdout that the application may have closed.
                self._startup_handler.stream = sys.stdout
                self._startup_handler.setFormatter(self.formatter or self._startup_formatter)
                self._startup_handler.emit(record)
            finally:
                self._startup_handler.release()
        else:
            super().emit(record)


def configure_ddtrace_logger() -> None:
    """Configures ddtrace log levels and file paths.

    Customization is possible with the environment variables:
        ``DD_TRACE_DEBUG``, ``DD_TRACE_LOG_LEVEL``, ``DD_TRACE_LOG_FILE_LEVEL``, and ``DD_TRACE_LOG_FILE``

    By default, when none of the settings have been changed, ddtrace loggers
        inherit from the root logger in the logging module and no logs are written to a file.
        Startup configuration records use application handlers when present, otherwise stdout.

    When DD_TRACE_DEBUG has been enabled:
        - Logs are propagated up so that they appear in the application logs if a file path wasn't provided
        - Logs are routed to a file when DD_TRACE_LOG_FILE is specified, using the log level in DD_TRACE_LOG_FILE_LEVEL.
        - Child loggers inherit from the parent ddtrace logger
        - Takes precedence over DD_TRACE_LOG_LEVEL

    When DD_TRACE_LOG_LEVEL is set to NOTSET, DEBUG, INFO, WARNING, ERROR, or CRITICAL:
        - The ddtrace logger level will be set to the specified value based on https://docs.python.org/3/library/logging.html#levels
        - When NOTSET is used, getEffectiveLevel() returns the parent logger's level (inherits from root)
        - Overrides the default root logger behavior
        - DD_TRACE_DEBUG takes precedence

    Note(s):
        1) The ddtrace-run logs under commands/ddtrace_run do not follow DD_TRACE_LOG_FILE if DD_TRACE_DEBUG is enabled.
            This is because ddtrace-run calls ``logging.basicConfig()`` when DD_TRACE_DEBUG is enabled, so
            this configuration is not applied.
        2) Python 2: If the application is using DD_TRACE_DEBUG=true, logging will need to be configured,
            ie: ``logging.basicConfig()``.

    """
    ddtrace_logger = logging.getLogger("ddtrace")
    if get_config("DD_TRACE_LOG_STREAM_HANDLER", True, asbool):
        ddtrace_logger.addHandler(_DDTraceStreamHandler())

    _configure_ddtrace_debug_logger(ddtrace_logger)
    _configure_ddtrace_file_logger(ddtrace_logger)
    # Calling _configure_ddtrace_native_logger should come after Python logging has been configured.
    _configure_ddtrace_native_logger(ddtrace_logger)


def _configure_ddtrace_debug_logger(logger: logging.Logger) -> None:
    """Configure the ddtrace logger level based on DD_TRACE_DEBUG and DD_TRACE_LOG_LEVEL.

    The priority is DD_TRACE_DEBUG, then DD_TRACE_LOG_LEVEL

    Note: DD_TRACE_DEBUG=true implies a log level of DEBUG, but DD_TRACE_LOG_LEVEL=DEBUG
    does not imply DD_TRACE_DEBUG is enabled.
    """
    # reading the values of the two possible debug settings so they can be displayed in telemetry/debug logs
    trace_debug = get_config("DD_TRACE_DEBUG", False, asbool)
    log_level = get_config("DD_TRACE_LOG_LEVEL")

    if trace_debug:
        logger.setLevel(logging.DEBUG)
        return

    if log_level is not None:
        log_level_upper = log_level.upper()
        try:
            log_level_value = getattr(logging, log_level_upper)
            logger.setLevel(log_level_value)
        except AttributeError:
            log.warning(
                "DD_TRACE_LOG_LEVEL is invalid (%s). Default log level will be used. "
                "Must be NOTSET/DEBUG/INFO/WARNING/ERROR/CRITICAL.",
                log_level_upper,
            )


def _configure_ddtrace_file_logger(logger: logging.Logger) -> None:
    log_file_level = get_config("DD_TRACE_LOG_FILE_LEVEL", "DEBUG").upper()
    try:
        file_log_level_value = getattr(logging, log_file_level)
    except AttributeError:
        raise ValueError(
            "DD_TRACE_LOG_FILE_LEVEL is invalid. Log level must be CRITICAL/ERROR/WARNING/INFO/DEBUG.",
            log_file_level,
        )
    max_file_bytes = get_config("DD_TRACE_LOG_FILE_SIZE_BYTES", DEFAULT_FILE_SIZE_BYTES, int)
    log_path = get_config("DD_TRACE_LOG_FILE")
    _add_file_handler(logger=logger, log_path=log_path, log_level=file_log_level_value, max_file_bytes=max_file_bytes)


def _add_file_handler(
    logger: logging.Logger,
    log_path: Optional[str],
    log_level: int,
    handler_name: Optional[str] = None,
    max_file_bytes: int = DEFAULT_FILE_SIZE_BYTES,
    formatter: Optional[logging.Formatter] = None,
) -> Optional["logging.handlers.RotatingFileHandler"]:
    ddtrace_file_handler = None
    if log_path is not None:
        log_path = path.abspath(log_path)
        num_backup = 1
        from logging.handlers import RotatingFileHandler

        ddtrace_file_handler = RotatingFileHandler(
            filename=log_path, mode="a", maxBytes=max_file_bytes, backupCount=num_backup
        )
        if formatter is None:
            log_format = "%(asctime)s %(levelname)s [%(name)s] [%(filename)s:%(lineno)d] - %(message)s"
            log_formatter = logging.Formatter(log_format)
        else:
            log_formatter = formatter
        ddtrace_file_handler.setLevel(log_level)
        ddtrace_file_handler.setFormatter(log_formatter)
        if handler_name:
            ddtrace_file_handler.set_name(handler_name)
        logger.addHandler(ddtrace_file_handler)
        logger.debug("ddtrace logs will be routed to %s", log_path)
    return ddtrace_file_handler


def _emits_to_stderr(logger: logging.Logger) -> bool:
    """
    Returns true if any logger in the hierarchy logs to stderr, in which case it's fine for
    the native logger to also log to stderr
    """
    # Collect handlers up the hierarchy, honoring propagate.
    handlers = []
    cur: Optional[logging.Logger] = logger
    while cur:
        handlers.extend(cur.handlers)
        if not cur.propagate:
            break
        cur = cur.parent

    # Fall back to the last-resort handler if nothing was found.
    if not handlers and logging.lastResort is not None:
        handlers = [logging.lastResort]

    for h in handlers:
        stream = getattr(h, "stream", None)
        if stream is sys.stderr:
            return True
    return False


def _configure_ddtrace_native_logger(py_logger: logging.Logger) -> None:
    try:
        from ddtrace.internal.native._native import logger

        trace_debug = get_config("DD_TRACE_DEBUG", False, asbool)
        default_backend = "stderr" if trace_debug and _emits_to_stderr(py_logger) else None
        backend = get_config("_DD_NATIVE_LOGGING_BACKEND", default=default_backend)
        if not backend:
            return
        kwargs = {"output": backend}
        if backend == "file":
            kwargs["path"] = get_config("_DD_NATIVE_LOGGING_FILE_PATH", "native.log", report_telemetry=True)
            kwargs["max_size_bytes"] = get_config(
                "_DD_NATIVE_LOGGING_FILE_SIZE_BYTES", 4096, int, report_telemetry=True
            )
            kwargs["max_files"] = get_config("_DD_NATIVE_LOGGING_FILE_ROTATION_LEN", 1, int, report_telemetry=True)

        logger.configure(**kwargs)
        # "info" instead of "debug" to avoid flooding by default
        default_log_level = "info" if trace_debug else "warning"
        logger.set_log_level(get_config("_DD_NATIVE_LOGGING_LOG_LEVEL", default_log_level, report_telemetry=True))
    except Exception:
        log.warning("Failed to initialize native logger", exc_info=True)
