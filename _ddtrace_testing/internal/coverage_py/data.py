"""Extracted from dd-trace-py (``ddtrace/testing/internal/coverage_py/data.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from copy import copy
import sys


_coverage_data = {}

_original_sys_argv_command = copy(sys.argv)
