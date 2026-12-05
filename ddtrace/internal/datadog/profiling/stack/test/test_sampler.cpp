#include "echion/echion_sampler.h"
#include "echion/task_name.h"
#include "sampler.hpp"

#include "dd_wrapper/include/sample.hpp"

#include <gtest/gtest.h>

#include <cmath>
#include <cstdint>
#include <limits>
#include <mutex>
#include <thread>

namespace {

size_t
tracked_greenlet_count(unsigned long native_id)
{
    auto& echion = Datadog::Sampler::get().get_echion();
    const std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
    auto it = echion.greenlet_thread_map().find(native_id);
    return it == echion.greenlet_thread_map().end() ? 0 : it->second;
}

size_t
effective_interval_after_set(double interval_s)
{
    Datadog::Sampler::get().set_interval(interval_s);
    return Datadog::Sample::profile_borrow().stats().get_sampling_interval_us().value();
}

} // namespace

TEST(Sampler, UntrackGreenletRemovesThreadAfterLastGreenlet)
{
    constexpr GreenletInfo::ID first_id = 201;
    constexpr GreenletInfo::ID second_id = 202;
    auto& sampler = Datadog::Sampler::get();
    const auto native_id = PyThread_get_thread_native_id();
    ASSERT_EQ(tracked_greenlet_count(native_id), 0u);

    sampler.track_greenlet(first_id, TaskName::from_literal("first"), FRAME_NOT_SET);
    sampler.track_greenlet(second_id, TaskName::from_literal("second"), FRAME_NOT_SET);
    sampler.untrack_greenlet(second_id);
    EXPECT_EQ(tracked_greenlet_count(native_id), 1u);

    sampler.untrack_greenlet(first_id);
    EXPECT_EQ(tracked_greenlet_count(native_id), 0u);
}

TEST(Sampler, RetrackingGreenletCountsItOnce)
{
    constexpr GreenletInfo::ID greenlet_id = 203;
    auto& sampler = Datadog::Sampler::get();
    const auto native_id = PyThread_get_thread_native_id();
    ASSERT_EQ(tracked_greenlet_count(native_id), 0u);

    sampler.track_greenlet(greenlet_id, TaskName::from_literal("greenlet"), FRAME_NOT_SET);
    sampler.track_greenlet(greenlet_id, TaskName::from_literal("renamed"), FRAME_NOT_SET);
    sampler.untrack_greenlet(greenlet_id);
    EXPECT_EQ(tracked_greenlet_count(native_id), 0u);
}

TEST(Sampler, UntrackGreenletFromOtherThreadRemovesTrackingThread)
{
    constexpr GreenletInfo::ID greenlet_id = 204;
    auto& sampler = Datadog::Sampler::get();
    unsigned long tracking_native_id = 0;
    std::thread tracking_thread([&] {
        tracking_native_id = PyThread_get_thread_native_id();
        sampler.track_greenlet(greenlet_id, TaskName::from_literal("greenlet"), FRAME_NOT_SET);
    });
    tracking_thread.join();
    ASSERT_EQ(tracked_greenlet_count(tracking_native_id), 1u);

    sampler.untrack_greenlet(greenlet_id);
    EXPECT_EQ(tracked_greenlet_count(tracking_native_id), 0u);
}

TEST(Sampler, SetIntervalClampsToSamplingPeriodBounds)
{
    EXPECT_EQ(effective_interval_after_set(0.0), g_min_sampling_period_us);
    EXPECT_EQ(effective_interval_after_set(-1.0), g_min_sampling_period_us);
    EXPECT_EQ(effective_interval_after_set(1e30), g_max_sampling_period_us);
    EXPECT_EQ(effective_interval_after_set(0.005), 5000u);
}

TEST(Sampler, SetIntervalReplacesNonFiniteWithDefault)
{
    EXPECT_EQ(effective_interval_after_set(std::nan("")), g_default_sampling_period_us);
    EXPECT_EQ(effective_interval_after_set(std::numeric_limits<double>::infinity()), g_default_sampling_period_us);
    EXPECT_EQ(effective_interval_after_set(-std::numeric_limits<double>::infinity()), g_default_sampling_period_us);
}

TEST(Sampler, SetMaxSamplingPeriodClampsToSamplingPeriodBounds)
{
    auto& sampler = Datadog::Sampler::get();
    sampler.set_max_sampling_period(0);
    EXPECT_EQ(sampler.max_sampling_period(), static_cast<microsecond_t>(g_min_sampling_period_us));
    sampler.set_max_sampling_period(std::numeric_limits<unsigned int>::max());
    EXPECT_EQ(sampler.max_sampling_period(), static_cast<microsecond_t>(g_max_sampling_period_us));
    sampler.set_max_sampling_period(100'000);
    EXPECT_EQ(sampler.max_sampling_period(), 100'000);
    sampler.set_max_sampling_period(g_max_sampling_period_us);
}

TEST(Sampler, SetMaxFramesClampsToUnwindSafetyLimit)
{
    auto& sampler = Datadog::Sampler::get();
    ASSERT_TRUE(sampler.set_max_frames(std::numeric_limits<uint64_t>::max()));
    EXPECT_EQ(sampler.max_frames(), MAX_STACK_UNWIND_SAFETY_LIMIT);
    ASSERT_TRUE(sampler.set_max_frames(0));
    EXPECT_EQ(sampler.max_frames(), g_default_max_nframes);
}
