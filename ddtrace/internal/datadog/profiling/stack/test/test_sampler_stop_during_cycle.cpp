#include "sampler.hpp"

#include "dd_wrapper/include/ddup_interface.hpp"
#include "dd_wrapper/include/profiler_stats.hpp"
#include "dd_wrapper/include/sample.hpp"
#include "dd_wrapper/include/uploader_builder.hpp"
#include "echion/echion_sampler.h"
#include "echion/threads.h"
#include "echion/vm.h"

#include <gtest/gtest.h>

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <mutex>
#include <thread>
#include <vector>

#include <unistd.h>

using namespace Datadog;

namespace {

// A sample never sets a negative CPU time, so this marks the threads not sampled since it was set.
constexpr microsecond_t NOT_SAMPLED = -1;

bool
wait_for_sampling_thread_exit(std::chrono::seconds timeout)
{
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    while (Sampler::get().is_running()) {
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    return true;
}

// Waits until the thread info map lock has been held continuously for a while, which means that the sampling thread
// is blocked in a sample. Candidate collection holds the lock only briefly, while a blocked first sample holds it
// continuously.
bool
wait_for_blocked_sample(std::mutex& thread_info_map_lock, std::chrono::seconds timeout)
{
    constexpr auto held_duration = std::chrono::milliseconds(200);
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    auto held_since = std::chrono::steady_clock::now();
    while (std::chrono::steady_clock::now() - held_since < held_duration) {
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        if (thread_info_map_lock.try_lock()) {
            thread_info_map_lock.unlock();
            held_since = std::chrono::steady_clock::now();
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    return true;
}

class SamplerStopDuringCycle : public ::testing::Test
{
  protected:
    // Thread ids of the Python threads that wait for the whole test suite.
    static std::vector<uint64_t> worker_thread_ids;

    static void SetUpTestSuite()
    {
        Py_Initialize();
        _set_pid(getpid());
        UploaderBuilder::set_service("test_service");
        UploaderBuilder::set_env("test_env");
        UploaderBuilder::set_version("0.0.1");
        UploaderBuilder::set_url("http://localhost:8126");
        ddup_start();

        ASSERT_EQ(PyRun_SimpleString("import threading\n"
                                     "release_workers = threading.Event()\n"
                                     "workers = [threading.Thread(target=release_workers.wait) for _ in range(4)]\n"
                                     "for worker in workers:\n"
                                     "    worker.start()\n"
                                     "worker_ids = [(worker.ident, worker.native_id) for worker in workers]\n"),
                  0);
        PyObject* worker_ids = PyDict_GetItemString(PyModule_GetDict(PyImport_AddModule("__main__")), "worker_ids");
        ASSERT_NE(worker_ids, nullptr);
        for (Py_ssize_t i = 0; i < PyList_Size(worker_ids); ++i) {
            PyObject* ids = PyList_GetItem(worker_ids, i);
            const uint64_t thread_id = PyLong_AsUnsignedLongLong(PyTuple_GetItem(ids, 0));
            const uint64_t native_id = PyLong_AsUnsignedLongLong(PyTuple_GetItem(ids, 1));
            Sampler::get().register_thread(thread_id, native_id, "worker");
            worker_thread_ids.push_back(thread_id);
        }
    }

    static void TearDownTestSuite()
    {
        for (const uint64_t thread_id : worker_thread_ids) {
            Sampler::get().unregister_thread(thread_id);
        }
        EXPECT_EQ(PyRun_SimpleString("release_workers.set()\n"
                                     "for worker in workers:\n"
                                     "    worker.join()\n"),
                  0);
    }

    // Stops the sampler while its sampling thread is blocked in the first sample of a cycle, and checks that it
    // skips the threads not sampled yet and the end-of-cycle stats.
    static void expect_stop_skips_rest_of_cycle()
    {
        Sampler& sampler = Sampler::get();
        EchionSampler& echion = sampler.get_echion();

        ASSERT_TRUE(sampler.start());
        // Park the sampling thread between two cycles.
        ASSERT_EQ(sampler.pause(), PauseResult::Paused);
        {
            const std::lock_guard<std::mutex> guard(echion.thread_info_map_lock());
            for (const uint64_t thread_id : worker_thread_ids) {
                echion.thread_info_map().at(thread_id)->cpu_time = NOT_SAMPLED;
            }
        }

        size_t sampling_event_count = 0;
        {
            // Each sample adds to the profile, so holding the profile blocks the sampling thread in the first
            // sample of the next cycle.
            auto borrow = Sample::profile_borrow();
            sampling_event_count = borrow.stats().get(ProfilerStats::Counter::sampling_event_count);
            sampler.resume();

            ASSERT_TRUE(wait_for_blocked_sample(echion.thread_info_map_lock(), std::chrono::seconds(10)));

            EXPECT_FALSE(sampler.stop()) << "stop() did not time out while the sampling thread waits for the profile";
        }
        ASSERT_TRUE(wait_for_sampling_thread_exit(std::chrono::seconds(10)));

        size_t sampled_worker_count = 0;
        {
            const std::lock_guard<std::mutex> guard(echion.thread_info_map_lock());
            for (const uint64_t thread_id : worker_thread_ids) {
                if (echion.thread_info_map().at(thread_id)->cpu_time != NOT_SAMPLED) {
                    sampled_worker_count++;
                }
            }
        }
        // At most the thread whose sample was blocked when the stop was requested.
        EXPECT_LE(sampled_worker_count, 1) << "the sampling thread sampled the rest of the cycle after the stop";
        EXPECT_EQ(Sample::profile_borrow().stats().get(ProfilerStats::Counter::sampling_event_count),
                  sampling_event_count)
          << "the sampling thread recorded the stats of the cycle after the stop";
    }
};

std::vector<uint64_t> SamplerStopDuringCycle::worker_thread_ids;

} // namespace

TEST_F(SamplerStopDuringCycle, AllThreads)
{
    Sampler::get().set_max_threads_per_sample(0);
    expect_stop_skips_rest_of_cycle();
}

TEST_F(SamplerStopDuringCycle, ThreadSubset)
{
    // Above the thread count, so the subset holds every thread, but the cycle takes the subset path.
    Sampler::get().set_max_threads_per_sample(16);
    expect_stop_skips_rest_of_cycle();
}
