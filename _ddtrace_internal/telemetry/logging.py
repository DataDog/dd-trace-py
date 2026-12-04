"""Extracted from dd-trace-py (``ddtrace/internal/telemetry/logging.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import logging
import os
import re
from typing import Any
from typing import Protocol
from typing import Union


# The lookbehind keeps sub() linear on long whitespace runs; the output is unchanged.
_SKIPPED_SUFFIX = re.compile(r"(?<!\s)\s*\[\d+ skipped\]$")


# Structurally typed to avoid importing TelemetryWriter, which would create a
# circular import (writer imports DDTelemetryErrorHandler from this module).
class _TelemetryErrorWriter(Protocol):
    def add_error_log(self, msg: str, exc: Union[BaseException, tuple[Any, ...], None]) -> None: ...


class DDTelemetryErrorHandler(logging.Handler):
    CWD = os.getcwd()

    def __init__(self, telemetry_writer: _TelemetryErrorWriter) -> None:
        self.telemetry_writer = telemetry_writer
        super().__init__()

    def emit(self, record: logging.LogRecord) -> None:
        """This function will:
        - Log all records with a level of ERROR or higher with telemetry
        """
        if record.levelno >= logging.ERROR:
            if getattr(record, "send_to_telemetry", None) in (None, True):
                # we do not want to send the [x skipped] part to telemetry
                msg = _SKIPPED_SUFFIX.sub("", record.msg)
                self.telemetry_writer.add_error_log(msg, record.exc_info)
