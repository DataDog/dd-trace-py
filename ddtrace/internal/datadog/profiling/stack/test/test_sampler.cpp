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
effective_interval_after_set(double interval_s)
{
    Datadog::Sampler::get().set_interval(interval_s);
    return Datadog::Sample::profile_borrow().stats().get(Datadog::ProfilerStats::Gauge::sampling_interval_us).value();
}

size_t
tracked_greenlet_count(unsigned long native_id)
{
    auto& echion = Datadog::Sampler::get().get_echion();
    const std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
    auto it = echion.greenlet_thread_map().find(native_id);
    return it == echion.greenlet_thread_map().end() ? 0 : it->second;
}

} // namespace

TEST(Sampler, SetIntervalClampsAndReplacesNonFinite)
{
    constexpr double inf = std::numeric_limits<double>::infinity();
    const struct
    {
        double interval_s;
        size_t expected_us;
    } cases[] = {
        { 0.0, g_min_sampling_period_us },
        { -1.0, g_min_sampling_period_us },
        { 1e30, g_max_sampling_period_us },
        { 0.005, 5000 },
        { std::nan(""), g_default_sampling_period_us },
        { inf, g_default_sampling_period_us },
        // Last, so the singleton is left at the default interval.
        { -inf, g_default_sampling_period_us },
    };
    for (const auto& c : cases) {
        // Start each case from a value no case expects, so a setter that ignored its input fails.
        ASSERT_EQ(effective_interval_after_set(0.0123), 12300u);
        EXPECT_EQ(effective_interval_after_set(c.interval_s), c.expected_us) << "set_interval(" << c.interval_s << ")";
    }
}

TEST(Sampler, SetMaxSamplingPeriodClampsToSamplingPeriodBounds)
{
    auto& sampler = Datadog::Sampler::get();
    const struct
    {
        unsigned int period_us;
        microsecond_t expected_us;
    } cases[] = {
        { 0, g_min_sampling_period_us },
        { std::numeric_limits<unsigned int>::max(), g_max_sampling_period_us },
        { 100'000, 100'000 },
    };
    for (const auto& c : cases) {
        // Start each case from a value no case expects, so a setter that ignored its input fails.
        sampler.set_max_sampling_period(12'300);
        ASSERT_EQ(sampler.max_sampling_period(), 12'300);
        sampler.set_max_sampling_period(c.period_us);
        EXPECT_EQ(sampler.max_sampling_period(), c.expected_us) << "set_max_sampling_period(" << c.period_us << ")";
    }
    sampler.set_max_sampling_period(g_max_sampling_period_us);
}

TEST(Sampler, GreenletThreadMapCountsTrackedGreenlets)
{
    constexpr GreenletInfo::ID first_id = 201;
    constexpr GreenletInfo::ID second_id = 202;
    auto& sampler = Datadog::Sampler::get();
    const auto native_id = PyThread_get_thread_native_id();
    ASSERT_EQ(tracked_greenlet_count(native_id), 0u);

    sampler.track_greenlet(first_id, TaskName::from_literal("first"), FRAME_NOT_SET);
    sampler.track_greenlet(second_id, TaskName::from_literal("second"), FRAME_NOT_SET);
    sampler.track_greenlet(first_id, TaskName::from_literal("renamed"), FRAME_NOT_SET);
    EXPECT_EQ(tracked_greenlet_count(native_id), 2u) << "re-tracking a greenlet must count it once";

    sampler.untrack_greenlet(second_id);
    EXPECT_EQ(tracked_greenlet_count(native_id), 1u);

    sampler.untrack_greenlet(first_id);
    EXPECT_EQ(tracked_greenlet_count(native_id), 0u) << "thread must leave the map after its last greenlet";
}

TEST(Sampler, UntrackGreenletFromOtherThreadRemovesTrackingThread)
{
    constexpr GreenletInfo::ID greenlet_id = 204;
    auto& sampler = Datadog::Sampler::get();
    const auto native_id = PyThread_get_thread_native_id();
    unsigned long tracking_native_id = 0;
    std::thread tracking_thread([&] {
        tracking_native_id = PyThread_get_thread_native_id();
        sampler.track_greenlet(greenlet_id, TaskName::from_literal("greenlet"), FRAME_NOT_SET);
    });
    tracking_thread.join();
    ASSERT_EQ(tracked_greenlet_count(tracking_native_id), 1u);

    sampler.track_greenlet(greenlet_id, TaskName::from_literal("retracked"), FRAME_NOT_SET);
    EXPECT_EQ(tracked_greenlet_count(tracking_native_id), 0u) << "re-tracking must release the stored thread";
    EXPECT_EQ(tracked_greenlet_count(native_id), 1u);

    sampler.untrack_greenlet(greenlet_id);
    EXPECT_EQ(tracked_greenlet_count(native_id), 0u);
}
