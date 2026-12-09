#pragma once

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>

namespace Datadog {

// True when table[i].id is the enum value i for every row, so each row describes the value its
// position stands for. A row left out at the end is value-initialized to id 0 and fails this too.
template<typename Table>
constexpr bool
covers_every_value_in_order(const Table& table)
{
    for (size_t i = 0; i < table.size(); ++i) {
        if (static_cast<size_t>(table[i].id) != i) {
            return false;
        }
    }
    return true;
}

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

/*
ProcessStats holds statistics that describe the process rather than the current profile, reported
with every profile. ProfilerState owns the process's instance, so taking or resetting the
ProfilerStats of a profile leaves them as they are, and a forked child keeps the parent's gauges and
flags.

Lock-free: the stack sampler sets them from its thread and from Python calls, and the uploader reads
them when it takes the profile. Each value is read and written on its own.
*/
class ProcessStats
{
  public:
    // Latest values: set() overwrites and the JSON includes them only once set.
    enum class Gauge : std::uint8_t
    {
        // Latest sampling interval (in microseconds), as set at start or by adaptive sampling
        sampling_interval_us,
        Length_
    };
    struct GaugeInfo
    {
        Gauge id;
        std::string_view name;
    };
    static constexpr std::array<GaugeInfo, static_cast<size_t>(Gauge::Length_)> gauge_info{ {
      { Gauge::sampling_interval_us, "sampling_interval_us" },
    } };
    static_assert(covers_every_value_in_order(gauge_info), "gauge_info must list every Gauge once, in enum order");
    static_assert(names_sorted(gauge_info), "gauge_info names must be in alphabetical order");

    // Latest values: set() overwrites and the JSON includes them only once set.
    enum class Flag : std::uint8_t
    {
        // Whether safe_memcpy initialized at startup; static per process
        fast_copy_memory_capable,
        // Desired: reclaim intent surviving warmup (active is cleared)
        fast_copy_memory_desired,
        // Whether fast_copy_memory (safe_memcpy) is enabled; unset until the sampler starts
        fast_copy_memory_enabled,
        // Sticky: fell back to syscall copy (init failure, foreign handler, etc.)
        fast_copy_memory_syscall_fallback,
        // User opted out of fast copy (env var or set_fast_copy(false)); static per process
        fast_copy_memory_user_disabled,
        Length_
    };
    struct FlagInfo
    {
        Flag id;
        std::string_view name;
    };
    static constexpr std::array<FlagInfo, static_cast<size_t>(Flag::Length_)> flag_info{ {
      { Flag::fast_copy_memory_capable, "fast_copy_memory_capable" },
      { Flag::fast_copy_memory_desired, "fast_copy_memory_desired" },
      { Flag::fast_copy_memory_enabled, "fast_copy_memory_enabled" },
      { Flag::fast_copy_memory_syscall_fallback, "fast_copy_memory_syscall_fallback" },
      { Flag::fast_copy_memory_user_disabled, "fast_copy_memory_user_disabled" },
    } };
    static_assert(covers_every_value_in_order(flag_info), "flag_info must list every Flag once, in enum order");
    static_assert(names_sorted(flag_info), "flag_info names must be in alphabetical order");

    void set(Gauge gauge, size_t value);
    std::optional<size_t> get(Gauge gauge) const;

    void set(Flag flag, bool value);
    std::optional<bool> get(Flag flag) const;

    // Counts a profile dropped because it failed to serialize.
    void record_serialize_failure();
    // Returns the profiles dropped since the last call, for the next profile that serializes to report.
    size_t take_serialize_failures();

    // In the child after a fork, drops the parent's serialize failures, which the parent reports.
    void postfork_child();

  private:
    // Profiles dropped since the last profile that serialized (see take_serialize_failures).
    std::atomic<size_t> serialize_failed_count{ 0 };

    // gauges[i] is meaningful once gauges_set[i] is true; set() publishes the value with the flag.
    std::array<std::atomic<size_t>, gauge_info.size()> gauges{};
    std::array<std::atomic<bool>, gauge_info.size()> gauges_set{};

    // Each holds unset, false_value or true_value.
    static constexpr std::uint8_t unset = 0;
    static constexpr std::uint8_t false_value = 1;
    static constexpr std::uint8_t true_value = 2;
    std::array<std::atomic<std::uint8_t>, flag_info.size()> flags{};
};

/*
ProfilerStats holds statistics around Profiling to be sent along
with the actual Profiles.

Most statistics belong to one of three groups, each indexed by an enum with a matching metadata
table (JSON key, and for counters whether they are counted lock-free). Each enum and its table are
in alphabetical order of JSON key. Statistics whose update or reset rule differs from their group's
stay named fields.

Apart from the static add_lock_free(), none of its methods are thread-safe and it should typically used
with a mutex to protect access to the data.
*/
class ProfilerStats
{
  public:
    // Totals for the current profile: add() accumulates, reset_state() zeroes, and the JSON
    // always includes them.
    enum class Counter : std::uint8_t
    {
        // copy_memory errors. Lock-free: copy_memory runs without the profile lock.
        copy_memory_error_count,
        // Frames left out of a sample because interning the name or function failed. Lock-free: the
        // skip can happen on a thread that does not hold the profile lock.
        intern_failed_count,
        // Interpreter list walks that stopped at an id not below the previous one (a cycle or
        // corrupted list). Lock-free, like the other interpreter_walk_* counters: the walk runs
        // without the profile lock.
        interpreter_walk_cycle_count,
        // Interpreter list walks that stopped at the interpreter limit with interpreters left in the list
        interpreter_walk_limit_count,
        // Interpreters skipped because they were still being initialised
        interpreter_walk_uninitialised_count,
        // CPU time (in microseconds) spent by the sampler thread capturing samples
        sample_capture_cpu_time_us,
        // Threads sampled successfully, summed over sampling cycles. A thread counts once per cycle even
        // when it pushes one sample per asyncio task or greenlet.
        sample_count,
        // Sampling events (one per collection cycle)
        sampling_event_count,
        Length_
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
    static constexpr std::array<CounterInfo, static_cast<size_t>(Counter::Length_)> counter_info{ {
      { Counter::copy_memory_error_count, "copy_memory_error_count", true },
      { Counter::intern_failed_count, "intern_failed_count", true },
      { Counter::interpreter_walk_cycle_count, "interpreter_walk_cycle_count", true },
      { Counter::interpreter_walk_limit_count, "interpreter_walk_limit_count", true },
      { Counter::interpreter_walk_uninitialised_count, "interpreter_walk_uninitialised_count", true },
      { Counter::sample_capture_cpu_time_us, "sample_capture_cpu_time_us", false },
      { Counter::sample_count, "sample_count", false },
      { Counter::sampling_event_count, "sampling_event_count", false },
    } };
    static_assert(covers_every_value_in_order(counter_info),
                  "counter_info must list every Counter once, in enum order");
    static_assert(names_sorted(counter_info), "counter_info names must be in alphabetical order");

    // Latest values: set() overwrites, reset_state() unsets, and the JSON includes them only once set.
    // Gauges that describe the process rather than the profile are in ProcessStats.
    enum class Gauge : std::uint8_t
    {
        // Discovered asyncio runtime offsets
        asyncio_interpreter_tasks_head_offset,
        asyncio_thread_tasks_head_offset,
        // Greenlets currently tracked by the stack profiler
        greenlet_count,
        // Heap samples dropped because the cap was reached (cumulative over tracker lifetime)
        heap_tracker_cap_drops,
        // Allocations currently tracked by the heap tracker
        heap_tracker_count,
        // Heap samples dropped because building or exporting them threw, e.g. out of memory
        // (cumulative over tracker lifetime)
        heap_tracker_failed_drops,
        // Entries in the echion StringTable
        string_table_count,
        Length_
    };
    struct GaugeInfo
    {
        Gauge id;
        std::string_view name;
    };
    static constexpr std::array<GaugeInfo, static_cast<size_t>(Gauge::Length_)> gauge_info{ {
      { Gauge::asyncio_interpreter_tasks_head_offset, "asyncio_interpreter_tasks_head_offset" },
      { Gauge::asyncio_thread_tasks_head_offset, "asyncio_thread_tasks_head_offset" },
      { Gauge::greenlet_count, "greenlet_count" },
      { Gauge::heap_tracker_cap_drops, "heap_tracker_cap_drops" },
      { Gauge::heap_tracker_count, "heap_tracker_count" },
      { Gauge::heap_tracker_failed_drops, "heap_tracker_failed_drops" },
      { Gauge::string_table_count, "string_table_count" },
    } };
    static_assert(covers_every_value_in_order(gauge_info), "gauge_info must list every Gauge once, in enum order");
    static_assert(names_sorted(gauge_info), "gauge_info names must be in alphabetical order");

    // Latest values: set() overwrites, reset_state() unsets, and the JSON includes them only once set.
    // Flags that describe the process rather than the profile are in ProcessStats.
    enum class Flag : std::uint8_t
    {
        // Asyncio diagnostics used to distinguish hook, offset discovery, and task traversal failures
        asyncio_initialized,
        asyncio_runtime_offsets_discovered,
        Length_
    };
    struct FlagInfo
    {
        Flag id;
        std::string_view name;
    };
    static constexpr std::array<FlagInfo, static_cast<size_t>(Flag::Length_)> flag_info{ {
      { Flag::asyncio_initialized, "asyncio_initialized" },
      { Flag::asyncio_runtime_offsets_discovered, "asyncio_runtime_offsets_discovered" },
    } };
    static_assert(covers_every_value_in_order(flag_info), "flag_info must list every Flag once, in enum order");
    static_assert(names_sorted(flag_info), "flag_info names must be in alphabetical order");
    // The JSON writes the ProcessStats flags right after these, so together they stay in alphabetical order.
    static_assert(flag_info.back().name < ProcessStats::flag_info.front().name,
                  "ProcessStats flag names must sort after ProfilerStats flag names");

  private:
    static void add_pending(Counter counter, size_t count);

    std::string build_internal_metadata_json(const ProcessStats& process_stats, size_t serialize_failed_count) const;

    std::array<size_t, counter_info.size()> counters{};
    std::array<std::optional<size_t>, gauge_info.size()> gauges{};
    std::array<std::optional<bool>, flag_info.size()> flags{};

    // Whether any sampled thread had a tracked asyncio loop during the current profile period.
    // Stays true once set (see set_asyncio_loop_tracked).
    std::optional<bool> asyncio_loop_tracked;

    // Peak number of asyncio tasks seen across sampled threads in any single sampling
    // cycle during the current profile period (see set_asyncio_task_count).
    std::optional<size_t> asyncio_task_count;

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

    // Moves the counts added since the last call onto the lock-free counters of this object. Uploads
    // call it through take_internal_metadata_json(); tests call it to read the pending counts.
    void collect_pending();

    void set_asyncio_loop_tracked(bool tracked);

    void set_asyncio_task_count(size_t count);
    std::optional<size_t> get_asyncio_task_count() const;

    // Returns the JSON included in the libdatadog payload of the profile that just serialized: these
    // stats with the pending lock-free counts, the process_stats and the serialize failures taken
    // from it. Then resets these stats for the next profile.
    std::string take_internal_metadata_json(ProcessStats& process_stats);

    void reset_state();
};

} // namespace Datadog
