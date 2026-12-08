#include "profiler_stats.hpp"

#include <gtest/gtest.h>

#include <string>

namespace {

std::string
intern_failed_field(size_t count)
{
    return "\"intern_failed_count\": " + std::to_string(count) + ",";
}

} // namespace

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
    EXPECT_EQ(snapshot.get_intern_failed_count(), 3u);

    const std::string rendered_again = snapshot.get_internal_metadata_json();
    EXPECT_NE(rendered_again.find(intern_failed_field(3)), std::string::npos) << rendered_again;
    EXPECT_EQ(snapshot.get_intern_failed_count(), 3u);

    Datadog::ProfilerStats next_profile;
    const std::string next_before_snapshot = next_profile.get_internal_metadata_json();
    EXPECT_NE(next_before_snapshot.find(intern_failed_field(0)), std::string::npos) << next_before_snapshot;
    EXPECT_EQ(next_profile.get_intern_failed_count(), 0u);

    next_profile.add_pending_intern_failed_count();
    const std::string next_metadata = next_profile.get_internal_metadata_json();
    EXPECT_NE(next_metadata.find(intern_failed_field(2)), std::string::npos) << next_metadata;
    EXPECT_EQ(snapshot.get_intern_failed_count(), 3u);
    EXPECT_EQ(next_profile.get_intern_failed_count(), 2u);
}

TEST(ProfilerStatsTest, InterpreterWalkCountsAccumulateAndReset)
{
    Datadog::ProfilerStats stats;
    const std::string empty_metadata = stats.get_internal_metadata_json();
    EXPECT_NE(empty_metadata.find("\"interpreter_walk_cycle_count\": 0,"), std::string::npos) << empty_metadata;
    EXPECT_NE(empty_metadata.find("\"interpreter_walk_uninitialised_count\": 0,"), std::string::npos) << empty_metadata;
    EXPECT_NE(empty_metadata.find("\"interpreter_walk_limit_count\": 0,"), std::string::npos) << empty_metadata;

    stats.add_interpreter_walk_cycle_count(1);
    stats.add_interpreter_walk_cycle_count(2);
    stats.add_interpreter_walk_uninitialised_count(4);
    stats.add_interpreter_walk_limit_count(5);
    EXPECT_EQ(stats.get_interpreter_walk_cycle_count(), 3u);
    EXPECT_EQ(stats.get_interpreter_walk_uninitialised_count(), 4u);
    EXPECT_EQ(stats.get_interpreter_walk_limit_count(), 5u);

    const std::string metadata = stats.get_internal_metadata_json();
    EXPECT_NE(metadata.find("\"interpreter_walk_cycle_count\": 3,"), std::string::npos) << metadata;
    EXPECT_NE(metadata.find("\"interpreter_walk_uninitialised_count\": 4,"), std::string::npos) << metadata;
    EXPECT_NE(metadata.find("\"interpreter_walk_limit_count\": 5,"), std::string::npos) << metadata;

    stats.reset_state();
    EXPECT_EQ(stats.get_interpreter_walk_cycle_count(), 0u);
    EXPECT_EQ(stats.get_interpreter_walk_uninitialised_count(), 0u);
    EXPECT_EQ(stats.get_interpreter_walk_limit_count(), 0u);
    const std::string reset_metadata = stats.get_internal_metadata_json();
    EXPECT_NE(reset_metadata.find("\"interpreter_walk_cycle_count\": 0,"), std::string::npos) << reset_metadata;
    EXPECT_NE(reset_metadata.find("\"interpreter_walk_uninitialised_count\": 0,"), std::string::npos) << reset_metadata;
    EXPECT_NE(reset_metadata.find("\"interpreter_walk_limit_count\": 0,"), std::string::npos) << reset_metadata;
}

// UploaderBuilder::build counts a failed serialize in the stats of the next profile. Discarding that
// profile (reset_state) must keep the count, so that the next profile that serializes reports it.
TEST(ProfilerStatsTest, SerializeFailedCountSurvivesResetUntilReported)
{
    Datadog::ProfilerStats stats;
    EXPECT_NE(stats.get_internal_metadata_json().find("\"serialize_failed_count\": 0,"), std::string::npos);

    stats.add_serialize_failed_count(2);
    stats.reset_state();
    EXPECT_EQ(stats.get_serialize_failed_count(), 2u);
    const std::string metadata = stats.get_internal_metadata_json();
    EXPECT_NE(metadata.find("\"serialize_failed_count\": 2,"), std::string::npos) << metadata;

    stats.clear_serialize_failed_count();
    EXPECT_EQ(stats.get_serialize_failed_count(), 0u);
}
