"""Extracted from dd-trace-py (``ddtrace/internal/hostname.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import socket

from _ddtrace_internal.settings import env


_hostname = env.get("DD_HOSTNAME", "")


def get_hostname() -> str:
    global _hostname
    if not _hostname:
        _hostname = socket.gethostname()
    return _hostname


def _reset() -> None:
    global _hostname
    _hostname = ""
