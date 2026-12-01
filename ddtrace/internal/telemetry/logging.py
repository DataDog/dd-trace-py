import logging
import os
import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from ddtrace.internal.telemetry.writer import TelemetryWriter

# The lookbehind keeps sub() linear on long whitespace runs; the output is unchanged.
_SKIPPED_SUFFIX = re.compile(r"(?<!\s)\s*\[\d+ skipped\]$")


class DDTelemetryErrorHandler(logging.Handler):
    CWD = os.getcwd()

    def __init__(self, telemetry_writer: TelemetryWriter) -> None:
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
