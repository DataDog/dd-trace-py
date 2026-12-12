#include "profiler_stats.hpp"

#include <atomic>

namespace {

void
append_key(std::string& s, std::string_view key)
{
    // s holds "{" until the first field is written
    if (s.size() > 1) {
        s += ',';
    }
    s += '"';
    s += key;
    s += "\": ";
}

void
append_field(std::string& s, std::string_view key, size_t value)
{
    append_key(s, key);
    s += std::to_string(value);
}

void
append_field(std::string& s, std::string_view key, bool value)
{
    append_key(s, key);
    s += value ? "true" : "false";
}

// An unset optional is left out of the JSON.
template<typename T>
void
append_field(std::string& s, std::string_view key, const std::optional<T>& value)
{
    if (value.has_value()) {
        append_field(s, key, *value);
    }
}

void
append_nested_size_field(std::string& s, const char* key, size_t value)
{
    s += '"';
    s += key;
    s += "\": ";
    s += std::to_string(value);
}

void
append_frame_truncation_json(std::string& s, const Datadog::FrameStats& frame_stats)
{
    append_key(s, "frame_truncation");
    s += '{';
    bool first = true;
    for (size_t i = 0; i < Datadog::kFrameCollectorCount; ++i) {
        const auto& stats = frame_stats.collectors[i];
        if (stats.samples == 0) {
            continue;
        }
        if (!first) {
            s += ',';
        }
        first = false;

        s += '"';
        s += Datadog::frame_collector_name(static_cast<Datadog::FrameCollector>(i));
        s += "\": {";
        append_nested_size_field(s, "max_frames", stats.max_frames);
        s += ',';
        append_nested_size_field(s, "samples", stats.samples);
        s += ',';
        append_nested_size_field(s, "samples_truncated", stats.samples_truncated);
        s += ',';
        append_nested_size_field(s, "frames_dropped", stats.frames_dropped);
        s += ',';
        append_nested_size_field(s, "max_depth", stats.max_depth);
        // Named keys (le_64, …, gt_599) match the frames.stack_depth depth= tags.
        s += R"(,"depth_buckets": {)";
        for (size_t b = 0; b < Datadog::kFrameDepthBucketCount; ++b) {
            if (b > 0) {
                s += ',';
            }
            s += '"';
            s += Datadog::frame_depth_bucket_name(b);
            s += "\": ";
            s += std::to_string(stats.depth_buckets[b]);
        }
        s += "}}";
    }
    s += '}';
}

// Pending counts of the lock-free counters, indexed by Counter (see CounterInfo::lock_free). Only the
// lock-free rows are used.
std::array<std::atomic<size_t>, Datadog::ProfilerStats::counter_info.size()> g_pending_counts{};

size_t
take_pending(size_t index)
{
    return g_pending_counts[index].exchange(0, std::memory_order_relaxed);
}

} // namespace

const char*
Datadog::frame_collector_name(FrameCollector collector)
{
    switch (collector) {
        case FrameCollector::alloc:
            return "alloc";
        case FrameCollector::heap:
            return "heap";
        default:
            return "unknown";
    }
}

void
Datadog::FrameTruncationStats::record(size_t kept_frames, size_t dropped_frames, unsigned int sample_max_frames)
{
    max_frames = sample_max_frames;
    ++samples;

    if (dropped_frames > 0) {
        ++samples_truncated;
        frames_dropped += dropped_frames;
    }

    const size_t depth = kept_frames + dropped_frames;
    if (depth > max_depth) {
        max_depth = depth;
    }

    size_t bucket = 0;
    while (bucket < kFrameDepthBucketCount - 1 && depth > kFrameDepthBucketEdges[bucket]) {
        ++bucket;
    }
    ++depth_buckets[bucket];
}

Datadog::ProcessStats::ProcessStats()
{
    for (auto& value : values) {
        value.store(value_unset, std::memory_order_relaxed);
    }
}

void
Datadog::ProcessStats::set(Value id, size_t value)
{
    values[static_cast<size_t>(id)].store(value, std::memory_order_relaxed);
}

std::optional<size_t>
Datadog::ProcessStats::get(Value id) const
{
    const size_t value = values[static_cast<size_t>(id)].load(std::memory_order_relaxed);
    if (value == value_unset) {
        return std::nullopt;
    }
    return value;
}

void
Datadog::ProcessStats::set(Flag flag, bool value)
{
    flags[static_cast<size_t>(flag)].store(value ? true_value : false_value, std::memory_order_relaxed);
}

std::optional<bool>
Datadog::ProcessStats::get(Flag flag) const
{
    const std::uint8_t value = flags[static_cast<size_t>(flag)].load(std::memory_order_relaxed);
    if (value == unset) {
        return std::nullopt;
    }
    return value == true_value;
}

void
Datadog::ProcessStats::add(Counter counter, size_t count)
{
    counters[static_cast<size_t>(counter)].fetch_add(count, std::memory_order_relaxed);
}

size_t
Datadog::ProcessStats::take(Counter counter)
{
    return counters[static_cast<size_t>(counter)].exchange(0, std::memory_order_relaxed);
}

void
Datadog::ProcessStats::postfork_child()
{
    for (auto& counter : counters) {
        counter.store(0, std::memory_order_relaxed);
    }
}

void
Datadog::ProfilerStats::add(Counter counter, size_t count)
{
    counters[static_cast<size_t>(counter)] += count;
}

size_t
Datadog::ProfilerStats::get(Counter counter) const
{
    return counters[static_cast<size_t>(counter)];
}

void
Datadog::ProfilerStats::set(Gauge gauge, size_t value)
{
    gauges[static_cast<size_t>(gauge)] = value;
}

std::optional<size_t>
Datadog::ProfilerStats::get(Gauge gauge) const
{
    return gauges[static_cast<size_t>(gauge)];
}

void
Datadog::ProfilerStats::set(Flag flag, bool value)
{
    flags[static_cast<size_t>(flag)] = value;
}

std::optional<bool>
Datadog::ProfilerStats::get(Flag flag) const
{
    return flags[static_cast<size_t>(flag)];
}

void
Datadog::ProfilerStats::reset_state()
{
    counters.fill(0);
    // This profile is being discarded, so pending counts go with it.
    for (size_t i = 0; i < counters.size(); ++i) {
        if (counter_info[i].lock_free) {
            (void)take_pending(i);
        }
    }
    gauges.fill(std::nullopt);
    flags.fill(std::nullopt);
    asyncio_loop_tracked = std::nullopt;
    asyncio_task_count = std::nullopt;
    frame_stats = FrameStats{};
}

void
Datadog::ProfilerStats::add_pending(Counter counter, size_t count)
{
    g_pending_counts[static_cast<size_t>(counter)].fetch_add(count, std::memory_order_relaxed);
}

void
Datadog::ProfilerStats::collect_pending()
{
    for (size_t i = 0; i < counters.size(); ++i) {
        if (counter_info[i].lock_free) {
            counters[i] += take_pending(i);
        }
    }
}

void
Datadog::ProfilerStats::set_asyncio_loop_tracked(bool tracked)
{
    // Stays true for the rest of the profile period once any sampling cycle saw a tracked loop
    if (!asyncio_loop_tracked.value_or(false)) {
        asyncio_loop_tracked = tracked;
    }
}

void
Datadog::ProfilerStats::set_asyncio_task_count(size_t count)
{
    // Track the peak (max) asyncio task count observed across sampling cycles
    // within a profile period
    if (!asyncio_task_count.has_value() || count > *asyncio_task_count) {
        asyncio_task_count = count;
    }
}

void
Datadog::ProfilerStats::record_frame_truncation(FrameCollector collector,
                                                size_t kept_frames,
                                                size_t dropped_frames,
                                                unsigned int max_frames)
{
    const auto idx = static_cast<size_t>(collector);
    if (idx >= kFrameCollectorCount) {
        return;
    }
    frame_stats.collectors[idx].record(kept_frames, dropped_frames, max_frames);
}

void
Datadog::ProfilerStats::add_memalloc_walk_ns(uint64_t walk_ns)
{
    frame_stats.memalloc_walk_ns += walk_ns;
}

const Datadog::FrameStats&
Datadog::ProfilerStats::get_frame_stats() const
{
    return frame_stats;
}

std::string
Datadog::ProfilerStats::take_internal_metadata_json(ProcessStats& process_stats)
{
    collect_pending();
    ProcessCounts process_counts{};
    for (size_t i = 0; i < process_counts.size(); ++i) {
        process_counts[i] = process_stats.take(static_cast<ProcessStats::Counter>(i));
    }
    std::string json = build_internal_metadata_json(process_stats, process_counts);
    reset_state();
    return json;
}

std::string
Datadog::ProfilerStats::get_internal_metadata_json(const ProcessStats& process_stats) const
{
    // Only the uploaded profile reports the ProcessStats counters; telemetry skips their keys (_SKIPPED_KEYS).
    return build_internal_metadata_json(process_stats, std::nullopt);
}

std::string
Datadog::ProfilerStats::build_internal_metadata_json(const ProcessStats& process_stats,
                                                     const std::optional<ProcessCounts>& process_counts) const
{
    std::string internal_metadata_json;

    internal_metadata_json += "{";

    for (size_t i = 0; i < counters.size(); ++i) {
        append_field(internal_metadata_json, counter_info[i].name, counters[i]);
    }
    if (process_counts.has_value()) {
        for (size_t i = 0; i < process_counts->size(); ++i) {
            append_field(internal_metadata_json, ProcessStats::counter_info[i].name, (*process_counts)[i]);
        }
    }

    for (size_t i = 0; i < gauges.size(); ++i) {
        append_field(internal_metadata_json, gauge_info[i].name, gauges[i]);
    }
    for (size_t i = 0; i < ProcessStats::value_info.size(); ++i) {
        append_field(internal_metadata_json,
                     ProcessStats::value_info[i].name,
                     process_stats.get(static_cast<ProcessStats::Value>(i)));
    }
    append_field(internal_metadata_json, "asyncio_task_count", asyncio_task_count);

    for (size_t i = 0; i < flags.size(); ++i) {
        append_field(internal_metadata_json, flag_info[i].name, flags[i]);
    }
    for (size_t i = 0; i < ProcessStats::flag_info.size(); ++i) {
        append_field(internal_metadata_json,
                     ProcessStats::flag_info[i].name,
                     process_stats.get(static_cast<ProcessStats::Flag>(i)));
    }
    append_field(internal_metadata_json, "asyncio_loop_tracked", asyncio_loop_tracked);

    append_key(internal_metadata_json, "memalloc_walk_ns");
    internal_metadata_json += std::to_string(frame_stats.memalloc_walk_ns);
    append_frame_truncation_json(internal_metadata_json, frame_stats);

    internal_metadata_json += "}";

    return internal_metadata_json;
}
