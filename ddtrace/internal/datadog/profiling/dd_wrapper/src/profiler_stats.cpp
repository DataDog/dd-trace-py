#include "profiler_stats.hpp"

#include <atomic>
#include <charconv>

namespace {

void
append_to_string(std::string& s, size_t value)
{
    char buf[128];
    auto [ptr, ec] = std::to_chars(std::begin(buf), std::end(buf), value);
    s.append(buf, ptr);
}

// Appends (numerator / denominator * 100.0) formatted with 4 decimal places.
// Locale-independent and portable across all C++17 standard libraries.
void
append_percentage_4dp(std::string& s, size_t numerator, size_t denominator)
{
    const double pct = (static_cast<double>(numerator) * 100.0) / static_cast<double>(denominator);
    const auto scaled = static_cast<size_t>(pct * 10000.0 + 0.5);
    const size_t whole = scaled / 10000;
    const size_t frac = scaled % 10000;

    append_to_string(s, whole);
    s += '.';
    char frac_buf[4] = {
        static_cast<char>('0' + (frac / 1000) % 10),
        static_cast<char>('0' + (frac / 100) % 10),
        static_cast<char>('0' + (frac / 10) % 10),
        static_cast<char>('0' + frac % 10),
    };
    s.append(frac_buf, sizeof(frac_buf));
}

void
append_optional_bool(std::string& s, const char* key, const std::optional<bool>& value)
{
    if (!value.has_value()) {
        return;
    }
    s += '"';
    s += key;
    s += "\": ";
    s += *value ? "true" : "false";
    s += ',';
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
Datadog::ProfilerStats::increment_sampling_event_count(size_t k_sampling_event_count)
{
    sampling_event_count += k_sampling_event_count;
}

size_t
Datadog::ProfilerStats::get_sampling_event_count() const
{
    return sampling_event_count;
}

void
Datadog::ProfilerStats::increment_sample_count(size_t k_sample_count)
{
    sample_count += k_sample_count;
}

size_t
Datadog::ProfilerStats::get_sample_count() const
{
    return sample_count;
}

void
Datadog::ProfilerStats::reset_state()
{
    sample_count = 0;
    sampling_event_count = 0;
    sampling_interval_us = std::nullopt;
    string_table_count = std::nullopt;
    copy_memory_error_count = 0;
    intern_failed_count = 0;
    // This profile is being discarded, so pending skips go with it.
    (void)take_pending_intern_failed_count();
    heap_tracker_size = std::nullopt;
    heap_tracker_cap_drops = std::nullopt;
    heap_tracker_failed_drops = std::nullopt;
    asyncio_initialized = std::nullopt;
    asyncio_loop_tracked = std::nullopt;
    asyncio_runtime_offsets_discovered = std::nullopt;
    asyncio_interpreter_tasks_head_offset = std::nullopt;
    asyncio_thread_tasks_head_offset = std::nullopt;
    asyncio_task_count = std::nullopt;
    greenlet_count = std::nullopt;
    sample_capture_cpu_time_us = 0;
    sdk_profiling_samples = 0;
    sdk_tracing_samples = 0;
    sdk_appsec_samples = 0;
    sdk_other_samples = 0;
    total_classified_samples = 0;
    sdk_profiling_cpu_time_ns = 0;
    sdk_tracing_cpu_time_ns = 0;
    sdk_appsec_cpu_time_ns = 0;
    sdk_other_cpu_time_ns = 0;
    total_classified_cpu_time_ns = 0;
    // fast_copy_memory_* static fields are intentionally not reset (see setters).
    // serialize_failed_count is not reset either: it counts earlier profiles, not this one.
}

void
Datadog::ProfilerStats::set_fast_copy_memory_enabled(bool enabled)
{
    fast_copy_memory_enabled = enabled;
}

std::optional<bool>
Datadog::ProfilerStats::get_fast_copy_memory_enabled() const
{
    return fast_copy_memory_enabled;
}

void
Datadog::ProfilerStats::set_fast_copy_memory_user_disabled(bool disabled)
{
    fast_copy_memory_user_disabled = disabled;
}

std::optional<bool>
Datadog::ProfilerStats::get_fast_copy_memory_user_disabled() const
{
    return fast_copy_memory_user_disabled;
}

void
Datadog::ProfilerStats::set_fast_copy_memory_capable(bool capable)
{
    fast_copy_memory_capable = capable;
}

std::optional<bool>
Datadog::ProfilerStats::get_fast_copy_memory_capable() const
{
    return fast_copy_memory_capable;
}

void
Datadog::ProfilerStats::set_fast_copy_memory_syscall_fallback(bool fallback)
{
    fast_copy_memory_syscall_fallback = fallback;
}

std::optional<bool>
Datadog::ProfilerStats::get_fast_copy_memory_syscall_fallback() const
{
    return fast_copy_memory_syscall_fallback;
}

void
Datadog::ProfilerStats::set_fast_copy_memory_desired(bool desired)
{
    fast_copy_memory_desired = desired;
}

std::optional<bool>
Datadog::ProfilerStats::get_fast_copy_memory_desired() const
{
    return fast_copy_memory_desired;
}

void
Datadog::ProfilerStats::copy_fast_copy_metadata_from(const ProfilerStats& other)
{
    if (auto value = other.get_fast_copy_memory_user_disabled()) {
        set_fast_copy_memory_user_disabled(*value);
    }
    if (auto value = other.get_fast_copy_memory_capable()) {
        set_fast_copy_memory_capable(*value);
    }
    if (auto value = other.get_fast_copy_memory_syscall_fallback()) {
        set_fast_copy_memory_syscall_fallback(*value);
    }
    if (auto value = other.get_fast_copy_memory_desired()) {
        set_fast_copy_memory_desired(*value);
    }
    if (auto value = other.get_fast_copy_memory_enabled()) {
        set_fast_copy_memory_enabled(*value);
    }
}

void
Datadog::ProfilerStats::add_copy_memory_error_count(size_t count)
{
    copy_memory_error_count += count;
}

size_t
Datadog::ProfilerStats::get_copy_memory_error_count() const
{
    return copy_memory_error_count;
}

void
Datadog::ProfilerStats::incr_intern_failed_count()
{
    g_pending_intern_failed_count.fetch_add(1, std::memory_order_relaxed);
}

size_t
Datadog::ProfilerStats::get_intern_failed_count() const
{
    return intern_failed_count;
}

void
Datadog::ProfilerStats::add_pending_intern_failed_count()
{
    intern_failed_count += take_pending_intern_failed_count();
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
Datadog::ProfilerStats::set_sampling_interval_us(size_t interval_us)
{
    sampling_interval_us = interval_us;
}

std::optional<size_t>
Datadog::ProfilerStats::get_sampling_interval_us() const
{
    return sampling_interval_us;
}

void
Datadog::ProfilerStats::set_string_table_count(size_t count)
{
    string_table_count = count;
}

std::optional<size_t>
Datadog::ProfilerStats::get_string_table_count() const
{
    return string_table_count;
}

void
Datadog::ProfilerStats::set_heap_tracker_size(size_t count)
{
    heap_tracker_size = count;
}

std::optional<size_t>
Datadog::ProfilerStats::get_heap_tracker_size() const
{
    return heap_tracker_size;
}

void
Datadog::ProfilerStats::set_heap_tracker_cap_drops(size_t count)
{
    heap_tracker_cap_drops = count;
}

std::optional<size_t>
Datadog::ProfilerStats::get_heap_tracker_cap_drops() const
{
    return heap_tracker_cap_drops;
}

void
Datadog::ProfilerStats::set_heap_tracker_failed_drops(size_t count)
{
    heap_tracker_failed_drops = count;
}

std::optional<size_t>
Datadog::ProfilerStats::get_heap_tracker_failed_drops() const
{
    return heap_tracker_failed_drops;
}

void
Datadog::ProfilerStats::set_asyncio_initialized(bool initialized)
{
    asyncio_initialized = initialized;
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
Datadog::ProfilerStats::set_asyncio_runtime_offsets_discovered(bool discovered)
{
    asyncio_runtime_offsets_discovered = discovered;
}

void
Datadog::ProfilerStats::set_asyncio_interpreter_tasks_head_offset(size_t offset)
{
    asyncio_interpreter_tasks_head_offset = offset;
}

std::optional<size_t>
Datadog::ProfilerStats::get_asyncio_interpreter_tasks_head_offset() const
{
    return asyncio_interpreter_tasks_head_offset;
}

void
Datadog::ProfilerStats::set_asyncio_thread_tasks_head_offset(size_t offset)
{
    asyncio_thread_tasks_head_offset = offset;
}

std::optional<size_t>
Datadog::ProfilerStats::get_asyncio_thread_tasks_head_offset() const
{
    return asyncio_thread_tasks_head_offset;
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

void
Datadog::ProfilerStats::set_greenlet_count(size_t count)
{
    greenlet_count = count;
}

std::optional<size_t>
Datadog::ProfilerStats::get_greenlet_count() const
{
    return greenlet_count;
}

void
Datadog::ProfilerStats::add_sample_capture_cpu_time_us(size_t cpu_time_us)
{
    sample_capture_cpu_time_us += cpu_time_us;
}

size_t
Datadog::ProfilerStats::get_sample_capture_cpu_time_us() const
{
    return sample_capture_cpu_time_us;
}

void
Datadog::ProfilerStats::record_leaf_sample(LeafFrameCategory category, size_t cpu_time_ns)
{
    if (category == LeafFrameCategory::Unclassified) {
        return;
    }

    ++total_classified_samples;
    total_classified_cpu_time_ns += cpu_time_ns;

    switch (category) {
        case LeafFrameCategory::SdkProfiling:
            ++sdk_profiling_samples;
            sdk_profiling_cpu_time_ns += cpu_time_ns;
            break;
        case LeafFrameCategory::SdkTracing:
            ++sdk_tracing_samples;
            sdk_tracing_cpu_time_ns += cpu_time_ns;
            break;
        case LeafFrameCategory::SdkAppSec:
            ++sdk_appsec_samples;
            sdk_appsec_cpu_time_ns += cpu_time_ns;
            break;
        case LeafFrameCategory::SdkOther:
            ++sdk_other_samples;
            sdk_other_cpu_time_ns += cpu_time_ns;
            break;
        case LeafFrameCategory::NonSdk:
        case LeafFrameCategory::Unclassified:
            break;
    }
}

size_t
Datadog::ProfilerStats::get_sdk_profiling_samples() const
{
    return sdk_profiling_samples;
}

size_t
Datadog::ProfilerStats::get_sdk_tracing_samples() const
{
    return sdk_tracing_samples;
}

size_t
Datadog::ProfilerStats::get_sdk_appsec_samples() const
{
    return sdk_appsec_samples;
}

size_t
Datadog::ProfilerStats::get_sdk_other_samples() const
{
    return sdk_other_samples;
}

size_t
Datadog::ProfilerStats::get_total_classified_samples() const
{
    return total_classified_samples;
}

size_t
Datadog::ProfilerStats::get_sdk_profiling_cpu_time_ns() const
{
    return sdk_profiling_cpu_time_ns;
}

size_t
Datadog::ProfilerStats::get_sdk_tracing_cpu_time_ns() const
{
    return sdk_tracing_cpu_time_ns;
}

size_t
Datadog::ProfilerStats::get_sdk_appsec_cpu_time_ns() const
{
    return sdk_appsec_cpu_time_ns;
}

size_t
Datadog::ProfilerStats::get_sdk_other_cpu_time_ns() const
{
    return sdk_other_cpu_time_ns;
}

size_t
Datadog::ProfilerStats::get_total_classified_cpu_time_ns() const
{
    return total_classified_cpu_time_ns;
}

std::string
Datadog::ProfilerStats::get_internal_metadata_json() const
{
    std::string internal_metadata_json;
    internal_metadata_json.reserve(512);

    internal_metadata_json += "{";

    auto maybe_sampling_interval = get_sampling_interval_us();
    if (maybe_sampling_interval) {
        internal_metadata_json += R"("sampling_interval_us": )";
        append_to_string(internal_metadata_json, *maybe_sampling_interval);
        internal_metadata_json += ",";
    }

    auto maybe_string_table_count = get_string_table_count();
    if (maybe_string_table_count) {
        internal_metadata_json += R"("string_table_count": )";
        append_to_string(internal_metadata_json, *maybe_string_table_count);
        internal_metadata_json += ",";
    }

    internal_metadata_json += R"("sample_count": )";
    append_to_string(internal_metadata_json, sample_count);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sampling_event_count": )";
    append_to_string(internal_metadata_json, sampling_event_count);
    internal_metadata_json += ",";

    auto maybe_fast_copy_enabled = get_fast_copy_memory_enabled();
    if (maybe_fast_copy_enabled) {
        internal_metadata_json += R"("fast_copy_memory_enabled": )";
        internal_metadata_json += *maybe_fast_copy_enabled ? "true" : "false";
        internal_metadata_json += ",";
    }

    append_optional_bool(internal_metadata_json, "fast_copy_memory_user_disabled", fast_copy_memory_user_disabled);
    append_optional_bool(internal_metadata_json, "fast_copy_memory_capable", fast_copy_memory_capable);
    append_optional_bool(
      internal_metadata_json, "fast_copy_memory_syscall_fallback", fast_copy_memory_syscall_fallback);
    append_optional_bool(internal_metadata_json, "fast_copy_memory_desired", fast_copy_memory_desired);

    auto maybe_heap_tracker_count = get_heap_tracker_size();
    if (maybe_heap_tracker_count) {
        internal_metadata_json += R"("heap_tracker_count": )";
        append_to_string(internal_metadata_json, *maybe_heap_tracker_count);
        internal_metadata_json += ",";
    }

    auto maybe_heap_cap_drops = get_heap_tracker_cap_drops();
    if (maybe_heap_cap_drops) {
        internal_metadata_json += R"("heap_tracker_cap_drops": )";
        append_to_string(internal_metadata_json, *maybe_heap_cap_drops);
        internal_metadata_json += ",";
    }

    auto maybe_heap_failed_drops = get_heap_tracker_failed_drops();
    if (maybe_heap_failed_drops) {
        internal_metadata_json += R"("heap_tracker_failed_drops": )";
        append_to_string(internal_metadata_json, *maybe_heap_failed_drops);
        internal_metadata_json += ",";
    }

    append_optional_bool(internal_metadata_json, "asyncio_initialized", asyncio_initialized);
    append_optional_bool(internal_metadata_json, "asyncio_loop_tracked", asyncio_loop_tracked);
    append_optional_bool(
      internal_metadata_json, "asyncio_runtime_offsets_discovered", asyncio_runtime_offsets_discovered);

    auto maybe_asyncio_interpreter_offset = get_asyncio_interpreter_tasks_head_offset();
    if (maybe_asyncio_interpreter_offset) {
        internal_metadata_json += R"("asyncio_interpreter_tasks_head_offset": )";
        append_to_string(internal_metadata_json, *maybe_asyncio_interpreter_offset);
        internal_metadata_json += ",";
    }

    auto maybe_asyncio_thread_offset = get_asyncio_thread_tasks_head_offset();
    if (maybe_asyncio_thread_offset) {
        internal_metadata_json += R"("asyncio_thread_tasks_head_offset": )";
        append_to_string(internal_metadata_json, *maybe_asyncio_thread_offset);
        internal_metadata_json += ",";
    }

    auto maybe_asyncio_task_count = get_asyncio_task_count();
    if (maybe_asyncio_task_count) {
        internal_metadata_json += R"("asyncio_task_count": )";
        append_to_string(internal_metadata_json, *maybe_asyncio_task_count);
        internal_metadata_json += ",";
    }

    auto maybe_greenlet_count = get_greenlet_count();
    if (maybe_greenlet_count) {
        internal_metadata_json += R"("greenlet_count": )";
        append_to_string(internal_metadata_json, *maybe_greenlet_count);
        internal_metadata_json += ",";
    }

    internal_metadata_json += R"("copy_memory_error_count": )";
    append_to_string(internal_metadata_json, copy_memory_error_count);
    internal_metadata_json += ",";

    internal_metadata_json += R"("intern_failed_count": )";
    append_to_string(internal_metadata_json, intern_failed_count);
    internal_metadata_json += ",";

    internal_metadata_json += R"("serialize_failed_count": )";
    append_to_string(internal_metadata_json, serialize_failed_count);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_profiling_samples": )";
    append_to_string(internal_metadata_json, sdk_profiling_samples);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_tracing_samples": )";
    append_to_string(internal_metadata_json, sdk_tracing_samples);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_appsec_samples": )";
    append_to_string(internal_metadata_json, sdk_appsec_samples);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_other_samples": )";
    append_to_string(internal_metadata_json, sdk_other_samples);
    internal_metadata_json += ",";

    internal_metadata_json += R"("total_classified_samples": )";
    append_to_string(internal_metadata_json, total_classified_samples);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_profiling_cpu_time_ns": )";
    append_to_string(internal_metadata_json, sdk_profiling_cpu_time_ns);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_tracing_cpu_time_ns": )";
    append_to_string(internal_metadata_json, sdk_tracing_cpu_time_ns);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_appsec_cpu_time_ns": )";
    append_to_string(internal_metadata_json, sdk_appsec_cpu_time_ns);
    internal_metadata_json += ",";

    internal_metadata_json += R"("sdk_other_cpu_time_ns": )";
    append_to_string(internal_metadata_json, sdk_other_cpu_time_ns);
    internal_metadata_json += ",";

    internal_metadata_json += R"("total_classified_cpu_time_ns": )";
    append_to_string(internal_metadata_json, total_classified_cpu_time_ns);
    internal_metadata_json += ",";

    if (total_classified_samples > 0) {
        internal_metadata_json += R"("profiler_sample_pct": )";
        append_percentage_4dp(internal_metadata_json, sdk_profiling_samples, total_classified_samples);
        internal_metadata_json += ",";
    }

    if (total_classified_cpu_time_ns > 0) {
        internal_metadata_json += R"("profiler_cpu_pct": )";
        append_percentage_4dp(internal_metadata_json, sdk_profiling_cpu_time_ns, total_classified_cpu_time_ns);
        internal_metadata_json += ",";
    }

    internal_metadata_json += R"("sample_capture_cpu_time_us": )";
    append_to_string(internal_metadata_json, sample_capture_cpu_time_us);

    internal_metadata_json += "}";

    return internal_metadata_json;
}
