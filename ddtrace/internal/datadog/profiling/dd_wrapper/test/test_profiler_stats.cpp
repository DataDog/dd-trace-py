#include "profiler_stats.hpp"

#include <gtest/gtest.h>

#include <map>
#include <string>

using Counter = Datadog::ProfilerStats::Counter;
using Flag = Datadog::ProfilerStats::Flag;
using Gauge = Datadog::ProfilerStats::Gauge;

namespace {

// Splits the flat {"key": value,...} object written by get_internal_metadata_json into key -> raw value.
std::map<std::string, std::string>
parse_fields(const std::string& json)
{
    std::map<std::string, std::string> fields;
    EXPECT_TRUE(json.size() >= 2 && json.front() == '{' && json.back() == '}') << json;
    const std::string body = json.substr(1, json.size() - 2);
    size_t start = 0;
    while (start < body.size()) {
        size_t end = body.find(',', start);
        if (end == std::string::npos) {
            end = body.size();
        }
        const std::string field = body.substr(start, end - start);
        const size_t separator = field.find("\": ");
        EXPECT_TRUE(field.front() == '"' && separator != std::string::npos) << field;
        const std::string key = field.substr(1, separator - 1);
        EXPECT_EQ(fields.count(key), 0u) << "duplicate key " << key;
        fields[key] = field.substr(separator + 3);
        start = end + 1;
    }
    return fields;
}

// The fields of a fresh ProfilerStats (every counter at 0, nothing else set), plus the fast_copy_memory_*
// fields of from.
std::map<std::string, std::string>
fresh_fields_plus_fast_copy_flags(const std::map<std::string, std::string>& from = {})
{
    std::map<std::string, std::string> fields = {
        { "serialize_failed_count", "0" },
        { "memalloc_walk_ns", "0" },
        { "frame_truncation", "{}" },
    };
    for (const auto& info : Datadog::ProfilerStats::counter_info) {
        fields[std::string(info.name)] = "0";
    }
    for (const auto& [key, value] : from) {
        if (key.starts_with("fast_copy_memory_")) {
            fields[key] = value;
        }
    }
    return fields;
}

void
set_every_stat(Datadog::ProfilerStats& stats)
{
    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        stats.add(static_cast<Counter>(i), 10 + i);
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        stats.set(static_cast<Gauge>(i), 100 + i);
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        stats.set(static_cast<Flag>(i), i % 2 == 0);
    }
    stats.set_asyncio_task_count(8);
    stats.set_asyncio_loop_tracked(true);
}

} // namespace

// The pending lock-free counts are process-wide, so every test starts by dropping the ones earlier tests left.
class ProfilerStatsTest : public ::testing::Test
{
  protected:
    void SetUp() override { Datadog::ProfilerStats().collect_pending(); }
};

// Pins every key the backend receives, spelled out, so renaming an enum value or a metadata table entry
// fails here. Each stat is set by name so the expected values do not depend on enum order. sample_count,
// sampling_interval_us and asyncio_initialized are written twice: add() accumulates, set() overwrites.
TEST_F(ProfilerStatsTest, InternalMetadataJsonGolden)
{
    Datadog::ProfilerStats stats;
    stats.add(Counter::asyncio_task_unwind_failed_count, 19);
    stats.add(Counter::copy_memory_error_count, 13);
    stats.add(Counter::intern_failed_count, 17);
    stats.add(Counter::interpreter_walk_cycle_count, 14);
    stats.add(Counter::interpreter_walk_limit_count, 16);
    stats.add(Counter::interpreter_walk_uninitialised_count, 15);
    stats.add(Counter::sample_add_failed_count, 20);
    stats.add(Counter::sample_capture_cpu_time_us, 18);
    stats.add(Counter::sample_count);
    stats.add(Counter::sample_count, 10);
    stats.add(Counter::sampling_event_count, 12);
    stats.add(Counter::task_cap_skipped_count, 21);
    stats.add(Counter::thread_cap_skipped_count, 22);
    stats.add(Counter::thread_sample_failed_count, 23);
    stats.add_serialize_failed_count(7);
    stats.set(Gauge::asyncio_interpreter_tasks_head_offset, 105);
    stats.set(Gauge::asyncio_thread_tasks_head_offset, 106);
    stats.set(Gauge::greenlet_count, 107);
    stats.set(Gauge::heap_tracker_cap_drops, 103);
    stats.set(Gauge::heap_tracker_count, 102);
    stats.set(Gauge::heap_tracker_failed_drops, 104);
    stats.set(Gauge::sampling_interval_us, 1);
    stats.set(Gauge::sampling_interval_us, 100);
    stats.set(Gauge::string_table_count, 101);
    stats.set(Gauge::thread_count, 108);
    stats.set_asyncio_task_count(8);
    stats.set(Flag::asyncio_initialized, true);
    stats.set(Flag::asyncio_initialized, false);
    stats.set(Flag::asyncio_runtime_offsets_discovered, true);
    stats.set(Flag::fast_copy_memory_capable, true);
    stats.set(Flag::fast_copy_memory_desired, true);
    stats.set(Flag::fast_copy_memory_enabled, true);
    stats.set(Flag::fast_copy_memory_syscall_fallback, false);
    stats.set(Flag::fast_copy_memory_user_disabled, false);
    stats.set_asyncio_loop_tracked(true);

    const std::map<std::string, std::string> expected = {
        { "asyncio_task_unwind_failed_count", "19" },
        { "copy_memory_error_count", "13" },
        { "intern_failed_count", "17" },
        { "interpreter_walk_cycle_count", "14" },
        { "interpreter_walk_limit_count", "16" },
        { "interpreter_walk_uninitialised_count", "15" },
        { "sample_add_failed_count", "20" },
        { "sample_capture_cpu_time_us", "18" },
        { "sample_count", "11" },
        { "sampling_event_count", "12" },
        { "task_cap_skipped_count", "21" },
        { "thread_cap_skipped_count", "22" },
        { "thread_sample_failed_count", "23" },
        { "serialize_failed_count", "7" },
        { "asyncio_interpreter_tasks_head_offset", "105" },
        { "asyncio_thread_tasks_head_offset", "106" },
        { "greenlet_count", "107" },
        { "heap_tracker_cap_drops", "103" },
        { "heap_tracker_count", "102" },
        { "heap_tracker_failed_drops", "104" },
        { "sampling_interval_us", "100" },
        { "string_table_count", "101" },
        { "thread_count", "108" },
        { "asyncio_task_count", "8" },
        { "asyncio_initialized", "false" },
        { "asyncio_runtime_offsets_discovered", "true" },
        { "fast_copy_memory_capable", "true" },
        { "fast_copy_memory_desired", "true" },
        { "fast_copy_memory_enabled", "true" },
        { "fast_copy_memory_syscall_fallback", "false" },
        { "fast_copy_memory_user_disabled", "false" },
        { "asyncio_loop_tracked", "true" },
        { "memalloc_walk_ns", "0" },
        { "frame_truncation", "{}" },
    };
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()), expected);
}

TEST_F(ProfilerStatsTest, ResetStateMatchesFreshStatsExceptFastCopyFlags)
{
    Datadog::ProfilerStats stats;
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()), fresh_fields_plus_fast_copy_flags());
    set_every_stat(stats);
    const auto before_reset = parse_fields(stats.get_internal_metadata_json());
    stats.reset_state();
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()), fresh_fields_plus_fast_copy_flags(before_reset));
}

// UploaderBuilder::build hands the fresh stats object the process-wide flags of the one it swapped out.
TEST_F(ProfilerStatsTest, CopyFastCopyMetadataCarriesOnlyFastCopyFlags)
{
    Datadog::ProfilerStats previous;
    set_every_stat(previous);
    Datadog::ProfilerStats next;
    next.copy_fast_copy_metadata_from(previous);
    EXPECT_EQ(parse_fields(next.get_internal_metadata_json()),
              fresh_fields_plus_fast_copy_flags(parse_fields(previous.get_internal_metadata_json())));
}

TEST_F(ProfilerStatsTest, AsyncioTaskCountKeepsPeakAndLoopTrackedStaysTrue)
{
    Datadog::ProfilerStats stats;
    stats.set_asyncio_task_count(5);
    stats.set_asyncio_task_count(3);
    stats.set_asyncio_loop_tracked(false);
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()).at("asyncio_loop_tracked"), "false");
    stats.set_asyncio_loop_tracked(true);
    stats.set_asyncio_loop_tracked(false);

    const auto fields = parse_fields(stats.get_internal_metadata_json());
    EXPECT_EQ(fields.at("asyncio_task_count"), "5");
    EXPECT_EQ(fields.at("asyncio_loop_tracked"), "true");
}

// UploaderBuilder::build collects the pending counts onto the stats object it swapped out, and
// reset_state() discards them with the profile.
TEST_F(ProfilerStatsTest, CollectPendingTakesCountsSinceLastCollectOrReset)
{
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count, 2);
    Datadog::ProfilerStats first;
    first.collect_pending();
    EXPECT_EQ(first.get(Counter::intern_failed_count), 3u);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count, 2);
    Datadog::ProfilerStats second;
    second.collect_pending();
    EXPECT_EQ(second.get(Counter::intern_failed_count), 2u);
    EXPECT_EQ(first.get(Counter::intern_failed_count), 3u);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats().reset_state();
    Datadog::ProfilerStats third;
    third.collect_pending();
    EXPECT_EQ(third.get(Counter::intern_failed_count), 0u);
}

// UploaderBuilder::build counts a failed serialize in the stats of the next profile. Discarding that
// profile (reset_state) must keep the count, so that the next profile that serializes reports it.
TEST_F(ProfilerStatsTest, SerializeFailedCountSurvivesResetUntilReported)
{
    Datadog::ProfilerStats stats;
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()).at("serialize_failed_count"), "0");

    stats.add_serialize_failed_count(2);
    stats.reset_state();
    EXPECT_EQ(stats.get_serialize_failed_count(), 2u);
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()).at("serialize_failed_count"), "2");

    stats.clear_serialize_failed_count();
    EXPECT_EQ(stats.get_serialize_failed_count(), 0u);
}
