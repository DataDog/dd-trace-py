from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_native.profiling.collector._memalloc import _test_heap_live_count_sum as _test_heap_live_count_sum
    from _ddtrace_native.profiling.collector._memalloc import _test_heap_next_sample_size as _test_heap_next_sample_size
    from _ddtrace_native.profiling.collector._memalloc import _test_invoke_module_free as _test_invoke_module_free
    from _ddtrace_native.profiling.collector._memalloc import _test_m_free_registered as _test_m_free_registered
    from _ddtrace_native.profiling.collector._memalloc import heap as heap
    from _ddtrace_native.profiling.collector._memalloc import is_started as is_started
    from _ddtrace_native.profiling.collector._memalloc import start as start
    from _ddtrace_native.profiling.collector._memalloc import stop as stop
else:
    # The collector and direct imports must share the allocator hook state in the wheel.
    sys.modules[__name__] = import_module("_ddtrace_native.profiling.collector._memalloc")
