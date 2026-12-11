#include "echion/echion_sampler.h"
#include "echion/tasks.h"

#include <gtest/gtest.h>

#include <cstdint>
#include <unistd.h>

class TaskUnwindTest : public ::testing::Test
{
  protected:
    void SetUp() override
    {
        if (!Py_IsInitialized()) {
            Py_Initialize();
        }
        _set_pid(getpid());

        globals = PyDict_New();
        ASSERT_NE(globals, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);

        // Suspend outer() at "await inner()" and inner() at "await suspend()", so the chain has two coroutine frames.
        PyObject* result = PyRun_String(R"(
import types

@types.coroutine
def suspend():
    yield

async def inner():
    await suspend()

async def outer():
    await inner()

coro = outer()
coro.send(None)
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        ASSERT_NE(result, nullptr);
        Py_DECREF(result);

        coro = PyDict_GetItemString(globals, "coro");
        ASSERT_NE(coro, nullptr);
    }

    void TearDown() override
    {
        if (coro != nullptr) {
            PyObject* result = PyObject_CallMethod(coro, "close", nullptr);
            EXPECT_NE(result, nullptr);
            Py_XDECREF(result);
        }
        Py_XDECREF(globals);
    }

    TaskInfo make_task()
    {
        auto maybe_coro = GenInfo::create(coro);
        EXPECT_TRUE(maybe_coro);
        return TaskInfo(
          coro, nullptr, maybe_coro ? std::move(*maybe_coro) : nullptr, TaskName::from_literal("task"), nullptr);
    }

    PyObject* globals = nullptr;
    PyObject* coro = nullptr;
    EchionSampler echion;
};

TEST_F(TaskUnwindTest, UnwindsEveryCoroutineFrame)
{
    auto task = make_task();
    ASSERT_NE(task.coro, nullptr);
    ASSERT_NE(task.coro->await, nullptr);

    FrameStack stack;
    EXPECT_EQ(task.unwind(echion, stack, false, MAX_RECURSION_DEPTH), 2u);
    EXPECT_EQ(stack.size(), 2u);
}

TEST_F(TaskUnwindTest, LeavesOutPartialChainWhenOuterFrameCannotBeRead)
{
    auto task = make_task();
    ASSERT_NE(task.coro, nullptr);
    ASSERT_NE(task.coro->await, nullptr);

    // The sampler reads the coroutine chain before its frames. If the Task resumes in between, an outer coroutine
    // can complete after its inner frames were read. A zero-page address stands in for that unreadable frame.
    task.coro->frame = reinterpret_cast<PyObject*>(static_cast<uintptr_t>(64)); // NOLINT(performance-no-int-to-ptr)

    FrameStack stack;
    EXPECT_EQ(task.unwind(echion, stack, false, MAX_RECURSION_DEPTH), 0u);
    EXPECT_TRUE(stack.empty());
}
