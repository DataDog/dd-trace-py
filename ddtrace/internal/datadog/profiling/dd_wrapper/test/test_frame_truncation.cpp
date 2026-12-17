#include "ddup_interface.hpp"
#include "profiler_state.hpp"
#include "profiler_stats.hpp"
#include "sample.hpp"
#include "sample_manager.hpp"
#include "test_utils.hpp"

#include <gtest/gtest.h>

#include <iostream>
#include <string>

namespace {

constexpr size_t kMaxFrames = 64;
constexpr size_t kDeepStack = 100;

const Datadog::FrameTruncationStats&
collector_stats(const Datadog::FrameStats& stats, Datadog::FrameCollector collector)
{
    return stats.collectors[static_cast<size_t>(collector)];
}

void
push_frames(Datadog::Sample* sample, size_t count)
{
    for (size_t i = 0; i < count; i++) {
        const std::string name = "func_" + std::to_string(i);
        sample->push_frame(name, "file.py", 0, static_cast<int64_t>(i));
    }
}

// Each check prints what went wrong so a failure in the death-test child is readable.
bool
check(bool ok, const char* what)
{
    if (!ok) {
        std::cerr << "check failed: " << what << std::endl;
    }
    return ok;
}

void
records_truncation_for_memory_samples()
{
    configure("my_test_service",
              "my_test_env",
              "0.0.1",
              "https://127.0.0.1:9126",
              "cpython",
              "3.10.6",
              "3.100",
              static_cast<int>(kMaxFrames));

    // A CPU sample is not a memory sample, so it records no truncation stats.
    auto* h = Datadog::SampleManager::start_sample();
    h->push_cputime(1, 1);
    push_frames(h, kDeepStack);
    h->flush_sample();
    Datadog::SampleManager::drop_sample(h);

    // Memalloc sample: kept frames plus an explicit omitted count, exported
    // once as an allocation and once more as a live heap sample.
    Datadog::Sample mem(static_cast<Datadog::SampleType>(Datadog::SampleType::Allocation | Datadog::SampleType::Heap),
                        static_cast<unsigned int>(kMaxFrames));
    mem.push_alloc(100, 1);
    push_frames(&mem, kMaxFrames);
    mem.incr_dropped_frames(kDeepStack - kMaxFrames);
    mem.set_walk_ns(1234);
    mem.export_sample();
    mem.reset_alloc();
    mem.push_heap(100, 1);
    mem.export_sample();

    bool ok = true;
    Datadog::FrameStats before_upload;
    {
        auto borrowed = Datadog::Sample::profile_borrow();
        before_upload = borrowed.stats().get_frame_stats();
        const std::string json =
          borrowed.stats().internal_metadata_json(Datadog::ProfilerState::get().process_stats, std::nullopt);
        ok &= check(json.find(R"("frame_truncation": {"alloc": {)") != std::string::npos, "json has alloc entry");
        ok &= check(json.find(R"("heap": {)") != std::string::npos, "json has heap entry");
        ok &= check(json.find(R"("memalloc_walk_ns": 1234)") != std::string::npos, "json has memalloc_walk_ns");
        // Named depth tags match frames.stack_depth depth= telemetry.
        ok &= check(json.find(R"("depth_buckets": {"le_64": 0,"le_128": 1,"le_256": 0,"le_599": 0,"gt_599": 0})") !=
                      std::string::npos,
                    "json has named depth_buckets");
    }

    for (auto collector : { Datadog::FrameCollector::alloc, Datadog::FrameCollector::heap }) {
        const auto& mem_stats = collector_stats(before_upload, collector);
        ok &= check(mem_stats.samples == 1 && mem_stats.samples_truncated == 1, "memalloc counts");
        ok &= check(mem_stats.frames_dropped == kDeepStack - kMaxFrames, "memalloc frames_dropped");
        ok &= check(mem_stats.max_depth == kDeepStack, "memalloc max_depth");
        ok &= check(mem_stats.max_frames == kMaxFrames, "memalloc max_frames");
        // 100 frames falls in the 65..128 bucket
        ok &= check(mem_stats.depth_buckets[0] == 0 && mem_stats.depth_buckets[1] == 1, "memalloc depth bucket");
    }
    // Walk time is reported once, with the allocation export, not again for the heap export.
    ok &= check(before_upload.memalloc_walk_ns == 1234, "memalloc_walk_ns");

    // Upload fails (no agent), but the stats JSON is still returned and the live stats reset.
    const std::string uploaded = ddup_upload().stats_json;
    ok &= check(uploaded.find(R"("frame_truncation": {"alloc": {)") != std::string::npos, "upload json has alloc");
    ok &= check(uploaded.find(R"("memalloc_walk_ns": 1234)") != std::string::npos, "upload json has walk_ns");
    ok &= check(uploaded.find(R"("le_128": 1)") != std::string::npos, "upload json has named bucket");

    {
        auto borrowed = Datadog::Sample::profile_borrow();
        const auto& after = borrowed.stats().get_frame_stats();
        ok &= check(collector_stats(after, Datadog::FrameCollector::heap).samples == 0, "stats reset after upload");
    }

    std::exit(ok ? 0 : 1);
}

void
failed_indicator_intern_does_not_underflow_kept_frames()
{
    configure("my_test_service",
              "my_test_env",
              "0.0.1",
              "https://127.0.0.1:9126",
              "cpython",
              "3.10.6",
              "3.100",
              static_cast<int>(kMaxFrames));

    Datadog::Sample mem(static_cast<Datadog::SampleType>(Datadog::SampleType::Allocation | Datadog::SampleType::Heap),
                        static_cast<unsigned int>(kMaxFrames));

    // Simulate interning failure (missing dictionary) on first export while locations is empty.
    Datadog::ProfilerState::get().release_profiles_dictionary();
    mem.push_alloc(100, 1);
    mem.incr_dropped_frames(kDeepStack);
    mem.export_sample();

    // Restore a fresh dictionary and profile, then re-export as live heap.
    // The first export already attempted the marker; a later heap() export must not
    // rebuild it (that path has no try/catch), and kept_frames must not underflow.
    Datadog::ProfilerState::get().prefork();
    Datadog::ProfilerState::get().postfork_child();

    mem.reset_alloc();
    mem.push_heap(100, 1);
    bool ok = check(mem.export_sample(), "second export succeeds");

    Datadog::FrameStats stats;
    {
        auto borrowed = Datadog::Sample::profile_borrow();
        stats = borrowed.stats().get_frame_stats();
    }
    const auto& heap = collector_stats(stats, Datadog::FrameCollector::heap);
    ok &= check(heap.samples == 1 && heap.samples_truncated == 1, "heap counts");
    ok &= check(heap.frames_dropped == kDeepStack, "heap frames_dropped");
    ok &= check(heap.max_depth == kDeepStack, "heap max_depth does not underflow");
    ok &= check(heap.depth_buckets[1] == 1, "heap depth bucket");

    std::exit(ok ? 0 : 1);
}

} // namespace

TEST(FrameTruncationStats, DepthBuckets)
{
    Datadog::FrameTruncationStats stats;
    stats.record(64, 0, 64);
    stats.record(64, 1, 64);
    stats.record(64, 192, 64);
    stats.record(64, 535, 64);
    stats.record(64, 536, 64);

    EXPECT_EQ(stats.samples, 5u);
    EXPECT_EQ(stats.samples_truncated, 4u);
    EXPECT_EQ(stats.max_depth, 600u);
    EXPECT_EQ(stats.depth_buckets[0], 1u); // 64
    EXPECT_EQ(stats.depth_buckets[1], 1u); // 65
    EXPECT_EQ(stats.depth_buckets[2], 1u); // 256
    EXPECT_EQ(stats.depth_buckets[3], 1u); // 599
    EXPECT_EQ(stats.depth_buckets[4], 1u); // 600
}

TEST(FrameTruncationStats, DepthBucketNamesMatchEdges)
{
    EXPECT_EQ(Datadog::frame_depth_bucket_name(0), "le_64");
    EXPECT_EQ(Datadog::frame_depth_bucket_name(1), "le_128");
    EXPECT_EQ(Datadog::frame_depth_bucket_name(2), "le_256");
    EXPECT_EQ(Datadog::frame_depth_bucket_name(3), "le_599");
    EXPECT_EQ(Datadog::frame_depth_bucket_name(4), "gt_599");
    EXPECT_EQ(Datadog::frame_depth_bucket_name(99), "unknown");
}

TEST(FrameTruncationDeathTest, RecordsTruncationForMemorySamples)
{
    EXPECT_EXIT(records_truncation_for_memory_samples(), ::testing::ExitedWithCode(0), "");
}

TEST(FrameTruncationDeathTest, FailedIndicatorInternDoesNotUnderflowKeptFrames)
{
    EXPECT_EXIT(failed_indicator_intern_does_not_underflow_kept_frames(), ::testing::ExitedWithCode(0), "");
}

int
main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    (void)(::testing::GTEST_FLAG(death_test_style) = "threadsafe");
    return RUN_ALL_TESTS();
}
