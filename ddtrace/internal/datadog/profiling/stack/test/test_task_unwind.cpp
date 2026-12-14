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
    auto result = task.unwind(echion, stack, false, MAX_RECURSION_DEPTH);
    EXPECT_EQ(result.frames_added, 2u);
    EXPECT_EQ(result.truncation, TruncationStatus::NotTruncated);
    EXPECT_EQ(stack.size(), 2u);
}

TEST_F(TaskUnwindTest, ReportsFramesLeftOutByTheLimit)
{
    auto task = make_task();
    ASSERT_NE(task.coro, nullptr);

    FrameStack stack;
    auto result = task.unwind(echion, stack, false, 1);
    EXPECT_EQ(result.frames_added, 1u);
    EXPECT_EQ(result.truncation, TruncationStatus::Truncated);
    EXPECT_EQ(stack.size(), 1u);
}

TEST_F(TaskUnwindTest, KeepsInnerFramesWhenOnlyAFrameBeyondTheLimitIsUnreadable)
{
    auto task = make_task();
    ASSERT_NE(task.coro, nullptr);
    ASSERT_NE(task.coro->await, nullptr);

    // The outer frame is past the limit, so it is never read.
    task.coro->frame = reinterpret_cast<PyObject*>(static_cast<uintptr_t>(64)); // NOLINT(performance-no-int-to-ptr)

    FrameStack stack;
    auto result = task.unwind(echion, stack, false, 1);
    EXPECT_EQ(result.frames_added, 1u);
    EXPECT_EQ(result.truncation, TruncationStatus::Truncated);
    EXPECT_EQ(stack.size(), 1u);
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
    auto result = task.unwind(echion, stack, false, MAX_RECURSION_DEPTH);
    EXPECT_EQ(result.frames_added, 0u);
    EXPECT_EQ(result.truncation, TruncationStatus::Unknown);
    EXPECT_TRUE(stack.empty());
}

namespace {
// Builds a chain of depth suspended coroutines and returns a new reference to the outermost one. With through_agen,
// the outermost two are a coroutine iterating over an async generator, which the chain reaches through its asend
// object.
PyObject*
make_coroutine_chain(PyObject* globals, size_t depth, bool through_agen)
{
    PyObject* result = PyRun_String(R"(
import types

@types.coroutine
def suspend():
    yield

async def nested(depth):
    if depth == 1:
        await suspend()
    else:
        await nested(depth - 1)

async def agen(depth):
    await nested(depth)
    yield

async def consumer(depth):
    async for _ in agen(depth):
        pass

def chain(depth, through_agen):
    return consumer(depth - 2) if through_agen else nested(depth)
)",
                                    Py_file_input,
                                    globals,
                                    globals);
    if (result == nullptr) {
        return nullptr;
    }
    Py_DECREF(result);

    PyObject* chain = PyDict_GetItemString(globals, "chain");
    PyObject* coro =
      PyObject_CallFunction(chain, "nO", static_cast<Py_ssize_t>(depth), through_agen ? Py_True : Py_False);
    if (coro == nullptr) {
        return nullptr;
    }
    PyObject* sent = PyObject_CallMethod(coro, "send", "O", Py_None);
    if (sent == nullptr) {
        Py_DECREF(coro);
        return nullptr;
    }
    Py_DECREF(sent);
    return coro;
}
} // namespace

class TaskUnwindChainLimitTest
  : public TaskUnwindTest
  , public ::testing::WithParamInterface<bool>
{};

TEST_P(TaskUnwindChainLimitTest, ReportsChainLongerThanTheRecursionLimit)
{
    for (size_t depth : { MAX_RECURSION_DEPTH, MAX_RECURSION_DEPTH + 1 }) {
        PyObject* chain = make_coroutine_chain(globals, depth, GetParam());
        ASSERT_NE(chain, nullptr);
        {
            auto maybe_coro = GenInfo::create(chain);
            ASSERT_TRUE(maybe_coro);
            TaskInfo task(chain, nullptr, std::move(*maybe_coro), TaskName::from_literal("task"), nullptr);

            FrameStack stack;
            auto result = task.unwind(echion, stack, false, MAX_RECURSION_DEPTH);
            EXPECT_EQ(result.frames_added, MAX_RECURSION_DEPTH) << depth;
            EXPECT_EQ(result.truncation,
                      depth > MAX_RECURSION_DEPTH ? TruncationStatus::Truncated : TruncationStatus::NotTruncated)
              << depth;
        }
        PyObject* closed = PyObject_CallMethod(chain, "close", nullptr);
        EXPECT_NE(closed, nullptr);
        Py_XDECREF(closed);
        Py_DECREF(chain);
    }
}

INSTANTIATE_TEST_SUITE_P(ThroughAsyncGenerator, TaskUnwindChainLimitTest, ::testing::Bool());
