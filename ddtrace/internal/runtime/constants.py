GC_COUNT_GEN0 = "runtime.python.gc.count.gen0"
GC_COUNT_GEN1 = "runtime.python.gc.count.gen1"
GC_COUNT_GEN2 = "runtime.python.gc.count.gen2"

# Deltas of gc.get_stats() collections over the flush interval.
GC_COLLECTIONS_GEN0: str = "runtime.python.gc.collections.gen0"
GC_COLLECTIONS_GEN1: str = "runtime.python.gc.collections.gen1"
GC_COLLECTIONS_GEN2: str = "runtime.python.gc.collections.gen2"

# Deltas of gc.get_stats() collected (objects reclaimed) over the flush interval.
GC_COLLECTED_GEN0: str = "runtime.python.gc.collected.gen0"
GC_COLLECTED_GEN1: str = "runtime.python.gc.collected.gen1"
GC_COLLECTED_GEN2: str = "runtime.python.gc.collected.gen2"

GC_COUNT_GENS: tuple[str, str, str] = (GC_COUNT_GEN0, GC_COUNT_GEN1, GC_COUNT_GEN2)
GC_COLLECTIONS_GENS: tuple[str, str, str] = (
    GC_COLLECTIONS_GEN0,
    GC_COLLECTIONS_GEN1,
    GC_COLLECTIONS_GEN2,
)
GC_COLLECTED_GENS: tuple[str, str, str] = (
    GC_COLLECTED_GEN0,
    GC_COLLECTED_GEN1,
    GC_COLLECTED_GEN2,
)

# Stop-the-world pause over the flush interval, nanoseconds.
GC_PAUSE_TIME: str = "runtime.python.gc.pause.time"
GC_PAUSE_MAX: str = "runtime.python.gc.pause.max"

THREAD_COUNT = "runtime.python.thread_count"
MEM_RSS = "runtime.python.mem.rss"
# `runtime.python.cpu.time.sys` metric is used to auto-enable runtime metrics dashboards in DD backend
CPU_TIME_SYS = "runtime.python.cpu.time.sys"
CPU_TIME_USER = "runtime.python.cpu.time.user"
CPU_PERCENT = "runtime.python.cpu.percent"
CTX_SWITCH_VOLUNTARY = "runtime.python.cpu.ctx_switch.voluntary"
CTX_SWITCH_INVOLUNTARY = "runtime.python.cpu.ctx_switch.involuntary"

GC_RUNTIME_METRICS: set[str] = set(
    [
        GC_COUNT_GEN0,
        GC_COUNT_GEN1,
        GC_COUNT_GEN2,
        GC_COLLECTIONS_GEN0,
        GC_COLLECTIONS_GEN1,
        GC_COLLECTIONS_GEN2,
        GC_COLLECTED_GEN0,
        GC_COLLECTED_GEN1,
        GC_COLLECTED_GEN2,
        GC_PAUSE_TIME,
        GC_PAUSE_MAX,
    ]
)

NATIVE_PROCESS_RUNTIME_METRICS = set(
    [THREAD_COUNT, MEM_RSS, CTX_SWITCH_VOLUNTARY, CTX_SWITCH_INVOLUNTARY, CPU_TIME_SYS, CPU_TIME_USER, CPU_PERCENT]
)

DEFAULT_RUNTIME_METRICS = GC_RUNTIME_METRICS | NATIVE_PROCESS_RUNTIME_METRICS
DEFAULT_RUNTIME_METRICS_INTERVAL = 10

SERVICE = "service"
ENV = "env"
LANG_INTERPRETER = "lang_interpreter"
LANG_VERSION = "lang_version"
LANG = "lang"
TRACER_VERSION = "tracer_version"
