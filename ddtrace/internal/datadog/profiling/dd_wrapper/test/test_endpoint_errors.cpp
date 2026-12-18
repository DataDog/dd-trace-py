#include "ddup_interface.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstdint>
#include <string_view>
#include <unordered_map>

// ddup_start() is never called, so the profile is not initialized and libdatadog rejects every
// endpoint update. Each rejection must be reported, and its error freed (checked under valgrind/ASan).

TEST(EndpointErrors, RejectedSetEndpointIsReported)
{
    testing::internal::CaptureStderr();
    ddup_profile_set_endpoints({ { 1, "my_endpoint" } });
    EXPECT_THAT(testing::internal::GetCapturedStderr(), testing::HasSubstr("Error setting endpoint"));

    for (int64_t span_id = 2; span_id < 100; ++span_id) {
        ddup_profile_set_endpoints({ { span_id, "my_endpoint" } });
    }
}

TEST(EndpointErrors, RejectedEndpointCountIsReported)
{
    testing::internal::CaptureStderr();
    ddup_profile_add_endpoint_counts({ { "my_endpoint", 1 } });
    EXPECT_THAT(testing::internal::GetCapturedStderr(), testing::HasSubstr("Error adding endpoint count"));

    for (int i = 0; i < 100; ++i) {
        ddup_profile_add_endpoint_counts({ { "my_endpoint", 1 } });
    }
}
