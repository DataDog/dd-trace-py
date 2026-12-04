#include "constants.hpp"
#include "ddup_interface.hpp"
#include "sample.hpp"
#include "sample_manager.hpp"
#include "test_utils.hpp"
#include <gtest/gtest.h>

#include <iostream>
#include <string>

// NOTE: cmake gives us an old gtest, and rather than update I just use the
//       "workaround" in the following link
//       https://stackoverflow.com/a/71257678

void
single_sample_noframe()
{

    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 256);

    // Collect and flush one sample
    auto* h = Datadog::SampleManager::start_sample();
    h->push_walltime(1.0, 1);
    h->flush_sample();
    Datadog::SampleManager::drop_sample(h);
    h = nullptr;

    // Upload.  It'll fail, but whatever
    ddup_upload();

    std::exit(0);
}

TEST(UploadDeathTest, SingleSample)
{
    EXPECT_EXIT(single_sample_noframe(), ::testing::ExitedWithCode(0), "");
}

void
single_oneframe_sample()
{
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 256);

    // Collect and flush one sample with one frame
    auto* h = Datadog::SampleManager::start_sample();
    h->push_walltime(1.0, 1);
    h->push_frame("my_test_frame", "my_test_file", 1, 1);
    h->flush_sample();
    Datadog::SampleManager::drop_sample(h);
    h = nullptr;

    // Upload.  It'll fail, but whatever
    ddup_upload();

    std::exit(0);
}

TEST(UploadDeathTest, SingleSampleOneFrame)
{
    EXPECT_EXIT(single_oneframe_sample(), ::testing::ExitedWithCode(0), "");
}

void
single_manyframes_sample()
{
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 512);

    // Collect and flush one sample with one frame
    auto* h = Datadog::SampleManager::start_sample();
    h->push_walltime(1.0, 1);

    // Populate the frames; we add exactly 512, which ought to be the limit
    std::string base_func = "my_function_";
    std::string base_file = "my_file_";
    for (int i = 0; i < 512; i++) {
        std::string name = base_func + std::to_string(i);
        std::string file = base_file + std::to_string(i);
        h->push_frame(name.c_str(), file.c_str(), 1, 1);
    }
    h->flush_sample();
    Datadog::SampleManager::drop_sample(h);
    h = nullptr;

    // Upload.  It'll fail, but whatever
    ddup_upload();

    std::exit(0);
}

TEST(UploadDeathTest, SingleSampleManyFrames)
{
    EXPECT_EXIT(single_manyframes_sample(), ::testing::ExitedWithCode(0), "");
}

void
single_toomanyframes_sample()
{
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 512);

    // Collect and flush one sample with one frame
    auto* h = Datadog::SampleManager::start_sample();
    h->push_walltime(1.0, 1);

    // Now, for something completely different, we add way too many frames
    std::string base_func = "my_function_";
    std::string base_file = "my_file_";
    for (int i = 0; i < 1024; i++) {
        std::string name = base_func + std::to_string(i);
        std::string file = base_file + std::to_string(i);
        h->push_frame(name.c_str(), file.c_str(), 1, 1);
    }
    h->flush_sample();
    Datadog::SampleManager::drop_sample(h);
    h = nullptr;

    // Upload.  It'll fail, but whatever
    ddup_upload();

    std::exit(0);
}

TEST(UploadDeathTest, SingleSampleTooManyFrames)
{
    EXPECT_EXIT(single_toomanyframes_sample(), ::testing::ExitedWithCode(0), "");
}

void
direct_sample_over_backend_limit()
{
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 64);

    // The memory profiler constructs samples directly, bypassing SampleManager::set_max_nframes.
    Datadog::Sample sample(Datadog::SampleType::Allocation, g_backend_max_nlocations);
    sample.push_alloc(1, 1);

    unsigned int kept_frames = 0;
    for (unsigned int i = 0; i < g_backend_max_nlocations; i++) {
        if (!sample.frame_limit_reached()) {
            kept_frames++;
        }
        sample.push_frame("my_function", "my_file", 0, i);
    }
    sample.flush_sample();

    std::cerr << "kept_frames=" << kept_frames << std::endl;
    std::exit(0);
}

// The exported sample also gets a "<N frames omitted>" location, so the kept
// frames must leave room for it within the backend location limit.
TEST(UploadDeathTest, DirectSampleClampsMaxNframesToBackendLimit)
{
    EXPECT_EXIT(direct_sample_over_backend_limit(),
                ::testing::ExitedWithCode(0),
                "kept_frames=" + std::to_string(g_backend_max_nframes));
}

void
lotsa_frames_lotsa_samples()
{
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 512);

    // 60 seconds @ 100 hertz
    for (int i = 0; i < 60 * 100; i++) {
        auto* h = Datadog::SampleManager::start_sample();
        h->push_cputime(1.0, 1);
        h->push_walltime(1.0, 1);
        h->push_exceptioninfo("WowThisIsBad", 1);
        h->push_alloc(100, 1);
        h->push_heap(100, 1);
        h->push_acquire(66, 1);
        h->push_release(66, 1);
        h->push_threadinfo(i + 1024, i * 200 % 11, "MyFavoriteThreadEver");
        h->push_task_id(i);
        h->push_task_name("MyFavoriteTaskEver");

        // Now, for something completely different, we
        // add way too many frames
        std::string base_func = "my_function_";
        std::string base_file = "my_file_";
        for (int j = 0; j < 64; j++) {
            std::string name = base_func + std::to_string(j) + "." + std::to_string(i);
            std::string file = base_file + std::to_string(j) + "." + std::to_string(i);
            h->push_frame(name.c_str(), file.c_str(), 1, 1);
        }
        h->flush_sample();
        Datadog::SampleManager::drop_sample(h);
        h = nullptr;
    }

    // Upload.  It'll fail, but whatever
    ddup_upload();

    std::exit(0);
}

TEST(UploadDeathTest, LotsaSamplesLotsaFrames)
{
    EXPECT_EXIT(lotsa_frames_lotsa_samples(), ::testing::ExitedWithCode(0), "");
}

TEST(SampleLocations, ShallowStackCapacityDoesNotScaleWithMaxNframes)
{
    constexpr int shallow_depth = 10;
    Datadog::Sample small_limit(Datadog::SampleType::Wall, g_default_max_nframes);
    Datadog::Sample large_limit(Datadog::SampleType::Wall, g_backend_max_nframes);
    for (int i = 0; i < shallow_depth; i++) {
        small_limit.push_frame(Datadog::function_id{}, 0, i);
        large_limit.push_frame(Datadog::function_id{}, 0, i);
    }

    EXPECT_EQ(small_limit.locations_capacity(), large_limit.locations_capacity());
    EXPECT_LE(large_limit.locations_capacity(), static_cast<size_t>(g_default_max_nframes + 1));
}

TEST(SampleLocations, LowMaxNframesCapsInitialReserve)
{
    Datadog::Sample sample(Datadog::SampleType::Wall, 1);
    // max_nframes + 1 for the omitted-frames indicator; must not jump to
    // DEFAULT_LOCATIONS_RESERVE when the limit is below that soft cap.
    EXPECT_LE(sample.locations_capacity(), static_cast<size_t>(2));
}

TEST(SampleLocations, DeepStackStillReachesMaxNframes)
{
    Datadog::Sample sample(Datadog::SampleType::Wall, g_backend_max_nframes);
    for (unsigned int i = 0; i < g_backend_max_nframes + 10; i++) {
        sample.push_frame(Datadog::function_id{}, 0, i);
    }

    EXPECT_GE(sample.locations_capacity(), static_cast<size_t>(g_backend_max_nframes));
    EXPECT_LE(sample.locations_capacity(), static_cast<size_t>(g_backend_max_nframes + 1));
}

int
main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    (void)(::testing::GTEST_FLAG(death_test_style) = "threadsafe");
    return RUN_ALL_TESTS();
}
