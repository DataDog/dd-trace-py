"""Bridge to ``_ddtrace_internal.logger`` from the ``ddtrace-internal`` package.

This package re-exports the extracted logger rather than replacing itself in ``sys.modules``, because
``ddtrace.internal.logger.setup`` still lives here and must stay importable. Mutable state is shared
(``_buckets`` is the same dict), but rebinding a name here would not reach the implementation, so
patch ``_ddtrace_internal.logger`` instead (e.g. its ``_rate_limit`` or ``LOG_LEVEL_TRIE``).
"""

from _ddtrace_internal.logger import DAY as DAY
from _ddtrace_internal.logger import HOUR as HOUR
from _ddtrace_internal.logger import LOG_LEVEL_TRIE as LOG_LEVEL_TRIE
from _ddtrace_internal.logger import MINUTE as MINUTE
from _ddtrace_internal.logger import SECOND as SECOND
from _ddtrace_internal.logger import LoggerPrefix as LoggerPrefix
from _ddtrace_internal.logger import LoggingBucket as LoggingBucket
from _ddtrace_internal.logger import LogInjectionState as LogInjectionState
from _ddtrace_internal.logger import _buckets as _buckets
from _ddtrace_internal.logger import format_stack as format_stack
from _ddtrace_internal.logger import get_log_injection_state as get_log_injection_state
from _ddtrace_internal.logger import get_logger as get_logger
from _ddtrace_internal.logger import key_type as key_type
from _ddtrace_internal.logger import log_filter as log_filter
from _ddtrace_internal.logger import logger_name as logger_name
from _ddtrace_internal.logger import set_tag_rate_limit as set_tag_rate_limit
