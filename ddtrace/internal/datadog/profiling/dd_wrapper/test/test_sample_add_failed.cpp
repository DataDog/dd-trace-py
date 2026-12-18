#include "profile_borrow.hpp"
#include "profiler_stats.hpp"
#include "sample.hpp"
#include "test_utils.hpp"

#include <gtest/gtest.h>

#include <cstdlib>
#include <iostream>

namespace {

void
rejected_sample_is_counted()
{
    // Built before the profile has sample types, so it has no values and the profile rejects it.
    Datadog::Sample sample(Datadog::SampleType::Wall, 64);
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 64);

    const bool exported = sample.export_sample();
    const size_t failed =
      Datadog::Sample::profile_borrow().stats().get(Datadog::ProfilerStats::Counter::sample_add_failed_count);
    std::cerr << "exported=" << exported << " sample_add_failed_count=" << failed << std::endl;
    std::exit(!exported && failed == 1 ? 0 : 1);
}

} // namespace

TEST(UploadDeathTest, RejectedSampleIsCounted)
{
    EXPECT_EXIT(rejected_sample_is_counted(), ::testing::ExitedWithCode(0), "");
}

int
main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    (void)(::testing::GTEST_FLAG(death_test_style) = "threadsafe");
    return RUN_ALL_TESTS();
}
