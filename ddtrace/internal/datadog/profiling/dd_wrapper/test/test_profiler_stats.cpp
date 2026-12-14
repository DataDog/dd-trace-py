#include "native_call_tracker.hpp"
#include "profiler_stats.hpp"

#include <gtest/gtest.h>

#include <map>
#include <string>
#include <utility>

using Counter = Datadog::ProfilerStats::Counter;
using Flag = Datadog::ProfilerStats::Flag;
using Gauge = Datadog::ProfilerStats::Gauge;
using ProcessCounter = Datadog::ProcessStats::Counter;
using ProcessFlag = Datadog::ProcessStats::Flag;
using ProcessValue = Datadog::ProcessStats::Value;

namespace {

// Splits the flat {"key": value,...} object written by internal_metadata_json into key -> raw value.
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

// The fields of fresh ProfilerStats and ProcessStats: every counter at 0, nothing else set.
std::map<std::string, std::string>
fresh_fields()
{
    std::map<std::string, std::string> fields = {
        { "memalloc_walk_ns", "0" },
        { "frame_truncation", "{}" },
    };
    for (const auto& info : Datadog::ProfilerStats::counter_info) {
        fields[std::string(info.name)] = "0";
    }
    for (const auto& info : Datadog::ProcessStats::counter_info) {
        fields[std::string(info.name)] = "0";
    }
    return fields;
}

// Takes the stats of a profile that serialized the way UploaderBuilder::build does: collects the pending
// counts and moves the stats out, leaving fresh stats, then builds the JSON with the ProcessStats counts it takes.
std::string
take_json(Datadog::ProfilerStats& stats, Datadog::ProcessStats& process_stats)
{
    stats.collect_pending();
    const Datadog::ProfilerStats taken = std::exchange(stats, Datadog::ProfilerStats{});
    return taken.internal_metadata_json(process_stats, process_stats.take_counters());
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
    Datadog::ProcessStats process_stats;
    stats.add(Counter::copy_memory_error_count, 13);
    stats.add(Counter::intern_failed_count, 17);
    stats.add(Counter::interpreter_walk_cycle_count, 14);
    stats.add(Counter::interpreter_walk_limit_count, 16);
    stats.add(Counter::interpreter_walk_uninitialised_count, 15);
    stats.add(Counter::sample_capture_cpu_time_us, 18);
    stats.add(Counter::sample_count);
    stats.add(Counter::sample_count, 10);
    stats.add(Counter::sampling_event_count, 12);
    process_stats.add(ProcessCounter::sampler_stop_timeout_count);
    process_stats.add(ProcessCounter::sampler_stop_timeout_count, 2);
    process_stats.add(ProcessCounter::serialize_failed_count, 7);
    stats.set(Gauge::asyncio_interpreter_tasks_head_offset, 105);
    stats.set(Gauge::asyncio_thread_tasks_head_offset, 106);
    stats.set(Gauge::greenlet_count, 107);
    stats.set(Gauge::heap_tracker_cap_drops, 103);
    stats.set(Gauge::heap_tracker_count, 102);
    stats.set(Gauge::heap_tracker_failed_drops, 104);
    stats.set(Gauge::string_table_count, 101);
    process_stats.set(ProcessValue::sampling_interval_us, 1);
    process_stats.set(ProcessValue::sampling_interval_us, 100);
    stats.set_asyncio_task_count(8);
    stats.set(Flag::asyncio_initialized, true);
    stats.set(Flag::asyncio_initialized, false);
    stats.set(Flag::asyncio_runtime_offsets_discovered, true);
    process_stats.set(ProcessFlag::fast_copy_memory_capable, true);
    process_stats.set(ProcessFlag::fast_copy_memory_desired, true);
    process_stats.set(ProcessFlag::fast_copy_memory_enabled, true);
    process_stats.set(ProcessFlag::fast_copy_memory_syscall_fallback, false);
    process_stats.set(ProcessFlag::fast_copy_memory_user_disabled, false);
    process_stats.set(ProcessFlag::native_call_registry_full, true);
    process_stats.set(ProcessFlag::stack_sampler_stopped, false);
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
        { "sampler_stop_timeout_count", "3" },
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
        { "native_call_registry_full", "true" },
        { "stack_sampler_stopped", "false" },
        { "asyncio_loop_tracked", "true" },
        { "memalloc_walk_ns", "0" },
        { "frame_truncation", "{}" },
    };
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)), expected);
}

TEST_F(ProfilerStatsTest, ResetStateAndTakeLeaveFreshStats)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats stats;
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)), fresh_fields());
    set_every_stat(stats);
    stats.reset_state();
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)), fresh_fields());
    set_every_stat(stats);
    (void)take_json(stats, process_stats);
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)), fresh_fields());
}

TEST_F(ProfilerStatsTest, ProcessStatsSurviveTakeAndReset)
{
    Datadog::ProcessStats process_stats;
    process_stats.set(ProcessValue::sampling_interval_us, 100);
    process_stats.set(ProcessFlag::fast_copy_memory_enabled, true);
    Datadog::ProfilerStats stats;
    (void)take_json(stats, process_stats);
    stats.reset_state();

    const auto fields = parse_fields(take_json(stats, process_stats));
    EXPECT_EQ(fields.at("sampling_interval_us"), "100");
    EXPECT_EQ(fields.at("fast_copy_memory_enabled"), "true");

    // 0 means unset: Sampler::set_interval never stores it.
    process_stats.set(ProcessValue::sampling_interval_us, 0);
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)).count("sampling_interval_us"), 0u);
}

TEST_F(ProfilerStatsTest, AsyncioTaskCountKeepsPeakAndLoopTrackedStaysTrue)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats stats;
    stats.set_asyncio_loop_tracked(false);
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)).at("asyncio_loop_tracked"), "false");
    stats.set_asyncio_task_count(5);
    stats.set_asyncio_task_count(3);
    stats.set_asyncio_loop_tracked(true);
    stats.set_asyncio_loop_tracked(false);

    const auto fields = parse_fields(take_json(stats, process_stats));
    EXPECT_EQ(fields.at("asyncio_task_count"), "5");
    EXPECT_EQ(fields.at("asyncio_loop_tracked"), "true");
}

// UploaderBuilder::build collects the pending counts onto the stats it moves out, and reset_state()
// discards them with the profile.
TEST_F(ProfilerStatsTest, CollectPendingTakesCountsSinceLastCollectOrReset)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count, 2);
    Datadog::ProfilerStats first;
    first.collect_pending();
    EXPECT_EQ(first.get(Counter::intern_failed_count), 3u);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count, 2);
    Datadog::ProfilerStats second;
    EXPECT_EQ(parse_fields(take_json(second, process_stats)).at("intern_failed_count"), "2");
    EXPECT_EQ(first.get(Counter::intern_failed_count), 3u);
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    Datadog::ProfilerStats().reset_state();
    Datadog::ProfilerStats third;
    third.collect_pending();
    EXPECT_EQ(third.get(Counter::intern_failed_count), 0u);
}

// UploaderBuilder::build collects the pending counts and moves the stats out under the profile lock, then
// builds the JSON outside it. A lock-free count added after the move-out lands in the next profile.
TEST_F(ProfilerStatsTest, LockFreeCountAddedAfterMoveOutLandsInNextProfile)
{
    Datadog::ProcessStats process_stats;
    Datadog::ProfilerStats stats;
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count);
    stats.collect_pending();
    const Datadog::ProfilerStats taken = std::exchange(stats, Datadog::ProfilerStats{});
    Datadog::ProfilerStats::add_lock_free(Counter::intern_failed_count, 2);
    EXPECT_EQ(parse_fields(taken.internal_metadata_json(process_stats, std::nullopt)).at("intern_failed_count"), "1");
    EXPECT_EQ(parse_fields(take_json(stats, process_stats)).at("intern_failed_count"), "2");
}

// UploaderBuilder::build counts a failed serialize and discards that profile's stats; Sampler::stop() counts a
// timeout. The next profile that serializes reports each count once; a forked child does not report the parent's.
TEST_F(ProfilerStatsTest, ProcessCountersReportedOnceByNextProfile)
{
    Datadog::ProcessStats process_stats;
    process_stats.set(ProcessValue::sampling_interval_us, 10000);
    process_stats.set(ProcessFlag::fast_copy_memory_capable, true);
    Datadog::ProfilerStats stats;
    for (const auto& info : Datadog::ProcessStats::counter_info) {
        process_stats.add(info.id);
        process_stats.add(info.id);
    }
    stats.reset_state();
    const auto fields = parse_fields(take_json(stats, process_stats));
    const auto next_fields = parse_fields(take_json(stats, process_stats));
    for (const auto& info : Datadog::ProcessStats::counter_info) {
        EXPECT_EQ(fields.at(std::string(info.name)), "2") << info.name;
        EXPECT_EQ(next_fields.at(std::string(info.name)), "0") << info.name;
        process_stats.add(info.id);
    }

    process_stats.postfork_child();
    const auto child_fields = parse_fields(take_json(stats, process_stats));
    for (const auto& info : Datadog::ProcessStats::counter_info) {
        EXPECT_EQ(child_fields.at(std::string(info.name)), "0") << info.name;
    }
    EXPECT_EQ(child_fields.at("sampling_interval_us"), "10000");
    EXPECT_EQ(child_fields.at("fast_copy_memory_capable"), "true");
}

// UploaderBuilder::build reads the stats of a profile that failed to serialize, for telemetry, before
// it drops them; the ProcessStats counts stay for the next profile that serializes to report.
TEST_F(ProfilerStatsTest, InternalMetadataJsonTakesNothing)
{
    Datadog::ProcessStats process_stats;
    for (const auto& info : Datadog::ProcessStats::counter_info) {
        process_stats.add(info.id);
    }
    Datadog::ProfilerStats stats;
    stats.add(Counter::sample_count, 3);
    const auto fields = parse_fields(stats.internal_metadata_json(process_stats, std::nullopt));
    EXPECT_EQ(fields.at("sample_count"), "3");
    const auto taken_fields = parse_fields(take_json(stats, process_stats));
    EXPECT_EQ(taken_fields.at("sample_count"), "3");
    for (const auto& info : Datadog::ProcessStats::counter_info) {
        EXPECT_EQ(fields.count(std::string(info.name)), 0u) << info.name;
        EXPECT_EQ(taken_fields.at(std::string(info.name)), "1") << info.name;
    }
}

// A call site past the limit is dropped and sets the flag; reset() empties the registry and clears it.
TEST_F(ProfilerStatsTest, NativeCallRegistryFullFlagSetAtLimitAndClearedByReset)
{
    Datadog::ProcessStats process_stats;
    Datadog::NativeCallRegistry registry(process_stats);
    for (size_t i = 0; i < Datadog::NativeCallRegistry::max_call_sites; ++i) {
        registry.register_call_site(i + 1, 0, 1, "name", "module");
    }
    EXPECT_EQ(process_stats.get(ProcessFlag::native_call_registry_full), std::nullopt);
    registry.register_call_site(Datadog::NativeCallRegistry::max_call_sites + 1, 0, 1, "name", "module");
    EXPECT_EQ(registry.size(), Datadog::NativeCallRegistry::max_call_sites);
    EXPECT_EQ(process_stats.get(ProcessFlag::native_call_registry_full), true);
    registry.reset();
    EXPECT_EQ(process_stats.get(ProcessFlag::native_call_registry_full), false);
}
