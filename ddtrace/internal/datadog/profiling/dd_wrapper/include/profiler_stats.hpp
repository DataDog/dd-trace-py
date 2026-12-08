#pragma once

#include "leaf_frame_classifier.hpp"

#include <cstddef>
#include <optional>
#include <string>

namespace Datadog {

/*
ProfilerStats holds statistics around Profiling to be sent along
with the actual Profiles.

None of its methods are thread-safe and it should typically used with
a mutex to protect access to the data.
*/
class ProfilerStats
{
  private:
    // Number of samples collected (one per thread)
    size_t sample_count = 0;

    // Number of sampling events (one per collection cycle)
    size_t sampling_event_count = 0;

    // The latest sampling interval (in microseconds) as determined by adaptive sampling
    std::optional<size_t> sampling_interval_us;

    // Number of entries in the echion StringTable
    std::optional<size_t> string_table_count;

    // Whether fast_copy_memory (safe_memcpy) is enabled; unset until the sampler starts
    std::optional<bool> fast_copy_memory_enabled;

    // User opted out of fast copy (env var or set_fast_copy(false)); static per process
    std::optional<bool> fast_copy_memory_user_disabled;

    // Whether safe_memcpy initialized at startup; static per process
    std::optional<bool> fast_copy_memory_capable;

    // Sticky: fell back to syscall copy (init failure, foreign handler, etc.)
    std::optional<bool> fast_copy_memory_syscall_fallback;

    // Desired: reclaim intent surviving warmup (active is cleared)
    std::optional<bool> fast_copy_memory_desired;

    // Number of copy_memory errors accumulated since the last profile reset (i.e. since the last upload)
    size_t copy_memory_error_count = 0;

    // Frames left out of a sample because interning the name or function failed.
    // Increments are counted off to the side until the upload snapshot, because
    // the skip can happen on a thread that does not hold the profile lock.
    size_t intern_failed_count = 0;

    // Earlier profiles that failed to serialize, and so were dropped, since the last profile that
    // serialized. Reported with the next profile that serializes. reset_state() keeps it, because the
    // failed attempts it counts are not part of the profile being discarded.
    size_t serialize_failed_count = 0;

    // Number of currently tracked allocations in the heap tracker
    std::optional<size_t> heap_tracker_size;

    // Samples dropped because the cap was reached (cumulative over tracker lifetime)
    std::optional<size_t> heap_tracker_cap_drops;

    // Samples dropped because building or exporting them threw, e.g. out of memory
    // (cumulative over tracker lifetime)
    std::optional<size_t> heap_tracker_failed_drops;

    // Asyncio diagnostics used to distinguish hook, loop tracking, offset discovery, and task traversal failures.
    std::optional<bool> asyncio_initialized;
    // Whether any sampled thread had a tracked asyncio loop during the current profile period.
    std::optional<bool> asyncio_loop_tracked;
    std::optional<bool> asyncio_runtime_offsets_discovered;
    std::optional<size_t> asyncio_interpreter_tasks_head_offset;
    std::optional<size_t> asyncio_thread_tasks_head_offset;

    // Peak number of asyncio tasks seen across sampled threads in any single sampling
    // cycle during the current profile period (see set_asyncio_task_count).
    std::optional<size_t> asyncio_task_count;

    // Number of greenlets currently tracked by the stack profiler
    std::optional<size_t> greenlet_count;

    // Total CPU time (in microseconds) spent by the sampler thread capturing samples
    size_t sample_capture_cpu_time_us = 0;

    // Leaf-frame self-time SDK attribution counters for CPU/wall samples.
    // Only the innermost (leaf, index 0) frame filename is classified so wrapper
    // frames higher in the call stack never inflate SDK attribution.
    size_t sdk_profiling_samples = 0;
    size_t sdk_tracing_samples = 0;
    size_t sdk_appsec_samples = 0;
    size_t sdk_other_samples = 0;
    size_t total_classified_samples = 0;

    // CPU-time weighted leaf-frame attribution sums (in nanoseconds), accumulated
    // from each classified sample's CPU time value when present.
    size_t sdk_profiling_cpu_time_ns = 0;
    size_t sdk_tracing_cpu_time_ns = 0;
    size_t sdk_appsec_cpu_time_ns = 0;
    size_t sdk_other_cpu_time_ns = 0;
    size_t total_classified_cpu_time_ns = 0;

  public:
    ProfilerStats() = default;
    ~ProfilerStats() = default;

    void increment_sample_count(size_t k_sample_count = 1);
    size_t get_sample_count() const;

    void increment_sampling_event_count(size_t k_sampling_event_count = 1);
    size_t get_sampling_event_count() const;

    void set_sampling_interval_us(size_t interval_us);
    std::optional<size_t> get_sampling_interval_us() const;

    void set_string_table_count(size_t count);
    std::optional<size_t> get_string_table_count() const;

    void set_fast_copy_memory_enabled(bool enabled);
    std::optional<bool> get_fast_copy_memory_enabled() const;

    void set_fast_copy_memory_user_disabled(bool disabled);
    std::optional<bool> get_fast_copy_memory_user_disabled() const;

    void set_fast_copy_memory_capable(bool capable);
    std::optional<bool> get_fast_copy_memory_capable() const;

    void set_fast_copy_memory_syscall_fallback(bool fallback);
    std::optional<bool> get_fast_copy_memory_syscall_fallback() const;

    void set_fast_copy_memory_desired(bool desired);
    std::optional<bool> get_fast_copy_memory_desired() const;

    // fast_copy_memory_* are process-static; carry them across ProfilerStats swaps.
    void copy_fast_copy_metadata_from(const ProfilerStats& other);

    void add_copy_memory_error_count(size_t count);
    size_t get_copy_memory_error_count() const;

    // One skipped frame. Safe to call from any thread.
    static void incr_intern_failed_count();
    size_t get_intern_failed_count() const;

    // Move skips counted since the last snapshot onto this object.
    void add_pending_intern_failed_count();

    void add_serialize_failed_count(size_t count);
    size_t get_serialize_failed_count() const;
    // For a process that must not report the failures of another one (the child after a fork).
    void clear_serialize_failed_count();

    void set_heap_tracker_size(size_t count);
    std::optional<size_t> get_heap_tracker_size() const;

    void set_heap_tracker_cap_drops(size_t count);
    std::optional<size_t> get_heap_tracker_cap_drops() const;

    void set_heap_tracker_failed_drops(size_t count);
    std::optional<size_t> get_heap_tracker_failed_drops() const;

    void set_asyncio_initialized(bool initialized);
    void set_asyncio_loop_tracked(bool tracked);
    void set_asyncio_runtime_offsets_discovered(bool discovered);

    void set_asyncio_interpreter_tasks_head_offset(size_t offset);
    std::optional<size_t> get_asyncio_interpreter_tasks_head_offset() const;

    void set_asyncio_thread_tasks_head_offset(size_t offset);
    std::optional<size_t> get_asyncio_thread_tasks_head_offset() const;

    void set_asyncio_task_count(size_t count);
    std::optional<size_t> get_asyncio_task_count() const;

    void set_greenlet_count(size_t count);
    std::optional<size_t> get_greenlet_count() const;

    void add_sample_capture_cpu_time_us(size_t cpu_time_us);
    size_t get_sample_capture_cpu_time_us() const;

    void record_leaf_sample(LeafFrameCategory category, size_t cpu_time_ns = 0);

    size_t get_sdk_profiling_samples() const;
    size_t get_sdk_tracing_samples() const;
    size_t get_sdk_appsec_samples() const;
    size_t get_sdk_other_samples() const;
    size_t get_total_classified_samples() const;

    size_t get_sdk_profiling_cpu_time_ns() const;
    size_t get_sdk_tracing_cpu_time_ns() const;
    size_t get_sdk_appsec_cpu_time_ns() const;
    size_t get_sdk_other_cpu_time_ns() const;
    size_t get_total_classified_cpu_time_ns() const;

    // Returns a JSON string containing relevant Profiler Stats to be included
    // in the libdatadog payload.
    std::string get_internal_metadata_json() const;

    void reset_state();
};

} // namespace Datadog