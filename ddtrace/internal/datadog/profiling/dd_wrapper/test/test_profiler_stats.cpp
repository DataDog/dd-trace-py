#include "profiler_stats.hpp"

#include <gtest/gtest.h>

#include <map>
#include <string>

using Counter = Datadog::ProfilerStats::Counter;
using Flag = Datadog::ProfilerStats::Flag;
using Gauge = Datadog::ProfilerStats::Gauge;

namespace {

std::string
intern_failed_field(size_t count)
{
    return "\"intern_failed_count\": " + std::to_string(count) + ",";
}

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

bool
survives_reset(Flag flag)
{
    return Datadog::ProfilerStats::flag_info[static_cast<size_t>(flag)].survives_reset;
}

void
set_every_stat(Datadog::ProfilerStats& stats)
{
    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        stats.add(static_cast<Counter>(i));
        stats.add(static_cast<Counter>(i), 10 + i);
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        stats.set(static_cast<Gauge>(i), 1);
        stats.set(static_cast<Gauge>(i), 100 + i);
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        stats.set(static_cast<Flag>(i), i % 2 == 1);
        stats.set(static_cast<Flag>(i), i % 2 == 0);
    }
    stats.add_serialize_failed_count(7);
    stats.set_asyncio_task_count(8);
    stats.set_asyncio_loop_tracked(true);
}

} // namespace

TEST(ProfilerStatsTest, DefaultJsonHasEveryCounterAndNoUnsetValue)
{
    Datadog::ProfilerStats stats;
    const auto fields = parse_fields(stats.get_internal_metadata_json());

    for (const auto& info : Datadog::ProfilerStats::counter_info) {
        const std::string name(info.name);
        ASSERT_EQ(fields.count(name), 1u) << name;
        EXPECT_EQ(fields.at(name), "0") << name;
    }
    EXPECT_EQ(fields.at("serialize_failed_count"), "0");
    for (const auto& info : Datadog::ProfilerStats::gauge_info) {
        const std::string name(info.name);
        EXPECT_EQ(fields.count(name), 0u) << name;
    }
    for (const auto& info : Datadog::ProfilerStats::flag_info) {
        const std::string name(info.name);
        EXPECT_EQ(fields.count(name), 0u) << name;
    }
    EXPECT_EQ(fields.size(), Datadog::ProfilerStats::counter_info.size() + 1);
}

TEST(ProfilerStatsTest, AddAndSetShowInJson)
{
    Datadog::ProfilerStats stats;
    set_every_stat(stats);
    const auto fields = parse_fields(stats.get_internal_metadata_json());

    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::counter_info[i].name);
        EXPECT_EQ(stats.get(static_cast<Counter>(i)), 11 + i) << name;
        EXPECT_EQ(fields.at(name), std::to_string(11 + i)) << name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::gauge_info[i].name);
        EXPECT_EQ(stats.get(static_cast<Gauge>(i)), 100 + i) << name;
        EXPECT_EQ(fields.at(name), std::to_string(100 + i)) << name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::flag_info[i].name);
        EXPECT_EQ(stats.get(static_cast<Flag>(i)), i % 2 == 0) << name;
        EXPECT_EQ(fields.at(name), i % 2 == 0 ? "true" : "false") << name;
    }
}

TEST(ProfilerStatsTest, ResetStateZeroesCountersAndUnsetsProfileValues)
{
    Datadog::ProfilerStats stats;
    set_every_stat(stats);
    stats.reset_state();
    const auto fields = parse_fields(stats.get_internal_metadata_json());

    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::counter_info[i].name);
        EXPECT_EQ(stats.get(static_cast<Counter>(i)), 0u) << name;
        EXPECT_EQ(fields.at(name), "0") << name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::gauge_info[i].name);
        EXPECT_FALSE(stats.get(static_cast<Gauge>(i)).has_value()) << name;
        EXPECT_EQ(fields.count(name), 0u) << name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        const auto flag = static_cast<Flag>(i);
        const std::string name(Datadog::ProfilerStats::flag_info[i].name);
        if (Datadog::ProfilerStats::flag_info[i].survives_reset) {
            EXPECT_EQ(stats.get(flag), i % 2 == 0) << name;
            EXPECT_EQ(fields.count(name), 1u) << name;
        } else {
            EXPECT_FALSE(stats.get(flag).has_value()) << name;
            EXPECT_EQ(fields.count(name), 0u) << name;
        }
    }
    EXPECT_FALSE(stats.get_asyncio_task_count().has_value());
    EXPECT_EQ(fields.count("asyncio_task_count"), 0u);
    EXPECT_EQ(fields.count("asyncio_loop_tracked"), 0u);
    EXPECT_EQ(stats.get_serialize_failed_count(), 7u);
}

TEST(ProfilerStatsTest, ResetStateKeepsOnlyFastCopyFlags)
{
    EXPECT_TRUE(survives_reset(Flag::fast_copy_memory_enabled));
    EXPECT_TRUE(survives_reset(Flag::fast_copy_memory_user_disabled));
    EXPECT_TRUE(survives_reset(Flag::fast_copy_memory_capable));
    EXPECT_TRUE(survives_reset(Flag::fast_copy_memory_syscall_fallback));
    EXPECT_TRUE(survives_reset(Flag::fast_copy_memory_desired));
    EXPECT_FALSE(survives_reset(Flag::asyncio_initialized));
    EXPECT_FALSE(survives_reset(Flag::asyncio_runtime_offsets_discovered));
}

// UploaderBuilder::build hands the fresh stats object the process-wide flags of the one it swapped out.
TEST(ProfilerStatsTest, CopyFastCopyMetadataCarriesOnlyFastCopyFlags)
{
    Datadog::ProfilerStats previous;
    set_every_stat(previous);
    Datadog::ProfilerStats next;
    next.copy_fast_copy_metadata_from(previous);

    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        const auto flag = static_cast<Flag>(i);
        if (Datadog::ProfilerStats::flag_info[i].survives_reset) {
            EXPECT_EQ(next.get(flag), previous.get(flag)) << Datadog::ProfilerStats::flag_info[i].name;
        } else {
            EXPECT_FALSE(next.get(flag).has_value()) << Datadog::ProfilerStats::flag_info[i].name;
        }
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        EXPECT_EQ(next.get(static_cast<Counter>(i)), 0u) << Datadog::ProfilerStats::counter_info[i].name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        EXPECT_FALSE(next.get(static_cast<Gauge>(i)).has_value()) << Datadog::ProfilerStats::gauge_info[i].name;
    }
}

TEST(ProfilerStatsTest, AsyncioTaskCountKeepsPeakAndLoopTrackedStaysTrue)
{
    Datadog::ProfilerStats stats;
    stats.set_asyncio_task_count(5);
    stats.set_asyncio_task_count(3);
    EXPECT_EQ(stats.get_asyncio_task_count(), 5u);
    stats.set_asyncio_loop_tracked(false);
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()).at("asyncio_loop_tracked"), "false");
    stats.set_asyncio_loop_tracked(true);
    stats.set_asyncio_loop_tracked(false);

    const auto fields = parse_fields(stats.get_internal_metadata_json());
    EXPECT_EQ(fields.at("asyncio_task_count"), "5");
    EXPECT_EQ(fields.at("asyncio_loop_tracked"), "true");
}

// Pins every key the backend receives, spelled out, so renaming an enum value or a metadata table entry
// fails here.
TEST(ProfilerStatsTest, InternalMetadataJsonGolden)
{
    Datadog::ProfilerStats stats;
    set_every_stat(stats);

    const std::map<std::string, std::string> expected = {
        { "sample_count", "11" },
        { "sampling_event_count", "12" },
        { "copy_memory_error_count", "13" },
        { "interpreter_walk_cycle_count", "14" },
        { "interpreter_walk_uninitialised_count", "15" },
        { "interpreter_walk_limit_count", "16" },
        { "intern_failed_count", "17" },
        { "sample_capture_cpu_time_us", "18" },
        { "serialize_failed_count", "7" },
        { "sampling_interval_us", "100" },
        { "string_table_count", "101" },
        { "heap_tracker_count", "102" },
        { "heap_tracker_cap_drops", "103" },
        { "heap_tracker_failed_drops", "104" },
        { "asyncio_interpreter_tasks_head_offset", "105" },
        { "asyncio_thread_tasks_head_offset", "106" },
        { "greenlet_count", "107" },
        { "asyncio_task_count", "8" },
        { "fast_copy_memory_enabled", "true" },
        { "fast_copy_memory_user_disabled", "false" },
        { "fast_copy_memory_capable", "true" },
        { "fast_copy_memory_syscall_fallback", "false" },
        { "fast_copy_memory_desired", "true" },
        { "asyncio_initialized", "false" },
        { "asyncio_runtime_offsets_discovered", "true" },
        { "asyncio_loop_tracked", "true" },
    };
    EXPECT_EQ(parse_fields(stats.get_internal_metadata_json()), expected);
}

// UploaderBuilder::build swaps the stats, then adds the pending count onto the
// object it swapped out. Rendering metadata later must not move skips that
// happened after that snapshot onto this profile, or onto the next one.
TEST(ProfilerStatsTest, SnapshotKeepsInternFailedCount)
{
    Datadog::ProfilerStats discard;
    discard.reset_state();

    Datadog::ProfilerStats::incr_intern_failed_count();
    Datadog::ProfilerStats::incr_intern_failed_count();
    Datadog::ProfilerStats::incr_intern_failed_count();

    Datadog::ProfilerStats snapshot;
    snapshot.add_pending_intern_failed_count();

    Datadog::ProfilerStats::incr_intern_failed_count();
    Datadog::ProfilerStats::incr_intern_failed_count();

    const std::string metadata = snapshot.get_internal_metadata_json();
    EXPECT_NE(metadata.find(intern_failed_field(3)), std::string::npos) << metadata;
    EXPECT_EQ(snapshot.get(Counter::intern_failed_count), 3u);

    const std::string rendered_again = snapshot.get_internal_metadata_json();
    EXPECT_NE(rendered_again.find(intern_failed_field(3)), std::string::npos) << rendered_again;
    EXPECT_EQ(snapshot.get(Counter::intern_failed_count), 3u);

    Datadog::ProfilerStats next_profile;
    const std::string next_before_snapshot = next_profile.get_internal_metadata_json();
    EXPECT_NE(next_before_snapshot.find(intern_failed_field(0)), std::string::npos) << next_before_snapshot;
    EXPECT_EQ(next_profile.get(Counter::intern_failed_count), 0u);

    next_profile.add_pending_intern_failed_count();
    const std::string next_metadata = next_profile.get_internal_metadata_json();
    EXPECT_NE(next_metadata.find(intern_failed_field(2)), std::string::npos) << next_metadata;
    EXPECT_EQ(snapshot.get(Counter::intern_failed_count), 3u);
    EXPECT_EQ(next_profile.get(Counter::intern_failed_count), 2u);
}

// reset_state() discards skips counted since the last snapshot along with the profile.
TEST(ProfilerStatsTest, ResetStateDropsPendingInternFailedCount)
{
    Datadog::ProfilerStats stats;
    Datadog::ProfilerStats::incr_intern_failed_count();
    stats.reset_state();
    stats.add_pending_intern_failed_count();
    EXPECT_EQ(stats.get(Counter::intern_failed_count), 0u);
}

// UploaderBuilder::build counts a failed serialize in the stats of the next profile. Discarding that
// profile (reset_state) must keep the count, so that the next profile that serializes reports it.
TEST(ProfilerStatsTest, SerializeFailedCountSurvivesResetUntilReported)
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
