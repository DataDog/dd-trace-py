#include "leaf_frame_classifier.hpp"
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

TEST(LeafFrameClassifierTest, ClassifiesSdkAndNonSdkFilenames)
{
    using Datadog::classify_leaf_filename;
    using Datadog::LeafFrameCategory;

    // SDK Profiling
    EXPECT_EQ(classify_leaf_filename("/usr/lib/python3.12/site-packages/ddtrace/profiling/collector/stack.py"),
              LeafFrameCategory::SdkProfiling);
    EXPECT_EQ(classify_leaf_filename(
                "/usr/lib/python3.12/site-packages/ddtrace/internal/datadog/profiling/ddup/_ddup.pyx"),
              LeafFrameCategory::SdkProfiling);
    EXPECT_EQ(classify_leaf_filename("/app/ddtrace/internal/profiling/stack_v2.py"), LeafFrameCategory::SdkProfiling);
    EXPECT_EQ(classify_leaf_filename("ddtrace/profiling/profiler.py"), LeafFrameCategory::SdkProfiling);
    EXPECT_EQ(classify_leaf_filename("/opt/echion/core.py"), LeafFrameCategory::SdkProfiling);
    EXPECT_EQ(classify_leaf_filename("echion/sampler.cc"), LeafFrameCategory::SdkProfiling);

    // SDK Tracing
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/_trace/tracer.py"),
              LeafFrameCategory::SdkTracing);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/trace/__init__.py"),
              LeafFrameCategory::SdkTracing);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/contrib/internal/flask/patch.py"),
              LeafFrameCategory::SdkTracing);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/internal/writer/writer.py"),
              LeafFrameCategory::SdkTracing);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/internal/telemetry/writer.py"),
              LeafFrameCategory::SdkTracing);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/propagation/http.py"),
              LeafFrameCategory::SdkTracing);

    // SDK AppSec
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/appsec/_asm_request_context.py"),
              LeafFrameCategory::SdkAppSec);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/iast/_taint_tracking.py"),
              LeafFrameCategory::SdkAppSec);

    // SDK Other
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/__init__.py"),
              LeafFrameCategory::SdkOther);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/internal/core/event_hub.py"),
              LeafFrameCategory::SdkOther);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/ddtrace/llmobs/_llmobs.py"),
              LeafFrameCategory::SdkOther);

    // Non-SDK (app, stdlib, third-party, synthetic, path-boundary false-positive guards)
    EXPECT_EQ(classify_leaf_filename("/app/src/handlers/checkout.py"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("/usr/lib/python3.12/json/decoder.py"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("/venv/lib/python3.12/site-packages/flask/app.py"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("<native>"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("<runtime>"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("<unknown>"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename(""), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("/home/my_ddtrace/profiling/foo.py"), LeafFrameCategory::NonSdk);
    EXPECT_EQ(classify_leaf_filename("/home/myechion/bar.py"), LeafFrameCategory::NonSdk);

    // Decoy prefix followed by real ddtrace/
    EXPECT_EQ(classify_leaf_filename("/home/my_ddtrace/venv/lib/python3.12/site-packages/ddtrace/profiling/stack.py"),
              LeafFrameCategory::SdkProfiling);
}

TEST(ProfilerStatsTest, LeafAttributionCountersAndJsonSerialization)
{
    using Datadog::LeafFrameCategory;

    Datadog::ProfilerStats stats;
    // With zero classified samples, percentage fields must not be emitted.
    const std::string empty_json = stats.get_internal_metadata_json();
    EXPECT_NE(empty_json.find("\"total_classified_samples\": 0,"), std::string::npos) << empty_json;
    EXPECT_EQ(empty_json.find("profiler_sample_pct"), std::string::npos) << empty_json;
    EXPECT_EQ(empty_json.find("profiler_cpu_pct"), std::string::npos) << empty_json;

    // Unclassified is ignored.
    stats.record_leaf_sample(LeafFrameCategory::Unclassified, 1000);
    EXPECT_EQ(stats.get_total_classified_samples(), 0u);

    // Record 100 samples: 2 profiling (4ms CPU), 5 tracing (10ms CPU), 1 appsec (2ms CPU),
    // 2 other SDK (4ms CPU), 90 non-SDK (180ms CPU) => total 200ms CPU.
    for (int i = 0; i < 2; ++i) {
        stats.record_leaf_sample(LeafFrameCategory::SdkProfiling, 2'000'000);
    }
    for (int i = 0; i < 5; ++i) {
        stats.record_leaf_sample(LeafFrameCategory::SdkTracing, 2'000'000);
    }
    stats.record_leaf_sample(LeafFrameCategory::SdkAppSec, 2'000'000);
    for (int i = 0; i < 2; ++i) {
        stats.record_leaf_sample(LeafFrameCategory::SdkOther, 2'000'000);
    }
    for (int i = 0; i < 90; ++i) {
        stats.record_leaf_sample(LeafFrameCategory::NonSdk, 2'000'000);
    }

    EXPECT_EQ(stats.get_sdk_profiling_samples(), 2u);
    EXPECT_EQ(stats.get_sdk_tracing_samples(), 5u);
    EXPECT_EQ(stats.get_sdk_appsec_samples(), 1u);
    EXPECT_EQ(stats.get_sdk_other_samples(), 2u);
    EXPECT_EQ(stats.get_total_classified_samples(), 100u);

    EXPECT_EQ(stats.get_sdk_profiling_cpu_time_ns(), 4'000'000u);
    EXPECT_EQ(stats.get_sdk_tracing_cpu_time_ns(), 10'000'000u);
    EXPECT_EQ(stats.get_sdk_appsec_cpu_time_ns(), 2'000'000u);
    EXPECT_EQ(stats.get_sdk_other_cpu_time_ns(), 4'000'000u);
    EXPECT_EQ(stats.get_total_classified_cpu_time_ns(), 200'000'000u);

    const std::string json = stats.get_internal_metadata_json();
    EXPECT_NE(json.find("\"sdk_profiling_samples\": 2,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"sdk_tracing_samples\": 5,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"sdk_appsec_samples\": 1,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"sdk_other_samples\": 2,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"total_classified_samples\": 100,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"sdk_profiling_cpu_time_ns\": 4000000,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"total_classified_cpu_time_ns\": 200000000,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"profiler_sample_pct\": 2.0000,"), std::string::npos) << json;
    EXPECT_NE(json.find("\"profiler_cpu_pct\": 2.0000,"), std::string::npos) << json;

    // reset_state clears all attribution counters.
    stats.reset_state();
    EXPECT_EQ(stats.get_sdk_profiling_samples(), 0u);
    EXPECT_EQ(stats.get_sdk_tracing_samples(), 0u);
    EXPECT_EQ(stats.get_sdk_appsec_samples(), 0u);
    EXPECT_EQ(stats.get_sdk_other_samples(), 0u);
    EXPECT_EQ(stats.get_total_classified_samples(), 0u);
    EXPECT_EQ(stats.get_total_classified_cpu_time_ns(), 0u);
}
