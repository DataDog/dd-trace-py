#include "echion/echion_sampler.h"
#include "sampler.hpp"

#include <gtest/gtest.h>

#include <atomic>
#include <chrono>
#include <mutex>
#include <thread>

extern "C" PyObject*
PyInit__stack(void); // NOLINT(bugprone-reserved-identifier)

using namespace Datadog;

namespace {

template<typename Predicate>
bool
wait_until(Predicate predicate, std::chrono::seconds timeout)
{
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    while (!predicate()) {
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    return true;
}

} // namespace

TEST(SetUvloopMode, ReleasesGilWhileWaitingForThreadInfoMapLock)
{
    Py_Initialize();
    PyObject* stack_module = PyInit__stack();
    ASSERT_NE(stack_module, nullptr);
    PyObject* set_uvloop_mode = PyObject_GetAttrString(stack_module, "set_uvloop_mode");
    ASSERT_NE(set_uvloop_mode, nullptr);

    std::atomic<bool> call_started{ false };
    std::atomic<bool> call_returned{ false };
    std::atomic<bool> call_failed{ false };
    std::atomic<bool> stop_counting{ false };
    std::atomic<uint64_t> gil_acquisitions{ 0 };

    PyThreadState* main_thread_state = PyEval_SaveThread();

    // The sampling thread holds this lock across each whole thread sample.
    std::unique_lock<std::mutex> thread_info_map_guard(Sampler::get().get_echion().thread_info_map_lock());

    std::thread caller([&]() {
        const PyGILState_STATE gil_state = PyGILState_Ensure();
        // The caller holds the GIL from here until set_uvloop_mode releases it, so the counter below can only
        // advance while the call waits for the lock if the call releases the GIL.
        call_started = true;
        PyObject* result = PyObject_CallFunction(set_uvloop_mode, "(kO)", 0UL, Py_True);
        if (result == nullptr) {
            PyErr_Print();
            call_failed = true;
        }
        Py_XDECREF(result);
        PyGILState_Release(gil_state);
        call_returned = true;
    });

    ASSERT_TRUE(wait_until([&]() { return call_started.load(); }, std::chrono::seconds(30)));

    std::thread counter([&]() {
        while (!stop_counting) {
            const PyGILState_STATE gil_state = PyGILState_Ensure();
            gil_acquisitions++;
            PyGILState_Release(gil_state);
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
    });

    const bool counter_progressed =
      wait_until([&]() { return gil_acquisitions.load() >= 10; }, std::chrono::seconds(30));
    const bool returned_while_locked = call_returned.load();

    thread_info_map_guard.unlock();
    const bool call_completed = wait_until([&]() { return call_returned.load(); }, std::chrono::seconds(30));
    stop_counting = true;
    counter.join();
    caller.join();

    EXPECT_TRUE(counter_progressed) << "set_uvloop_mode held the GIL while waiting for the thread info map lock";
    EXPECT_FALSE(returned_while_locked) << "set_uvloop_mode returned without taking the thread info map lock";
    ASSERT_TRUE(call_completed) << "set_uvloop_mode did not return after the thread info map lock was released";
    EXPECT_FALSE(call_failed);

    PyEval_RestoreThread(main_thread_state);
    Py_DECREF(set_uvloop_mode);
    Py_DECREF(stack_module);
}
