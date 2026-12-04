"""Extracted from dd-trace-py (``ddtrace/internal/coverage/instrumentation.py`` at
DataDog/dd-trace-py@1d6d27488d463e2489ee99007cff3e3f0e0a640e).
"""

import sys


# Import are noqa'd otherwise some formatters will helpfully remove them
if sys.version_info >= (3, 16):
    from _ddtrace_coverage.instrumentation_py3_16 import instrument_all_lines  # noqa
elif sys.version_info >= (3, 12):
    from _ddtrace_coverage.instrumentation_py3_12 import instrument_all_lines  # noqa
elif sys.version_info >= (3, 11):
    from _ddtrace_coverage.instrumentation_py3_11 import instrument_all_lines  # noqa
elif sys.version_info >= (3, 10):
    from _ddtrace_coverage.instrumentation_py3_10 import instrument_all_lines  # noqa
else:
    from _ddtrace_coverage.instrumentation_py3_9 import instrument_all_lines  # noqa
