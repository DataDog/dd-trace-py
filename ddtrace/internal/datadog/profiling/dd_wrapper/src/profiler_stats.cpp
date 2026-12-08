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

template<typename T>
void
append_optional_field(std::string& s, std::string_view key, const std::optional<T>& value)
{
    if (value.has_value()) {
        append_field(s, key, *value);
    }
}

// Skip sites run without the profile lock, so they cannot touch ProfilerStats
// directly. The count stays here until the upload snapshot, or until a discarded
// profile drops it.
std::atomic<size_t> g_pending_intern_failed_count{ 0 };

size_t
take_pending_intern_failed_count()
{
    return g_pending_intern_failed_count.exchange(0, std::memory_order_relaxed);
}

} // namespace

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
    // This profile is being discarded, so pending skips go with it.
    (void)take_pending_intern_failed_count();
    gauges.fill(std::nullopt);
    for (size_t i = 0; i < flags.size(); ++i) {
        if (!flag_survives_reset(static_cast<Flag>(i))) {
            flags[i] = std::nullopt;
        }
    }
    asyncio_loop_tracked = std::nullopt;
    asyncio_task_count = std::nullopt;
    // serialize_failed_count is not reset: it counts earlier profiles, not this one.
}

void
Datadog::ProfilerStats::copy_fast_copy_metadata_from(const ProfilerStats& other)
{
    for (size_t i = 0; i < flags.size(); ++i) {
        if (flag_survives_reset(static_cast<Flag>(i)) && other.flags[i].has_value()) {
            flags[i] = other.flags[i];
        }
    }
}

void
Datadog::ProfilerStats::incr_intern_failed_count()
{
    g_pending_intern_failed_count.fetch_add(1, std::memory_order_relaxed);
}

void
Datadog::ProfilerStats::add_pending_intern_failed_count()
{
    add(Counter::intern_failed_count, take_pending_intern_failed_count());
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
Datadog::ProfilerStats::get_internal_metadata_json() const
{
    std::string internal_metadata_json;
    internal_metadata_json.reserve(128);

    internal_metadata_json += "{";

    for (size_t i = 0; i < counters.size(); ++i) {
        append_field(internal_metadata_json, counter_names[i], counters[i]);
    }
    append_field(internal_metadata_json, "serialize_failed_count", serialize_failed_count);

    for (size_t i = 0; i < gauges.size(); ++i) {
        append_optional_field(internal_metadata_json, gauge_names[i], gauges[i]);
    }
    append_optional_field(internal_metadata_json, "asyncio_task_count", asyncio_task_count);

    for (size_t i = 0; i < flags.size(); ++i) {
        append_optional_field(internal_metadata_json, flag_names[i], flags[i]);
    }
    append_optional_field(internal_metadata_json, "asyncio_loop_tracked", asyncio_loop_tracked);

    internal_metadata_json += "}";

    return internal_metadata_json;
}
