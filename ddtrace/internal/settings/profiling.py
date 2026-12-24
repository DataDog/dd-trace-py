from __future__ import annotations

import itertools
import math
import os
import platform
import sys
import sysconfig
import typing as t

from envier import Env
from envier import validators

from ddtrace.ext.git import COMMIT_SHA
from ddtrace.ext.git import MAIN_PACKAGE
from ddtrace.ext.git import REPOSITORY_URL
from ddtrace.internal import compat
from ddtrace.internal import gitmetadata
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.settings._core import DDConfig
from ddtrace.internal.settings._core import ValueSource
from ddtrace.internal.telemetry import report_configuration
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL
from ddtrace.internal.utils.formats import parse_tags_str


logger = get_logger(__name__)


def _is_python_embedded() -> bool:
    try:
        real_exe = os.readlink("/proc/self/exe") if sys.platform == "linux" else ""
    except OSError:
        real_exe = ""

    exe = real_exe or (getattr(sys, "executable", "") or "")
    if not exe:
        return True

    return "python" not in os.path.basename(exe).lower()


def _derive_default_heap_sample_size(
    heap_config: Env,
    default_heap_sample_size: int = 1024 * 1024,
) -> int:
    assert isinstance(heap_config, ProfilingConfigHeap)  # nosec: assert is used for type checking
    heap_sample_size = heap_config._sample_size
    if heap_sample_size is not None:
        return t.cast(int, heap_sample_size)

    if not heap_config.enabled:
        return 0

    return heap_sample_size_for_total_memory(default_heap_sample_size)


def heap_sample_size_for_total_memory(minimum: int = 1024 * 1024) -> int:
    """Return the heap sample size that spreads the maximum sample count over the total memory, at least minimum."""
    try:
        from ddtrace.internal.native import total_memory_bytes

        total_mem = total_memory_bytes()
    except Exception:
        logger.warning(
            "Unable to get total memory available, using default value of %d KB",
            minimum / 1024,
            exc_info=True,
        )
        return minimum

    # This is TRACEBACK_ARRAY_MAX_COUNT
    max_samples = 2**16

    return int(max(math.ceil(total_mem / max_samples), minimum))


def _is_platform_supported() -> tuple[str, bool]:
    # Return (reason, supported) describing whether the native profiling
    # extensions exist on this platform.
    if hasattr(sys, "pyston_version_info"):
        return ("profiling is not supported on Pyston", False)

    system = platform.system()
    if system not in ("Linux", "Darwin"):
        return ("profiling is not supported on %s" % (system or "this platform"), False)
    if not (sys.maxsize > (1 << 32)):
        return ("profiling is not supported on 32-bit %s" % system, False)
    if sys.version_info >= (3, 16):
        return ("profiling is not yet supported on Python %d.%d" % sys.version_info[:2], False)
    return ("", True)


def _check_for_ddup_available() -> tuple[str, bool]:
    # NB: importing ddup module results in importing _ddup.so file which could
    # raise an Exception within the ddup module, but we catch it there and
    # we don't propagate up to here. And regardless of whether ddup is available,
    # failure_msg and is_available are set to appropriate values.
    from ddtrace.internal.datadog.profiling import ddup

    return (ddup.failure_msg, ddup.is_available)


def _check_for_stack_available() -> tuple[str, bool]:
    # NB: ditto for stack module as ddup.
    from ddtrace.internal.datadog.profiling import stack

    return (stack.failure_msg, stack.is_available)


def _check_for_native_heap_available() -> tuple[str, bool]:
    # Importing heap_gotter dlopen's the gotter cdylib but does NOT install
    # anything; installation is an explicit, separate call. Import never raises.
    from ddtrace.internal.datadog.profiling import heap_gotter

    return (heap_gotter.failure_msg, heap_gotter.is_available)


def _injection_enabled_has_profiler() -> bool:
    """Return True if DD_INJECTION_ENABLED contains the 'profiler' token."""
    injection_enabled = env.get("DD_INJECTION_ENABLED")
    if injection_enabled is None:
        return False

    return any(tok.strip().lower() == "profiler" for tok in injection_enabled.split(","))


def _should_arm(source: t.Mapping[str, str]) -> bool:
    return source.get("DD_PROFILING_ENABLED", "").strip().lower() == "armed"


def _parse_profiling_enabled(raw: str) -> bool:
    # DD_INJECTION_ENABLED=...,profiler,... takes precedence over the env var value.
    if _injection_enabled_has_profiler():
        return True

    raw_lc = raw.lower()
    return raw_lc in ("1", "true", "yes", "on", "auto")


def _update_git_metadata_tags(tags: dict[str, str]) -> dict[str, str]:
    """
    Update profiler tags with git metadata
    """
    # clean tags, because values will be combined and inserted back in the same way as for tracer
    gitmetadata.clean_tags(tags)
    repository_url, commit_sha, main_package = gitmetadata.get_git_tags()
    if repository_url:
        tags[REPOSITORY_URL] = repository_url
    if commit_sha:
        tags[COMMIT_SHA] = commit_sha
    if main_package:
        tags[MAIN_PACKAGE] = main_package
    return tags


def _enrich_tags(tags: dict[str, str]) -> dict[str, str]:
    updated_tags = {
        k: compat.ensure_text(v, "utf-8")
        for k, v in itertools.chain(
            _update_git_metadata_tags(parse_tags_str(env.get("DD_TAGS"))).items(),
            tags.items(),
        )
    }

    return updated_tags


# The profiling backend accepts at most this many locations per sample.
BACKEND_MAX_LOCATIONS = 600
# Reserve one location for the synthetic "<N frames omitted>" frame emitted when
# a stack is truncated. Keep these constants in sync with g_backend_max_nlocations
# and g_backend_max_nframes in constants.hpp.
MAX_FRAMES = BACKEND_MAX_LOCATIONS - 1


def _clamp_max_frames(value: str) -> int:
    return min(int(value), MAX_FRAMES)


class ProfilingConfig(DDConfig):
    __prefix__ = "dd.profiling"

    # Note that the parser here has a side-effect, since SSI has changed the once-truthy value of the envvar to
    # truthy + "auto", which has a special meaning.
    enabled = DDConfig.v(
        bool,
        "enabled",
        parser=_parse_profiling_enabled,
        default=False,
        help_type="Boolean",
        help=(
            "Enable Datadog profiling when using ``ddtrace-run``. "
            "Experimental: Leave unset to let Remote Configuration start the profiler at runtime. "
            "Set to ``false`` to prevent Remote Configuration from starting the profiler."
        ),
    )

    remote_config_experiment = DDConfig.v(
        bool,
        "remote_config_experiment",
        default=True,
        help_type="Boolean",
        help="Enable the profiling remote-config experiment.",
        private=True,
    )

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        super().__init__(*args, **kwargs)

        # When DD_PROFILING_ENABLED is not set, envier uses the default value directly
        # without invoking the parser. This means the DD_INJECTION_ENABLED check in
        # _parse_profiling_enabled is skipped, so we apply it here as a post-init step.
        if not self.enabled and _injection_enabled_has_profiler():
            self.enabled = True
            self._value_source["DD_PROFILING_ENABLED"] = ValueSource.ENV_VAR

        # An explicit DD_PROFILING_ENABLED=false also opts out of the remote config experiment, so that Remote Config
        # cannot start the profiler.
        if self.value_source("DD_PROFILING_ENABLED") != ValueSource.DEFAULT and not (
            self.enabled or _should_arm(self.source)
        ):
            self.remote_config_experiment = False

        # The remote config experiment can start the profiler at runtime, so like the armed mode it needs the stack
        # profiler hooks installed at startup, to see the threads, event loops and greenlets created before that.
        self.install: bool = self.remote_config_experiment or _should_arm(self.source)

    agentless = DDConfig.v(
        bool,
        "agentless",
        default=False,
        help_type="Boolean",
        help="",
    )

    code_provenance = DDConfig.v(
        bool,
        "enable_code_provenance",
        default=True,
        help_type="Boolean",
        help="Whether to enable code provenance",
    )

    endpoint_collection = DDConfig.v(
        bool,
        "endpoint_collection_enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the endpoint data collection in profiles",
    )

    output_pprof = DDConfig.v(
        t.Optional[str],
        "output_pprof",
        default=None,
        help_type="String",
        help="",
    )

    upload_interval = DDConfig.v(
        float,
        "upload_interval",
        default=60.0,
        validator=validators.range(0, t.cast(int, float("inf"))),
        help_type="Float",
        help="The interval in seconds to wait before flushing out recorded events",
    )

    capture_pct = DDConfig.v(
        float,
        "capture_pct",
        default=1.0,
        validator=validators.range(0, 100),
        help_type="Float",
        help="The percentage of events that should be captured (e.g. memory "
        "allocation). Greater values reduce the program execution speed. Must be "
        "between 0 and 100",
    )

    max_frames = DDConfig.v(
        int,
        "max_frames",
        default=64,
        parser=_clamp_max_frames,
        validator=validators.range(0, MAX_FRAMES),
        help_type="Integer",
        help="The maximum number of frames to capture in stack execution tracing. Values above "
        f"{MAX_FRAMES} are clamped so that truncated stacks, including the omitted-frame indicator, stay within "
        f"the profiling backend's {BACKEND_MAX_LOCATIONS}-location limit.",
    )

    ignore_profiler = DDConfig.v(
        bool,
        "ignore_profiler",
        default=False,
        help_type="Boolean",
        help="**Deprecated**: whether to ignore the profiler in the generated data",
    )

    max_time_usage_pct = DDConfig.v(
        float,
        "max_time_usage_pct",
        default=1.0,
        validator=validators.range(0, 100),
        help_type="Float",
        help=(
            "The percentage of maximum time the stack profiler can use when computing "
            "statistics. Must be between 0 and 100"
        ),
    )

    api_timeout_ms = DDConfig.v(
        int,
        "api_timeout_ms",
        default=10000,
        validator=validators.range(0, t.cast(int, float("inf"))),
        help_type="Integer",
        help="The timeout in milliseconds before dropping events if the HTTP API does not reply",
    )

    timeline_enabled = DDConfig.v(
        bool,
        "timeline_enabled",
        default=True,
        help_type="Boolean",
        help=(
            "Whether to add timestamp information to captured samples.  Adds a small amount of "
            "overhead to the profiler, but enables the use of the Timeline view in the UI."
        ),
    )

    tags = DDConfig.v(
        dict,
        "tags",
        parser=parse_tags_str,
        default={},
        help_type="Mapping",
        help="The tags to apply to uploaded profile. Must be a list in the ``key1:value,key2:value2`` format",
    )

    enable_asserts = DDConfig.v(
        bool,
        "enable_asserts",
        default=False,
        help_type="Boolean",
        help="Whether to enable debug assertions in the profiler code",
    )

    sample_pool_capacity = DDConfig.v(
        int,
        "sample_pool_capacity",
        default=4,
        validator=validators.range(0, t.cast(int, float("inf"))),
        help_type="Integer",
        help=(
            "The number of Sample objects to keep in the pool for reuse. "
            "Increasing this can reduce the overhead from frequently allocating "
            "and deallocating Sample objects."
        ),
    )

    gc_time: ProfilingConfigGCTime


class ProfilingConfigStack(DDConfig):
    __item__ = __prefix__ = "stack"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the stack profiler",
    )

    adaptive_sampling = DDConfig.v(
        bool,
        "adaptive_sampling.enabled",
        default=True,
        help_type="Boolean",
        private=True,
    )

    adaptive_sampling_target_overhead = DDConfig.v(
        float,
        "adaptive_sampling.target_overhead",
        default=1.0,
        validator=validators.range(1, 100),
        help_type="Float",
        help="Target CPU overhead percentage for adaptive sampling. Must be between 1 and 100.",
        private=True,
    )

    adaptive_sampling_max_interval = DDConfig.v(
        int,
        "adaptive_sampling.max_interval_us",
        default=100_000,
        validator=validators.range(100, 100_000),
        help_type="Integer",
        help="Maximum sampling interval in microseconds for adaptive sampling. Must be between 100us and 100ms.",
        private=True,
    )

    adaptive_sampling_baseline = DDConfig.v(
        float,
        "adaptive_sampling.baseline",
        default=0.0,
        validator=validators.range(0, t.cast(int, float("inf"))),
        help_type="Float",
        help=(
            "Absolute overhead floor for adaptive sampling, in core-percent units "
            "(e.g. 1 = 0.01 core = 10 mcores ≈ 600 ms CPU/min). "
            "Prevents the profiler from going silent on idle applications. "
            "0 disables the floor (pure-ratio behaviour)."
        ),
        private=True,
    )

    adaptive_sampling_p_stable_window_s = DDConfig.v(
        int,
        "adaptive_sampling.p_stable_window_s",
        default=600,
        validator=validators.range(1, t.cast(int, float("inf"))),
        help_type="Integer",
        help=(
            "Rolling window duration in seconds over which the stable app-CPU "
            "percentile (p_stable) is computed for adaptive sampling. "
            "Longer windows give a more stable sample rate at the cost of slower "
            "adaptation to sustained load changes."
        ),
        private=True,
    )

    adaptive_sampling_p_stable_percentile = DDConfig.v(
        float,
        "adaptive_sampling.p_stable_percentile",
        default=95.0,
        validator=validators.range(0, 100),
        help_type="Float",
        help=(
            "Percentile (0–100) of the rolling app-CPU window used as the stable "
            "denominator in the adaptive sampling budget formula. "
            "95 means the budget is based on the 95th-percentile CPU usage over "
            "the last p_stable_window_s seconds."
        ),
        private=True,
    )

    max_threads = DDConfig.v(
        int,
        "max_threads",
        default=25,
        validator=validators.range(0, 1000),
        help_type="Integer",
        help="Maximum number of threads to sample per cycle. Uses reservoir sampling when exceeded. 0 = unlimited.",
        private=True,
    )

    max_tasks = DDConfig.v(
        int,
        "max_tasks",
        default=50,
        validator=validators.range(0, 1000),
        help_type="Integer",
        help=(
            "Maximum number of leaf asyncio tasks/greenlets to sample per cycle. "
            "Uses reservoir sampling when exceeded. 0 = unlimited."
        ),
        private=True,
    )

    uvloop = DDConfig.v(
        bool,
        "uvloop",
        default=True,
        help_type="Boolean",
        help="Whether to enable uvloop support for async profiling",
    )

    native_frames = DDConfig.v(
        bool,
        "native_frames",
        default=True,
        help_type="Boolean",
        help="Whether to enable native function call tracking in stack profiling (Python 3.12+)",
    )

    gc_enabled = DDConfig.v(
        bool,
        "gc_enabled",
        default=False,
        help_type="Boolean",
        help="Whether to add Garbage collection frames on stacks that initiated garbage collection.",
    )

    fast_copy = DDConfig.v(
        bool,
        "fast_copy",
        default=True,
        help_type="Boolean",
        help="Whether to use fast memory copying (safe_memcpy) instead of process_vm_readv for stack sampling.",
        private=True,
    )


class ProfilingConfigLock(DDConfig):
    __item__ = __prefix__ = "lock"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the lock profiler",
    )

    name_inspect_dir = DDConfig.v(
        bool,
        "name_inspect_dir",
        default=True,
        help_type="Boolean",
        help=(
            "Whether to inspect the ``dir()`` of local and global variables to find the name of the lock. "
            "With this enabled, the profiler finds the name of locks that are attributes of an object."
        ),
    )

    exclude_modules = DDConfig.v(
        frozenset,
        "exclude_modules",
        parser=lambda raw: frozenset(p.strip() for p in raw.split(",") if p.strip()),
        default=frozenset(
            {
                # Datadog internals (profiling our own profileris noise)
                "ddtrace",
                "ddsketch",
                "datadog",
                "envier",
                "bytecode",
                "wrapt",
                # ── Server / ASGI plumbing
                "uvicorn",
                "gunicorn",
                "werkzeug",
                "h11",  # HTTP/1.1 protocol parser; no real contention
                "anyio",  # async abstraction; locks are bookkeeping
                # Stdlib internal lock allocations
                "asyncio",
                "threading",
                "concurrent",  # also covers concurrent.futures.ThreadPoolExecutor's work queue
                "logging",  # per-handler Handler.lock; almost never user-actionable
                "http",  # http.client connection-handling internals
            }
        ),
        help_type="String",
        help=(
            "Comma-separated list of module or package names to exclude from lock profiling. "
            "Locks created from these modules are not profiled. Setting this environment variable "
            "REPLACES the in-tree default rather than appending to it; users who only need to add "
            "an entry should reproduce the full default list and append to it. "
            "Examples: ``ddtrace`` (excludes profiler overhead), ``django.db,sqlalchemy.pool,urllib3``"
        ),
    )


class ProfilingConfigMemory(DDConfig):
    __item__ = __prefix__ = "memory"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the memory profiler",
    )

    events_buffer = DDConfig.v(
        int,
        "events_buffer",
        default=16,
        validator=validators.range(0, t.cast(int, float("inf"))),
        help_type="Integer",
        help="",
    )

    mem_domain_enabled = DDConfig.v(
        bool,
        "mem_domain_enabled",
        default=True,
        help_type="Boolean",
        help=(
            "Profile PyMem_Malloc/Calloc/Realloc events (allocations in the Mem domain). "
            "Requires Python 3.12 or later. Enabled by default."
        ),
    )


class ProfilingConfigHeap(DDConfig):
    __item__ = __prefix__ = "heap"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the heap memory profiler",
    )

    _sample_size = DDConfig.v(
        t.Optional[int],
        "sample_size",
        default=None,
        help_type="Integer",
        help="Average number of bytes allocated between memory profiler samples",
    )
    sample_size = DDConfig.d(int, _derive_default_heap_sample_size)


class ProfilingConfigNativeHeap(DDConfig):
    __item__ = __prefix__ = "native_heap"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=False,
        help_type="Boolean",
        help=(
            "Whether to enable experimental native (C/C++) heap profiling. "
            "Requires DD_PROFILING_ENABLED=true, Linux, and a wheel built with "
            "DD_PROFILING_NATIVE_HEAP_ENABLED=1. Disabled by default."
        ),
    )


def _validate_non_negative_int(value: int) -> None:
    if value < 0:
        raise ValueError("value must be non negative")


def _validate_positive_int(value: int) -> None:
    if value < 1:
        raise ValueError("value must be >= 1")


class ProfilingConfigGCTime(DDConfig):
    __item__ = __prefix__ = "gc_time"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=False,
        help_type="Boolean",
        help="Whether to record CPython garbage collection pause samples.",
    )


class ProfilingConfigPytorch(DDConfig):
    __item__ = __prefix__ = "pytorch"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=False,
        help_type="Boolean",
        help="Whether to enable the PyTorch profiler",
    )

    events_limit = DDConfig.v(
        int,
        "events_limit",
        default=1_000_000,
        validator=_validate_non_negative_int,
        help_type="Integer",
        help="How many events the PyTorch profiler records each collection",
    )

    max_frames = DDConfig.v(
        int,
        "max_frames",
        default=128,
        validator=validators.range(1, t.cast(int, float("inf"))),
        help_type="Integer",
        help="Maximum number of frames to capture",
    )


class ProfilingConfigException(DDConfig):
    __item__ = __prefix__ = "exception"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the exception profiler",
    )

    sampling_interval = DDConfig.v(
        int,
        "sampling_interval",
        default=100,
        help_type="Integer",
        validator=_validate_positive_int,
        help=(
            "Average number of exceptions between samples (each exception is sampled with probability 1/value). "
            "Lower values sample more frequently but add more overhead. "
            "This value must be >= 1."
        ),
    )

    collect_message = DDConfig.v(
        bool,
        "collect_message",
        default=False,
        help_type="Boolean",
        help="Whether to collect exception messages, which can contain sensitive data.",
    )


class ProfilingConfigGC(DDConfig):
    __item__ = __prefix__ = "gc"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=True,
        help_type="Boolean",
        help="Whether to enable the GC reference-tree monitor",
    )

    interval_s = DDConfig.v(
        int,
        "interval",
        default=60,
        validator=_validate_positive_int,
        help_type="Integer",
        help="Interval in seconds between GC snapshots",
    )

    top_n = DDConfig.v(
        int,
        "top_n",
        default=80,
        validator=_validate_positive_int,
        help_type="Integer",
        help="Maximum number of leak suspects to include in the reference tree",
    )

    survivor_threshold = DDConfig.v(
        int,
        "survivor_threshold",
        default=3,
        validator=_validate_positive_int,
        help_type="Integer",
        help=("Number of consecutive GC snapshots an object must survive before it is considered a leak suspect"),
    )

    referrers_enabled = DDConfig.v(
        bool,
        "referrers",
        default=False,
        help_type="Boolean",
        help=(
            "Whether to walk references (``gc.get_referents``) to build the type->type "
            "reference tree. Produces the 'rt' reference graph but is expensive on "
            "large heaps."
        ),
    )

    max_depth = DDConfig.v(
        int,
        "max_depth",
        default=10,
        validator=_validate_positive_int,
        help_type="Integer",
        help="Maximum depth of the type->type reference tree built from ``gc.get_referents``",
    )


# Include all the sub-configs
ProfilingConfig.include(ProfilingConfigStack, namespace="stack")
ProfilingConfig.include(ProfilingConfigLock, namespace="lock")
ProfilingConfig.include(ProfilingConfigMemory, namespace="memory")
ProfilingConfig.include(ProfilingConfigHeap, namespace="heap")
ProfilingConfig.include(ProfilingConfigNativeHeap, namespace="native_heap")
ProfilingConfig.include(ProfilingConfigGCTime, namespace="gc_time")
ProfilingConfig.include(ProfilingConfigPytorch, namespace="pytorch")
ProfilingConfig.include(ProfilingConfigException, namespace="exception")
ProfilingConfig.include(ProfilingConfigGC, namespace="gc")

config = ProfilingConfig()

platform_unsupported_msg, platform_is_supported = _is_platform_supported()

ddup_failure_msg: t.Optional[str] = platform_unsupported_msg or None
ddup_is_available: bool = False
stack_failure_msg: t.Optional[str] = platform_unsupported_msg or None
stack_is_available: bool = False

if not platform_is_supported:
    if config.enabled:
        logger.debug("Profiling is not supported on this platform (%s), disabling", platform_unsupported_msg)
    config.enabled = False  # pyright: ignore[reportAttributeAccessIssue]
    config.install = False  # pyright: ignore[reportAttributeAccessIssue]
    config.stack.enabled = False  # pyright: ignore[reportAttributeAccessIssue]
    config.exception.enabled = False  # pyright: ignore[reportAttributeAccessIssue]
    config.native_heap.enabled = False  # pyright: ignore[reportAttributeAccessIssue]
else:
    ddup_failure_msg, ddup_is_available = _check_for_ddup_available()

    # We need to check if ddup is available, and turn off profiling if it is not.
    if not ddup_is_available:
        msg = ddup_failure_msg or "libdd not available"
        if config.enabled:
            logger.warning("Failed to load ddup module (%s), disabling profiling", msg)
        telemetry_writer.add_log(
            TELEMETRY_LOG_LEVEL.ERROR,
            f"Failed to load ddup module ({ddup_failure_msg}), disabling profiling",
        )
        config.enabled = False  # pyright: ignore[reportAttributeAccessIssue]
        config.install = False  # pyright: ignore[reportAttributeAccessIssue]

    # We also need to check if stack module is available, and turn if off
    # if it s not.
    stack_failure_msg, stack_is_available = _check_for_stack_available()
    if not stack_is_available:
        msg = stack_failure_msg or "stack not available"
        if config.stack.enabled:  # pyright: ignore[reportAttributeAccessIssue]
            if config.enabled:
                logger.warning("Failed to load stack module (%s), disabling stack profiling", msg)
            telemetry_writer.add_log(
                TELEMETRY_LOG_LEVEL.ERROR,
                "Failed to load stack module (%s), disabling stack profiling" % msg,
            )
        config.stack.enabled = False  # pyright: ignore[reportAttributeAccessIssue]
        config.install = False  # pyright: ignore[reportAttributeAccessIssue]

# Exception profiling requires sys.monitoring (Python 3.12+) and is not
# supported on free-threaded builds.  Disable the config so that
# config_str() / profiler_config tags reflect the effective collector state.


def _check_for_exception_available() -> tuple[str, bool]:
    if not hasattr(sys, "monitoring"):
        return ("sys.monitoring unavailable (requires Python 3.12+)", False)
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        return ("not supported on free-threaded builds", False)
    return ("", True)


exception_failure_msg, exception_is_available = _check_for_exception_available()

if not exception_is_available and config.exception.enabled:
    config.exception.enabled = False  # pyright: ignore[reportAttributeAccessIssue]

# The memory collector samples nothing with a heap sample size of 0, for the allocation profile too, so it would only
# slow down allocations. Disable the config so that config_str() / profiler_config tags reflect the effective state.
if config.memory.enabled and config.heap.sample_size == 0:
    logger.debug("Heap sample size is 0, disabling memory profiling")
    config.memory.enabled = False  # pyright: ignore[reportAttributeAccessIssue]

# Native heap profiling only arms USDT probes via the gotter cdylib.
# Check availability lazily (only when requested) so the common disabled path
# never dlopen's the gotter library. Disable the feature if it can't be loaded.
if config.native_heap.enabled:
    native_heap_failure_msg, native_heap_is_available = _check_for_native_heap_available()
    if not native_heap_is_available:
        msg = native_heap_failure_msg or "native heap gotter not available"
        logger.warning("Native heap profiling requested but unavailable (%s), disabling", msg)
        telemetry_writer.add_log(
            TELEMETRY_LOG_LEVEL.ERROR,
            f"Native heap profiling requested but unavailable ({msg}), disabling",
        )
        config.native_heap.enabled = False  # pyright: ignore[reportAttributeAccessIssue]

# Fast memory copy is unsafe in embedded interpreters: the host process may
# install its own signal handlers that conflict with the SIGSEGV/SIGBUS
# recovery mechanism used by safe_memcpy.
if config.stack.fast_copy and _is_python_embedded():
    logger.debug("Python is running as an embedded interpreter; disabling fast memory copy for stack profiling")
    config.stack.fast_copy = False  # pyright: ignore[reportAttributeAccessIssue]

# Report configuration after all availability overrides so telemetry
# reflects the effective state.
report_configuration(config)
# The remote config experiment also sets install, so check for the armed mode itself.
if config.install and _should_arm(config.source):
    # The parsed value of DD_PROFILING_ENABLED is False in armed mode
    telemetry_writer.add_configuration(
        "DD_PROFILING_ENABLED",
        "armed",
        config.value_source("DD_PROFILING_ENABLED"),
        config.config_id("DD_PROFILING_ENABLED"),
    )

# Enrich tags with git metadata and DD_TAGS
config.tags = _enrich_tags(config.tags)  # pyright: ignore[reportAttributeAccessIssue]


def config_str(config: ProfilingConfig) -> str:
    configured_features: list[str] = []
    if config.stack.enabled:
        # NOTE: This is intentionally left as stack_v2, to have an easy way
        # to distinguish between 'stack_v2' and 'stack' on profile viewers
        # and in crash tracker telemetry logs.
        configured_features.append("stack_v2")
    if config.lock.enabled:
        configured_features.append("lock")
    if config.memory.enabled and config.heap.sample_size > 0:
        configured_features.append("mem")
    if config.heap.sample_size > 0:
        configured_features.append("heap")
    if config.native_heap.enabled:
        configured_features.append("nativeheap")
    if config.gc_time.enabled:
        configured_features.append("gctime")
    if config.pytorch.enabled:
        configured_features.append("pytorch")
    if config.exception.enabled:
        configured_features.append("exception")
    configured_features.append("exp_dd")
    configured_features.append("CAP" + str(config.capture_pct))
    configured_features.append("MAXF" + str(config.max_frames))
    return "_".join(configured_features)
