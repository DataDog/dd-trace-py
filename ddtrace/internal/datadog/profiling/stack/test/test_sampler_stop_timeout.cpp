#include "sampler.hpp"

#include "dd_wrapper/include/ddup_interface.hpp"
#include "dd_wrapper/include/profiler_state.hpp"
#include "dd_wrapper/include/sample.hpp"
#include "dd_wrapper/include/uploader_builder.hpp"
#include "echion/vm.h"

#include <gtest/gtest.h>

#include <chrono>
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

bool
wait_for_sampling_cycle_start(uint64_t cycles_before, std::chrono::seconds timeout)
{
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    while (Sampler::get().sampling_cycles_started_for_test() == cycles_before) {
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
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

    auto& process_stats = ProfilerState::get().process_stats;
    ASSERT_EQ(process_stats.take(ProcessStats::Counter::sampler_stop_timeout_count), 0u);

    {
        // Each sampling cycle takes the profile lock before it checks for a stop request, so holding the
        // borrow keeps the thread from observing the stop request until the borrow is released. Wait until
        // the thread has started a cycle, so that it cannot see the request at the top of the loop.
        auto borrow = Sample::profile_borrow();
        const uint64_t cycles_before = sampler.sampling_cycles_started_for_test();
        ASSERT_TRUE(sampler.start());
        ASSERT_TRUE(wait_for_sampling_cycle_start(cycles_before, std::chrono::seconds(10)));

        call_stack_stop(stack_module);
        EXPECT_TRUE(sampler.is_running());
        EXPECT_EQ(process_stats.take(ProcessStats::Counter::sampler_stop_timeout_count), 1u);
        EXPECT_EQ(registry.size(), 1) << "stop() cleared the native call registry under a running sampling thread";
        EXPECT_FALSE(sampler.start()) << "start() launched a second sampling thread";
        EXPECT_EQ(process_stats.get(ProcessStats::Flag::stack_sampler_stopped), true);
    }

    ASSERT_TRUE(wait_for_sampling_thread_exit(std::chrono::seconds(10)));

    // Once the thread has exited, the next start() clears the registry that the timed out stop() left.
    ASSERT_TRUE(call_stack_start(stack_module));
    EXPECT_EQ(process_stats.get(ProcessStats::Flag::stack_sampler_stopped), false);
    EXPECT_EQ(registry.size(), 0) << "start() kept the native call registry of the previous run";
    call_stack_stop(stack_module);
    EXPECT_FALSE(sampler.is_running());

    Py_DECREF(stack_module);
}

#if defined PL_LINUX
TEST(SamplerStoppedFlag, SetFastCopyWithoutSafeCopyMarksSamplerStopped)
{
    Py_Initialize();
    PyObject* stack_module = PyInit__stack();
    ASSERT_NE(stack_module, nullptr);

    const bool saved_safe_memcpy_initialized = safe_memcpy_initialized;
    const bool saved_process_vm_readv_available = process_vm_readv_available;
    const bool saved_failed_safe_copy = failed_safe_copy;
    const bool saved_fast_copy_user_disabled = fast_copy_user_disabled;
    const bool saved_fast_copy_desired = fast_copy_desired;

    // Leave no copy method: the collector then gives up after set_fast_copy() without calling start().
    safe_memcpy_initialized = false;
    process_vm_readv_available = false;
    auto& process_stats = ProfilerState::get().process_stats;
    process_stats.set(ProcessStats::Flag::stack_sampler_stopped, false);

    PyObject* result = PyObject_CallMethod(stack_module, "set_fast_copy", "O", Py_False);
    ASSERT_NE(result, nullptr);
    Py_DECREF(result);
    EXPECT_TRUE(failed_safe_copy);
    EXPECT_EQ(process_stats.get(ProcessStats::Flag::stack_sampler_stopped), true);

    safe_memcpy_initialized = saved_safe_memcpy_initialized;
    process_vm_readv_available = saved_process_vm_readv_available;
    failed_safe_copy = saved_failed_safe_copy;
    fast_copy_user_disabled = saved_fast_copy_user_disabled;
    fast_copy_desired = saved_fast_copy_desired;
    Py_DECREF(stack_module);
}
#endif
