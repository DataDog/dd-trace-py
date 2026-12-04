"""Extracted from dd-trace-py (``ddtrace/internal/telemetry/modules.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import sys


def get_newly_imported_modules(already_imported: set[str]) -> set[str]:
    latest_modules = set(sys.modules.keys())
    new_modules = latest_modules - already_imported
    already_imported.update(latest_modules)
    return new_modules
