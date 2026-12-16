#include "sampler.hpp"

#include "dd_wrapper/include/ddup_interface.hpp"
#include "dd_wrapper/include/profiler_state.hpp"
#include "dd_wrapper/include/sample.hpp"
#include "dd_wrapper/include/uploader_builder.hpp"
#include "echion/vm.h"

#include <gtest/gtest.h>

#include <chrono>
#include <cstddef>
#include <thread>

extern "C" PyObject*
PyInit__stack(void); // NOLINT(bugprone-reserved-identifier)

using namespace Datadog;

namespace {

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

// Waits until the sampling thread has started a sample since started_thread_sample_count was read.
bool
wait_for_thread_sample_start(size_t started_thread_sample_count, std::chrono::seconds timeout)
{
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    while (Sampler::get().started_thread_sample_count_for_test() <= started_thread_sample_count) {
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    return true;
}

bool
call_stack_start(PyObject* stack_module)
{
    PyObject* result = PyObject_CallMethod(stack_module, "start", nullptr);
    if (result == nullptr) {
        PyErr_Print();
        return false;
    }
    const bool started = result == Py_True;
    Py_DECREF(result);
    return started;
}

void
call_stack_stop(PyObject* stack_module)
{
    PyObject* result = PyObject_CallMethod(stack_module, "stop", nullptr);
    if (result == nullptr) {
        PyErr_Print();
    }
    ASSERT_NE(result, nullptr);
    Py_DECREF(result);
}

} // namespace

TEST(SamplerStopTimeout, StuckSamplingThreadKeepsItsStateAndBlocksRestart)
{
    Py_Initialize();
    _set_pid(getpid());
    UploaderBuilder::set_service("test_service");
    UploaderBuilder::set_env("test_env");
    UploaderBuilder::set_version("0.0.1");
    UploaderBuilder::set_url("http://localhost:8126");
    ddup_start();

    PyObject* stack_module = PyInit__stack();
    ASSERT_NE(stack_module, nullptr);

    Sampler& sampler = Sampler::get();
    // The first start() takes the thread info map lock in its one-time setup. Run it before the profile borrow
    // below: the sampling thread takes the profile lock while it holds that lock.
    ASSERT_TRUE(sampler.start());
    call_stack_stop(stack_module);

    auto& registry = ProfilerState::get().native_call_registry;
    registry.register_call_site(0x1234, 2, 1, "native_function", "native_module");
    ASSERT_EQ(registry.size(), 1);

    {
        // The sampling thread checks for a stop request before each thread sample, and a thread sample takes
        // the profile lock to add its result. Holding the borrow keeps a started sample from finishing, so the
        // thread cannot observe the stop request until the borrow is released. Wait until a sample of a
        // registered thread (here, the main thread) has started, so that the thread is past its stop check.
        auto borrow = Sample::profile_borrow();
        const size_t started_thread_sample_count = sampler.started_thread_sample_count_for_test();
        ASSERT_TRUE(sampler.start());
        ASSERT_TRUE(wait_for_thread_sample_start(started_thread_sample_count, std::chrono::seconds(10)));

        call_stack_stop(stack_module);
        EXPECT_TRUE(sampler.is_running());
        EXPECT_EQ(registry.size(), 1) << "stop() cleared the native call registry under a running sampling thread";
        EXPECT_FALSE(sampler.start()) << "start() launched a second sampling thread";
    }

    ASSERT_TRUE(wait_for_sampling_thread_exit(std::chrono::seconds(10)));

    // Once the thread has exited, the next start() clears the registry that the timed out stop() left.
    ASSERT_TRUE(call_stack_start(stack_module));
    EXPECT_EQ(registry.size(), 0) << "start() kept the native call registry of the previous run";
    call_stack_stop(stack_module);
    EXPECT_FALSE(sampler.is_running());

    Py_DECREF(stack_module);
}
