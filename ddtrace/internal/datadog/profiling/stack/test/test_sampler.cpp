#include "echion/echion_sampler.h"
#include "echion/task_name.h"
#include "sampler.hpp"

#include <gtest/gtest.h>

#include <cstdint>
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

} // namespace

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
