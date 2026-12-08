#include "profiler_stats.hpp"

#include <atomic>
#include <charconv>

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
    char buf[128];
    auto [ptr, ec] = std::to_chars(std::begin(buf), std::end(buf), value);
    s.append(buf, ptr);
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

// Pending counts of the lock-free counters, indexed by Counter (see CounterInfo::lock_free). Only the
// lock-free rows are used.
std::array<std::atomic<size_t>, Datadog::ProfilerStats::counter_info.size()> g_pending_counts{};

size_t
take_pending(size_t index)
{
    return g_pending_counts[index].exchange(0, std::memory_order_relaxed);
}

} // namespace

void
Datadog::ProcessFlags::set(Flag flag, bool value)
{
    flags[static_cast<size_t>(flag)].store(value ? true_value : false_value, std::memory_order_relaxed);
}

std::optional<bool>
Datadog::ProcessFlags::get(Flag flag) const
{
    const std::uint8_t value = flags[static_cast<size_t>(flag)].load(std::memory_order_relaxed);
    if (value == unset) {
        return std::nullopt;
    }
    return value == true_value;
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
    // serialize_failed_count is not reset: it counts earlier profiles, not this one.
}

void
Datadog::ProfilerStats::record_pending(Counter counter, size_t count)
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
Datadog::ProfilerStats::add_serialize_failed_count(size_t count)
{
    serialize_failed_count += count;
}

size_t
Datadog::ProfilerStats::get_serialize_failed_count() const
{
    return serialize_failed_count;
}

void
Datadog::ProfilerStats::clear_serialize_failed_count()
{
    serialize_failed_count = 0;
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

std::optional<size_t>
Datadog::ProfilerStats::get_asyncio_task_count() const
{
    return asyncio_task_count;
}

std::string
Datadog::ProfilerStats::get_internal_metadata_json(const ProcessFlags& process_flags) const
{
    std::string internal_metadata_json;
    internal_metadata_json.reserve(128);

    internal_metadata_json += "{";

    for (size_t i = 0; i < counters.size(); ++i) {
        append_field(internal_metadata_json, counter_info[i].name, counters[i]);
    }
    append_field(internal_metadata_json, "serialize_failed_count", serialize_failed_count);

    for (size_t i = 0; i < gauges.size(); ++i) {
        append_field(internal_metadata_json, gauge_info[i].name, gauges[i]);
    }
    append_field(internal_metadata_json, "asyncio_task_count", asyncio_task_count);

    for (size_t i = 0; i < flags.size(); ++i) {
        append_field(internal_metadata_json, flag_info[i].name, flags[i]);
    }
    for (size_t i = 0; i < ProcessFlags::flag_info.size(); ++i) {
        append_field(internal_metadata_json,
                     ProcessFlags::flag_info[i].name,
                     process_flags.get(static_cast<ProcessFlags::Flag>(i)));
    }
    append_field(internal_metadata_json, "asyncio_loop_tracked", asyncio_loop_tracked);

    internal_metadata_json += "}";

    return internal_metadata_json;
}
