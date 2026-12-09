#include "profiler_stats.hpp"

#include <gtest/gtest.h>

#include <map>
#include <string>
#include <thread>
#include <vector>

using Counter = Datadog::ProfilerStats::Counter;
using Flag = Datadog::ProfilerStats::Flag;
using Gauge = Datadog::ProfilerStats::Gauge;
using ProcessFlag = Datadog::ProcessStats::Flag;
using ProcessGauge = Datadog::ProcessStats::Gauge;

namespace {

// Splits the flat {"key": value,...} object written by take_internal_metadata_json into key -> raw value.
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

// The keys of the flat JSON object written by take_internal_metadata_json, in the order written. Its
// values are numbers and booleans, so every quoted string is a key.
std::vector<std::string>
keys_in_order(const std::string& json)
{
    std::vector<std::string> keys;
    size_t start = json.find('"');
    while (start != std::string::npos) {
        const size_t end = json.find('"', start + 1);
        keys.push_back(json.substr(start + 1, end - start - 1));
        start = json.find('"', end + 1);
    }
    return keys;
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
    stats.set_asyncio_task_count(8);
    stats.set_asyncio_loop_tracked(true);
}

} // namespace

TEST(ProfilerStatsTest, DefaultJsonHasEveryCounterAndNoUnsetValue)
{
    Datadog::ProfilerStats stats;
    Datadog::ProcessStats process_stats;
    const auto fields = parse_fields(stats.take_internal_metadata_json(process_stats));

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
    for (const auto& info : Datadog::ProcessStats::gauge_info) {
        const std::string name(info.name);
        EXPECT_EQ(fields.count(name), 0u) << name;
    }
    for (const auto& info : Datadog::ProcessStats::flag_info) {
        const std::string name(info.name);
        EXPECT_EQ(fields.count(name), 0u) << name;
    }
    EXPECT_EQ(fields.size(), Datadog::ProfilerStats::counter_info.size() + 1);
}

TEST(ProfilerStatsTest, AddAndSetShowInJson)
{
    Datadog::ProfilerStats stats;
    Datadog::ProcessStats process_stats;
    set_every_stat(stats);
    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        EXPECT_EQ(stats.get(static_cast<Counter>(i)), 11 + i) << Datadog::ProfilerStats::counter_info[i].name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        EXPECT_EQ(stats.get(static_cast<Gauge>(i)), 100 + i) << Datadog::ProfilerStats::gauge_info[i].name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        EXPECT_EQ(stats.get(static_cast<Flag>(i)), i % 2 == 0) << Datadog::ProfilerStats::flag_info[i].name;
    }

    const auto fields = parse_fields(stats.take_internal_metadata_json(process_stats));
    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::counter_info[i].name);
        EXPECT_EQ(fields.at(name), std::to_string(11 + i)) << name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::gauge_info[i].name);
        EXPECT_EQ(fields.at(name), std::to_string(100 + i)) << name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        const std::string name(Datadog::ProfilerStats::flag_info[i].name);
        EXPECT_EQ(fields.at(name), i % 2 == 0 ? "true" : "false") << name;
    }
}

TEST(ProfilerStatsTest, ResetStateZeroesCountersAndUnsetsProfileValues)
{
    Datadog::ProfilerStats stats;
    Datadog::ProcessStats process_stats;
    set_every_stat(stats);
    stats.reset_state();

    for (size_t i = 0; i < Datadog::ProfilerStats::counter_info.size(); ++i) {
        EXPECT_EQ(stats.get(static_cast<Counter>(i)), 0u) << Datadog::ProfilerStats::counter_info[i].name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::gauge_info.size(); ++i) {
        EXPECT_FALSE(stats.get(static_cast<Gauge>(i)).has_value()) << Datadog::ProfilerStats::gauge_info[i].name;
    }
    for (size_t i = 0; i < Datadog::ProfilerStats::flag_info.size(); ++i) {
        EXPECT_FALSE(stats.get(static_cast<Flag>(i)).has_value()) << Datadog::ProfilerStats::flag_info[i].name;
    }
    EXPECT_FALSE(stats.get_asyncio_task_count().has_value());
    Datadog::ProfilerStats fresh;
    EXPECT_EQ(stats.take_internal_metadata_json(process_stats), fresh.take_internal_metadata_json(process_stats));
}

// UploaderBuilder::build takes the JSON of a profile that serialized, which starts the next profile
// from fresh stats.
TEST(ProfilerStatsTest, TakeInternalMetadataJsonResetsStats)
{
    Datadog::ProfilerStats stats;
    Datadog::ProcessStats process_stats;
    set_every_stat(stats);
    (void)stats.take_internal_metadata_json(process_stats);

    Datadog::ProfilerStats fresh;
    EXPECT_EQ(stats.take_internal_metadata_json(process_stats), fresh.take_internal_metadata_json(process_stats));
}

// The process-wide stats are not part of a profile: taking the JSON of a profile (UploaderBuilder::build)
// or resetting the ProfilerStats (ddup_reset, the child after a fork) leaves them reported.
TEST(ProfilerStatsTest, ProcessStatsSurviveTakeAndReset)
{
    Datadog::ProcessStats process_stats;
    for (size_t i = 0; i < Datadog::ProcessStats::gauge_info.size(); ++i) {
        EXPECT_FALSE(process_stats.get(static_cast<ProcessGauge>(i)).has_value());
        process_stats.set(static_cast<ProcessGauge>(i), 1);
        process_stats.set(static_cast<ProcessGauge>(i), 200 + i);
    }
    for (size_t i = 0; i < Datadog::ProcessStats::flag_info.size(); ++i) {
        EXPECT_FALSE(process_stats.get(static_cast<ProcessFlag>(i)).has_value());
        process_stats.set(static_cast<ProcessFlag>(i), i % 2 == 1);
        process_stats.set(static_cast<ProcessFlag>(i), i % 2 == 0);
    }

    Datadog::ProfilerStats stats;
    set_every_stat(stats);
    const std::string taken = stats.take_internal_metadata_json(process_stats);
    set_every_stat(stats);
    stats.reset_state();
    const std::string after_reset = stats.take_internal_metadata_json(process_stats);

    for (const std::string* json : { &taken, &after_reset }) {
        const auto fields = parse_fields(*json);
        for (size_t i = 0; i < Datadog::ProcessStats::gauge_info.size(); ++i) {
            const std::string name(Datadog::ProcessStats::gauge_info[i].name);
            EXPECT_EQ(process_stats.get(static_cast<ProcessGauge>(i)), 200 + i) << name;
            EXPECT_EQ(fields.at(name), std::to_string(200 + i)) << name;
        }
        for (size_t i = 0; i < Datadog::ProcessStats::flag_info.size(); ++i) {
            const std::string name(Datadog::ProcessStats::flag_info[i].name);
            EXPECT_EQ(process_stats.get(static_cast<ProcessFlag>(i)), i % 2 == 0) << name;
            EXPECT_EQ(fields.at(name), i % 2 == 0 ? "true" : "false") << name;
        }
    }
}

TEST(ProfilerStatsTest, AsyncioTaskCountKeepsPeakAndLoopTrackedStaysTrue)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats untracked;
    untracked.set_asyncio_loop_tracked(false);
    EXPECT_EQ(parse_fields(untracked.take_internal_metadata_json(process_stats)).at("asyncio_loop_tracked"), "false");

    Datadog::ProfilerStats stats;
    stats.set_asyncio_task_count(5);
    stats.set_asyncio_task_count(3);
    EXPECT_EQ(stats.get_asyncio_task_count(), 5u);
    stats.set_asyncio_loop_tracked(false);
    stats.set_asyncio_loop_tracked(true);
    stats.set_asyncio_loop_tracked(false);

    const auto fields = parse_fields(stats.take_internal_metadata_json(process_stats));
    EXPECT_EQ(fields.at("asyncio_task_count"), "5");
    EXPECT_EQ(fields.at("asyncio_loop_tracked"), "true");
}

// Pins every key the backend receives, spelled out, so renaming an enum value or a metadata table entry
// fails here. Each stat is set by name so the expected values do not depend on enum order.
TEST(ProfilerStatsTest, InternalMetadataJsonGolden)
{
    Datadog::ProfilerStats stats;
    Datadog::ProcessStats process_stats;
    stats.add(Counter::copy_memory_error_count, 13);
    stats.add(Counter::intern_failed_count, 17);
    stats.add(Counter::interpreter_walk_cycle_count, 14);
    stats.add(Counter::interpreter_walk_limit_count, 16);
    stats.add(Counter::interpreter_walk_uninitialised_count, 15);
    stats.add(Counter::sample_capture_cpu_time_us, 18);
    stats.add(Counter::sample_count, 11);
    stats.add(Counter::sampling_event_count, 12);
    for (int i = 0; i < 7; ++i) {
        process_stats.record_serialize_failure();
    }
    stats.set(Gauge::asyncio_interpreter_tasks_head_offset, 105);
    stats.set(Gauge::asyncio_thread_tasks_head_offset, 106);
    stats.set(Gauge::greenlet_count, 107);
    stats.set(Gauge::heap_tracker_cap_drops, 103);
    stats.set(Gauge::heap_tracker_count, 102);
    stats.set(Gauge::heap_tracker_failed_drops, 104);
    stats.set(Gauge::string_table_count, 101);
    process_stats.set(ProcessGauge::sampling_interval_us, 100);
    stats.set_asyncio_task_count(8);
    stats.set(Flag::asyncio_initialized, false);
    stats.set(Flag::asyncio_runtime_offsets_discovered, true);
    process_stats.set(ProcessFlag::fast_copy_memory_capable, true);
    process_stats.set(ProcessFlag::fast_copy_memory_desired, true);
    process_stats.set(ProcessFlag::fast_copy_memory_enabled, true);
    process_stats.set(ProcessFlag::fast_copy_memory_syscall_fallback, false);
    process_stats.set(ProcessFlag::fast_copy_memory_user_disabled, false);
    stats.set_asyncio_loop_tracked(true);

    const std::map<std::string, std::string> expected = {
        { "copy_memory_error_count", "13" },
        { "intern_failed_count", "17" },
        { "interpreter_walk_cycle_count", "14" },
        { "interpreter_walk_limit_count", "16" },
        { "interpreter_walk_uninitialised_count", "15" },
        { "sample_capture_cpu_time_us", "18" },
        { "sample_count", "11" },
        { "sampling_event_count", "12" },
        { "serialize_failed_count", "7" },
        { "asyncio_interpreter_tasks_head_offset", "105" },
        { "asyncio_thread_tasks_head_offset", "106" },
        { "greenlet_count", "107" },
        { "heap_tracker_cap_drops", "103" },
        { "heap_tracker_count", "102" },
        { "heap_tracker_failed_drops", "104" },
        { "string_table_count", "101" },
        { "sampling_interval_us", "100" },
        { "asyncio_task_count", "8" },
        { "asyncio_initialized", "false" },
        { "asyncio_runtime_offsets_discovered", "true" },
        { "fast_copy_memory_capable", "true" },
        { "fast_copy_memory_desired", "true" },
        { "fast_copy_memory_enabled", "true" },
        { "fast_copy_memory_syscall_fallback", "false" },
        { "fast_copy_memory_user_disabled", "false" },
        { "asyncio_loop_tracked", "true" },
    };
    const std::string json = stats.take_internal_metadata_json(process_stats);
    EXPECT_EQ(parse_fields(json), expected);

    // Each group is written in table order, which is alphabetical, followed by its named fields. The
    // ProcessStats gauges and flags follow the ProfilerStats gauges and flags.
    const std::vector<std::string> expected_key_order = {
        "copy_memory_error_count",
        "intern_failed_count",
        "interpreter_walk_cycle_count",
        "interpreter_walk_limit_count",
        "interpreter_walk_uninitialised_count",
        "sample_capture_cpu_time_us",
        "sample_count",
        "sampling_event_count",
        "serialize_failed_count",
        "asyncio_interpreter_tasks_head_offset",
        "asyncio_thread_tasks_head_offset",
        "greenlet_count",
        "heap_tracker_cap_drops",
        "heap_tracker_count",
        "heap_tracker_failed_drops",
        "string_table_count",
        "sampling_interval_us",
        "asyncio_task_count",
        "asyncio_initialized",
        "asyncio_runtime_offsets_discovered",
        "fast_copy_memory_capable",
        "fast_copy_memory_desired",
        "fast_copy_memory_enabled",
        "fast_copy_memory_syscall_fallback",
        "fast_copy_memory_user_disabled",
        "asyncio_loop_tracked",
    };
    EXPECT_EQ(keys_in_order(json), expected_key_order);
}

// UploaderBuilder::build takes the JSON once the profile serialized, under the profile lock. It reports
// the skips recorded until then, and leaves later ones for the next profile.
TEST(ProfilerStatsTest, TakeInternalMetadataJsonCollectsPendingInternFailedCount)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats discard;
    discard.reset_state();

    Datadog::ProfilerStats stats;
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    EXPECT_EQ(stats.get(Counter::intern_failed_count), 0u);
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("intern_failed_count"), "3");

    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("intern_failed_count"), "2");
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("intern_failed_count"), "0");
}

// reset_state() discards skips counted since the last take along with the profile.
TEST(ProfilerStatsTest, ResetStateDropsPendingInternFailedCount)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats stats;
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    stats.reset_state();
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("intern_failed_count"), "0");
}

// add_lock_free() runs on threads that do not hold the profile lock.
TEST(ProfilerStatsTest, RecordFromAnotherThread)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats stats;
    stats.reset_state();

    std::thread([] { Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count, 4); }).join();
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("intern_failed_count"), "4");

    std::thread([] { Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count); }).join();
    stats.reset_state();
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("intern_failed_count"), "0");
}

// UploaderBuilder::build records a failed serialize and discards that profile's stats (reset_state). The
// next profile that serializes reports the failures once; a forked child does not report the parent's.
TEST(ProfilerStatsTest, SerializeFailuresReportedOnceByNextProfile)
{
    Datadog::ProcessStats process_stats;
    process_stats.set(ProcessGauge::sampling_interval_us, 10000);
    process_stats.set(ProcessFlag::fast_copy_memory_capable, true);
    Datadog::ProfilerStats stats;

    process_stats.record_serialize_failure();
    stats.reset_state();
    process_stats.record_serialize_failure();
    stats.reset_state();
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("serialize_failed_count"), "2");
    EXPECT_EQ(parse_fields(stats.take_internal_metadata_json(process_stats)).at("serialize_failed_count"), "0");

    process_stats.record_serialize_failure();
    process_stats.postfork_child();
    const auto child_fields = parse_fields(stats.take_internal_metadata_json(process_stats));
    EXPECT_EQ(child_fields.at("serialize_failed_count"), "0");
    EXPECT_EQ(child_fields.at("sampling_interval_us"), "10000");
    EXPECT_EQ(child_fields.at("fast_copy_memory_capable"), "true");
}
