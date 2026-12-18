#include "sample.hpp"
#include "test_utils.hpp"

#include <gtest/gtest.h>

// The profile rejects a sample whose value count does not match its sample types.
// Each rejection returns an error status that must be freed (checked under valgrind/ASan).
TEST(SampleAddFailed, RejectedSampleIsNotExported)
{
    // Built before the profile has sample types, so it has no values and the profile rejects it.
    Datadog::Sample sample(Datadog::SampleType::Wall, 64);
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 64);

    for (int i = 0; i < 100; ++i) {
        EXPECT_FALSE(sample.export_sample());
    }
}
