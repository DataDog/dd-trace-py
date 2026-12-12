#pragma once

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <optional>
#include <string>
#include <string_view>

namespace Datadog {

// True when the name of every row sorts strictly after the name of the row before, so the rows are in
// alphabetical order of JSON key and no key appears twice.
template<typename Table>
constexpr bool
names_sorted(const Table& table)
{
    for (size_t i = 1; i < table.size(); ++i) {
        if (!(table[i - 1].name < table[i].name)) {
            return false;
        }
    }
    return true;
}

// Memory collector sample kinds whose stack truncation we track. The order
// matches the names returned by frame_collector_name() and the Python telemetry code.
enum class FrameCollector : std::uint8_t
{
    alloc = 0,
    heap,
    count_,
};

inline constexpr std::size_t kFrameCollectorCount = static_cast<std::size_t>(FrameCollector::count_);

const char*
frame_collector_name(FrameCollector collector);

// Upper edges (inclusive) of the stack depth buckets. A last bucket holds
// everything deeper than the final edge. 599 is the deepest stack the
// backend accepts, so the buckets show what share each candidate limit covers.
// JSON / telemetry tags are le_<edge> for each edge, then gt_<last edge>.
inline constexpr std::size_t kFrameDepthBucketEdges[] = { 64, 128, 256, 599 };
inline constexpr std::size_t kFrameDepthBucketCount =
  sizeof(kFrameDepthBucketEdges) / sizeof(kFrameDepthBucketEdges[0]) + 1;

// Builds the telemetry depth tag for bucket index from kFrameDepthBucketEdges.
inline std::string
frame_depth_bucket_name(std::size_t bucket)
{
    if (bucket >= kFrameDepthBucketCount) {
        return "unknown";
    }
    if (bucket == kFrameDepthBucketCount - 1) {
        return "gt_" + std::to_string(kFrameDepthBucketEdges[kFrameDepthBucketCount - 2]);
    }
    return "le_" + std::to_string(kFrameDepthBucketEdges[bucket]);
}

// Per-collector stack truncation counters for one profile.
// "Depth" is kept frames plus omitted frames.
struct FrameTruncationStats
{
    unsigned int max_frames = 0;
    std::size_t samples = 0;
    std::size_t samples_truncated = 0;
    std::size_t frames_dropped = 0;
    std::size_t max_depth = 0;
    std::size_t depth_buckets[kFrameDepthBucketCount] = {};

    void record(std::size_t kept_frames, std::size_t dropped_frames, unsigned int sample_max_frames);
};

// Frame truncation + memalloc walk time for one profile. Serialized into
// ProfilerStats JSON (frame_truncation / memalloc_walk_ns) for metadata and
// Python telemetry; there is no separate take API.
struct FrameStats
{
    FrameTruncationStats collectors[kFrameCollectorCount] = {};
    std::uint64_t memalloc_walk_ns = 0;
};

/*
ProcessStats holds statistics that describe the process rather than the current profile, reported
with every profile. ProfilerState owns the process's instance, so taking or resetting the
ProfilerStats of a profile leaves them as they are. A forked child keeps the parent's values and
flags, but not its counts, which the parent reports (see postfork_child).

Lock-free: any thread sets them and the uploader reads them. Each value is read and written on
its own.
*/
class ProcessStats
{
  public:
    // Totals since the last profile that serialized: add() counts from any thread,
    // ProfilerStats::take_internal_metadata_json() takes them, and the JSON always includes them in the
    // uploaded profile. One X(name) per Counter.
#define DD_PROCESS_STATS_COUNTERS(X)                                                                                   \
    /* Sampler::stop() calls that timed out before the sampling thread exited. Process-wide so the count survives      \
       the ddup.reset() of a profiler restart. */                                                                      \
    X(sampler_stop_timeout_count)                                                                                      \
    /* Profiles dropped because they failed to serialize */                                                            \
    X(serialize_failed_count)
#define DD_PROCESS_STATS_ENUMERATOR(name) name,
    enum class Counter : std::uint8_t
    {
        DD_PROCESS_STATS_COUNTERS(DD_PROCESS_STATS_ENUMERATOR) Length_
    };
#undef DD_PROCESS_STATS_ENUMERATOR
    struct CounterInfo
    {
        Counter id;
        std::string_view name;
    };
#define DD_PROCESS_STATS_COUNTER_INFO(name) CounterInfo{ Counter::name, #name },
    static constexpr std::array counter_info{ DD_PROCESS_STATS_COUNTERS(DD_PROCESS_STATS_COUNTER_INFO) };
#undef DD_PROCESS_STATS_COUNTER_INFO
#undef DD_PROCESS_STATS_COUNTERS
    static_assert(names_sorted(counter_info), "Counter entries must be in alphabetical order");

    // Latest values: set() overwrites and the JSON includes them only once set. One X(name) per Value.
#define DD_PROCESS_STATS_VALUES(X)                                                                                     \
    /* Latest sampling interval in microseconds, as set at start or by adaptive sampling */                            \
    X(sampling_interval_us)
#define DD_PROCESS_STATS_ENUMERATOR(name) name,
    enum class Value : std::uint8_t
    {
        DD_PROCESS_STATS_VALUES(DD_PROCESS_STATS_ENUMERATOR) Length_
    };
#undef DD_PROCESS_STATS_ENUMERATOR
    struct ValueInfo
    {
        Value id;
        std::string_view name;
    };
#define DD_PROCESS_STATS_VALUE_INFO(name) ValueInfo{ Value::name, #name },
    static constexpr std::array value_info{ DD_PROCESS_STATS_VALUES(DD_PROCESS_STATS_VALUE_INFO) };
#undef DD_PROCESS_STATS_VALUE_INFO
#undef DD_PROCESS_STATS_VALUES
    static_assert(names_sorted(value_info), "Value entries must be in alphabetical order");

    ProcessStats();

    void set(Value id, size_t value);
    std::optional<size_t> get(Value id) const;

    // Latest values: set() overwrites and the JSON includes them only once set. One X(name) per Flag.
#define DD_PROCESS_STATS_FLAGS(X)                                                                                      \
    /* Whether safe_memcpy initialized at startup; static per process */                                               \
    X(fast_copy_memory_capable)                                                                                        \
    /* Desired: reclaim intent surviving warmup (active is cleared) */                                                 \
    X(fast_copy_memory_desired)                                                                                        \
    /* Whether fast_copy_memory (safe_memcpy) is enabled; unset until the sampler starts */                            \
    X(fast_copy_memory_enabled)                                                                                        \
    /* Sticky: fell back to syscall copy (init failure, foreign handler, etc.) */                                      \
    X(fast_copy_memory_syscall_fallback)                                                                               \
    /* User opted out of fast copy (env var or set_fast_copy(false)); static per process */                            \
    X(fast_copy_memory_user_disabled)                                                                                  \
    /* The native call registry dropped a call site at its limit; cleared when the registry is reset */                \
    X(native_call_registry_full)                                                                                       \
    /* The stack sampling thread exited on an error or could not start (no safe memory copy, thread creation           \
       failed, or the previous thread was still running), including when restarting after a fork. Cleared when         \
       it starts. */                                                                                                   \
    X(stack_sampler_stopped)
#define DD_PROCESS_STATS_ENUMERATOR(name) name,
    enum class Flag : std::uint8_t
    {
        DD_PROCESS_STATS_FLAGS(DD_PROCESS_STATS_ENUMERATOR) Length_
    };
#undef DD_PROCESS_STATS_ENUMERATOR
    struct FlagInfo
    {
        Flag id;
        std::string_view name;
    };
#define DD_PROCESS_STATS_FLAG_INFO(name) FlagInfo{ Flag::name, #name },
    static constexpr std::array flag_info{ DD_PROCESS_STATS_FLAGS(DD_PROCESS_STATS_FLAG_INFO) };
#undef DD_PROCESS_STATS_FLAG_INFO
#undef DD_PROCESS_STATS_FLAGS
    static_assert(names_sorted(flag_info), "Flag entries must be in alphabetical order");

    void set(Flag flag, bool value);
    std::optional<bool> get(Flag flag) const;

    void add(Counter counter, size_t count = 1);
    // Returns the count added since the last call, for the next profile that serializes to report.
    size_t take(Counter counter);

    // In the child after a fork, drops the parent's counts, which the parent reports.
    void postfork_child();

  private:
    std::array<std::atomic<size_t>, counter_info.size()> counters{};

    // Unset is not 0: Sampler::set_interval does not clamp, so an interval below 1us stores 0.
    static constexpr size_t value_unset = std::numeric_limits<size_t>::max();
    std::array<std::atomic<size_t>, value_info.size()> values;

    static constexpr std::uint8_t unset = 0;
    static constexpr std::uint8_t false_value = 1;
    static constexpr std::uint8_t true_value = 2;
    std::array<std::atomic<std::uint8_t>, flag_info.size()> flags{};
};

/*
ProfilerStats holds statistics around Profiling to be sent along
with the actual Profiles.
Statistics that describe the process rather than the current profile are in ProcessStats.

Most statistics belong to one of three groups, each declared once in an X-macro list that expands to
both the group's enum and its metadata table (JSON key, and for counters whether they are counted
lock-free), so row i of a table always describes enum value i. Each list is in alphabetical order
of JSON key. Statistics whose update or reset rule differs from their group's stay named fields.

Apart from the static add_lock_free(), none of its methods are thread-safe and it should typically used
with a mutex to protect access to the data.
*/
class ProfilerStats
{
  public:
#define DD_PROFILER_STATS_ENUMERATOR(name, ...) name,

    // Totals for the current profile: add() accumulates, reset_state() zeroes, and the JSON
    // always includes them. One X(name, lock_free) per Counter (see CounterInfo::lock_free).
#define DD_PROFILER_STATS_COUNTERS(X)                                                                                  \
    /* copy_memory errors. Lock-free: copy_memory runs without the profile lock. */                                    \
    X(copy_memory_error_count, true)                                                                                   \
    /* Frames left out of a sample because interning the name or function failed. Lock-free: the skip can happen       \
       on a thread that does not hold the profile lock. */                                                             \
    X(intern_failed_count, true)                                                                                       \
    /* Interpreter list walks that stopped at an id not below the previous one (a cycle or corrupted list).            \
       Lock-free, like the other interpreter_walk_* counters: the walk runs without the profile lock. */               \
    X(interpreter_walk_cycle_count, true)                                                                              \
    /* Interpreter list walks that stopped at the interpreter limit with interpreters left in the list */              \
    X(interpreter_walk_limit_count, true)                                                                              \
    /* Interpreters skipped because they were still being initialised */                                               \
    X(interpreter_walk_uninitialised_count, true)                                                                      \
    /* CPU time (in microseconds) spent by the sampler thread capturing samples */                                     \
    X(sample_capture_cpu_time_us, false)                                                                               \
    /* Threads sampled successfully, summed over sampling cycles. A thread counts once per cycle even when it          \
       pushes one sample per asyncio task or greenlet. */                                                              \
    X(sample_count, false)                                                                                             \
    /* Sampling events (one per collection cycle) */                                                                   \
    X(sampling_event_count, false)
    enum class Counter : std::uint8_t
    {
        DD_PROFILER_STATS_COUNTERS(DD_PROFILER_STATS_ENUMERATOR) Length_
    };
    struct CounterInfo
    {
        Counter id;
        std::string_view name;
        // Counted lock-free, then folded under the profile lock: code that does not hold the profile
        // lock calls add_lock_free(counter) from any thread, which adds to a process-wide pending count.
        // take_internal_metadata_json(), called under the profile lock once the profile serialized, moves
        // the pending counts onto this object, and reset_state() drops them with the discarded profile.
        bool lock_free;
    };
#define DD_PROFILER_STATS_COUNTER_INFO(name, lock_free) CounterInfo{ Counter::name, #name, lock_free },
    static constexpr std::array counter_info{ DD_PROFILER_STATS_COUNTERS(DD_PROFILER_STATS_COUNTER_INFO) };
#undef DD_PROFILER_STATS_COUNTER_INFO
#undef DD_PROFILER_STATS_COUNTERS
    static_assert(names_sorted(counter_info), "Counter entries must be in alphabetical order");

    // Latest values: set() overwrites, reset_state() unsets, and the JSON includes them only once set.
    // One X(name) per Gauge.
#define DD_PROFILER_STATS_GAUGES(X)                                                                                    \
    /* Discovered asyncio runtime offset of the interpreter's task list head */                                        \
    X(asyncio_interpreter_tasks_head_offset)                                                                           \
    /* Discovered asyncio runtime offset of the thread's task list head */                                             \
    X(asyncio_thread_tasks_head_offset)                                                                                \
    /* Greenlets currently tracked by the stack profiler */                                                            \
    X(greenlet_count)                                                                                                  \
    /* Heap samples dropped because the cap was reached (cumulative over tracker lifetime) */                          \
    X(heap_tracker_cap_drops)                                                                                          \
    /* Allocations currently tracked by the heap tracker */                                                            \
    X(heap_tracker_count)                                                                                              \
    /* Heap samples dropped because building or exporting them threw, e.g. out of memory (cumulative over tracker      \
       lifetime) */                                                                                                    \
    X(heap_tracker_failed_drops)                                                                                       \
    /* Entries in the echion StringTable */                                                                            \
    X(string_table_count)
    enum class Gauge : std::uint8_t
    {
        DD_PROFILER_STATS_GAUGES(DD_PROFILER_STATS_ENUMERATOR) Length_
    };
    struct GaugeInfo
    {
        Gauge id;
        std::string_view name;
    };
#define DD_PROFILER_STATS_GAUGE_INFO(name) GaugeInfo{ Gauge::name, #name },
    static constexpr std::array gauge_info{ DD_PROFILER_STATS_GAUGES(DD_PROFILER_STATS_GAUGE_INFO) };
#undef DD_PROFILER_STATS_GAUGE_INFO
#undef DD_PROFILER_STATS_GAUGES
    static_assert(names_sorted(gauge_info), "Gauge entries must be in alphabetical order");

    // Latest values: set() overwrites, reset_state() unsets, and the JSON includes them only once set.
    // One X(name) per Flag.
#define DD_PROFILER_STATS_FLAGS(X)                                                                                     \
    /* Asyncio diagnostic: whether the asyncio hooks initialized. With asyncio_runtime_offsets_discovered, tells       \
       hook, offset discovery, and task traversal failures apart. */                                                   \
    X(asyncio_initialized)                                                                                             \
    /* Asyncio diagnostic: whether the asyncio runtime offsets were discovered (see asyncio_initialized) */            \
    X(asyncio_runtime_offsets_discovered)
    enum class Flag : std::uint8_t
    {
        DD_PROFILER_STATS_FLAGS(DD_PROFILER_STATS_ENUMERATOR) Length_
    };
    struct FlagInfo
    {
        Flag id;
        std::string_view name;
    };
#define DD_PROFILER_STATS_FLAG_INFO(name) FlagInfo{ Flag::name, #name },
    static constexpr std::array flag_info{ DD_PROFILER_STATS_FLAGS(DD_PROFILER_STATS_FLAG_INFO) };
#undef DD_PROFILER_STATS_FLAG_INFO
#undef DD_PROFILER_STATS_FLAGS
    static_assert(names_sorted(flag_info), "Flag entries must be in alphabetical order");

#undef DD_PROFILER_STATS_ENUMERATOR

  private:
    static void add_pending(Counter counter, size_t count);

    using ProcessCounts = std::array<size_t, ProcessStats::counter_info.size()>;
    std::string build_internal_metadata_json(const ProcessStats& process_stats,
                                             const std::optional<ProcessCounts>& process_counts) const;

    std::array<size_t, counter_info.size()> counters{};
    std::array<std::optional<size_t>, gauge_info.size()> gauges{};
    std::array<std::optional<bool>, flag_info.size()> flags{};

    // Whether any sampled thread had a tracked asyncio loop during the current profile period.
    // Stays true once set (see set_asyncio_loop_tracked).
    std::optional<bool> asyncio_loop_tracked;

    // Peak number of asyncio tasks seen across sampled threads in any single sampling
    // cycle during the current profile period (see set_asyncio_task_count).
    std::optional<size_t> asyncio_task_count;

    // Stack truncation counters for alloc and heap samples, plus the time memalloc spent walking stacks.
    // Nested JSON and per-collector recording, so it stays a named field rather than a table row.
    FrameStats frame_stats{};

  public:
    ProfilerStats() = default;
    ~ProfilerStats() = default;
    ProfilerStats(const ProfilerStats&) = delete;
    ProfilerStats& operator=(const ProfilerStats&) = delete;

    void add(Counter counter, size_t count = 1);
    size_t get(Counter counter) const;

    void set(Gauge gauge, size_t value);
    std::optional<size_t> get(Gauge gauge) const;

    void set(Flag flag, bool value);
    std::optional<bool> get(Flag flag) const;

    // A Counter checked at compile time to be lock-free (see CounterInfo::lock_free).
    struct LockFreeCounter
    {
        consteval LockFreeCounter(Counter c)
          : counter(c)
        {
            if (!counter_info[static_cast<size_t>(c)].lock_free) {
                // Not evaluated at run time: a throw makes the compile-time evaluation fail.
                throw "add_lock_free() is for lock-free counters; use add() under the profile lock";
            }
        }
        Counter counter;
    };

    // Adds to the pending count of a lock-free counter. Safe to call from any thread.
    static void add_lock_free(LockFreeCounter counter, size_t count = 1) { add_pending(counter.counter, count); }

    // Moves the counts added since the last call onto the lock-free counters of this object.
    void collect_pending();

    void set_asyncio_loop_tracked(bool tracked);

    void set_asyncio_task_count(size_t count);

    void record_frame_truncation(FrameCollector collector,
                                 size_t kept_frames,
                                 size_t dropped_frames,
                                 unsigned int max_frames);
    void add_memalloc_walk_ns(uint64_t walk_ns);
    const FrameStats& get_frame_stats() const;

    // Returns the JSON included in the libdatadog payload of the profile that just serialized: these
    // stats with the pending lock-free counts, the process_stats and the counters taken from it. Then
    // resets these stats for the next profile.
    std::string take_internal_metadata_json(ProcessStats& process_stats);
    // Returns the same JSON without the ProcessStats counters, and without taking or resetting anything,
    // for the telemetry of a profile that failed to serialize. Call collect_pending() first to include the
    // pending lock-free counts.
    std::string get_internal_metadata_json(const ProcessStats& process_stats) const;

    void reset_state();
};

} // namespace Datadog
