#include "echion/echion_sampler.h"
#include "echion/strings.h"
#include "echion/tasks.h"
#include "echion/threads.h"
#include "echion/vm.h"
#if PY_VERSION_HEX >= 0x030e0000
#include "echion/cpython/asyncio_discovery.h"
#endif

#include <gtest/gtest.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <unistd.h>
#include <unordered_set>
#include <vector>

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

class ThreadInfoLazyTaskUnwindTest : public ::testing::Test
{
  protected:
    static constexpr size_t kNumLeaves = 6;

    void SetUp() override
    {
        if (!Py_IsInitialized()) {
            Py_Initialize();
        }
        _set_pid(getpid());

        globals = PyDict_New();
        ASSERT_NE(globals, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);

        PyObject* result = PyRun_String(R"(
import asyncio
import weakref

loop = asyncio.new_event_loop()
ev = asyncio.Event()

async def leaf_coro_0():
    await ev.wait()

async def leaf_coro_1():
    await ev.wait()

async def leaf_coro_2():
    await ev.wait()

async def leaf_coro_3():
    await ev.wait()

async def leaf_coro_4():
    await ev.wait()

async def leaf_coro_5():
    await ev.wait()

async def parent_coro():
    await ev.wait()

async def grandparent_coro(parent_t):
    await parent_t

leaf_funcs = [leaf_coro_0, leaf_coro_1, leaf_coro_2, leaf_coro_3, leaf_coro_4, leaf_coro_5]
leaf_tasks = [loop.create_task(fn(), name=f"leaf-{i}") for i, fn in enumerate(leaf_funcs)]
parent_task = loop.create_task(parent_coro(), name="parent")
grandparent_task = loop.create_task(grandparent_coro(parent_task), name="grandparent")

# Step the loop so every task is suspended at its await point.
loop.call_soon(loop.stop)
loop.run_forever()

all_task_objs = [grandparent_task, parent_task, *leaf_tasks]
scheduled_direct = set(all_task_objs)
scheduled_weakrefs = {weakref.ref(t) for t in all_task_objs}
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        ASSERT_NE(result, nullptr);
        Py_DECREF(result);

        loop = PyDict_GetItemString(globals, "loop");
        parent_task = PyDict_GetItemString(globals, "parent_task");
        grandparent_task = PyDict_GetItemString(globals, "grandparent_task");
        PyObject* leaf_tasks_list = PyDict_GetItemString(globals, "leaf_tasks");
        ASSERT_NE(loop, nullptr);
        ASSERT_NE(parent_task, nullptr);
        ASSERT_NE(grandparent_task, nullptr);
        ASSERT_NE(leaf_tasks_list, nullptr);
        ASSERT_EQ(static_cast<size_t>(PyList_Size(leaf_tasks_list)), kNumLeaves);

        for (size_t i = 0; i < kNumLeaves; ++i) {
            PyObject* leaf = PyList_GetItem(leaf_tasks_list, static_cast<Py_ssize_t>(i));
            ASSERT_NE(leaf, nullptr);
            leaf_tasks.push_back(leaf);
            echion.link_task(parent_task, leaf);
        }

#if PY_VERSION_HEX >= 0x030e0000
        PyObject* scheduled = PyDict_GetItemString(globals, "scheduled_direct");
#else
        PyObject* scheduled = PyDict_GetItemString(globals, "scheduled_weakrefs");
#endif
        ASSERT_NE(scheduled, nullptr);
        echion.init_asyncio(scheduled, nullptr);

#if defined PL_LINUX
        thread = std::make_unique<ThreadInfo>(1, 1, "test-thread", CLOCK_THREAD_CPUTIME_ID);
#elif defined PL_DARWIN
        thread = std::make_unique<ThreadInfo>(1, 1, "test-thread", mach_thread_self());
#endif
        thread->asyncio_loop = reinterpret_cast<uintptr_t>(loop);
    }

    void TearDown() override
    {
        if (globals == nullptr || loop == nullptr) {
            Py_XDECREF(globals);
            return;
        }
        PyObject* result = PyRun_String(R"(
for t in all_task_objs:
    t.cancel()
for t in all_task_objs:
    try:
        loop.run_until_complete(t)
    except asyncio.CancelledError:
        pass
loop.close()
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        EXPECT_NE(result, nullptr);
        Py_XDECREF(result);
        Py_DECREF(globals);
    }

    static Result<void> unwind_tasks(ThreadInfo& thread_info,
                                     EchionSampler& sampler,
                                     PyThreadState* tstate,
                                     microsecond_t wall_time_us)
    {
        return thread_info.unwind_tasks(sampler, tstate, wall_time_us);
    }

    bool is_func_interned(const char* func_name) const
    {
        PyObject* fn = PyDict_GetItemString(globals, func_name);
        if (fn == nullptr) {
            return false;
        }
        PyObject* code = PyFunction_GetCode(fn);
        if (code == nullptr) {
            return false;
        }
#if PY_VERSION_HEX >= 0x030b0000
        PyObject* name_obj = PyObject_GetAttrString(code, "co_qualname");
#else
        PyObject* name_obj = PyObject_GetAttrString(code, "co_name");
#endif
        if (name_obj == nullptr) {
            PyErr_Clear();
            return false;
        }
        const auto key = StringTable::make_tagged_key(reinterpret_cast<uintptr_t>(name_obj), StringTag::FuncName);
        Py_DECREF(name_obj);
        return static_cast<bool>(echion.string_table().lookup(key));
    }

    std::vector<std::string> frame_names(const FrameStack& stack) const
    {
        std::vector<std::string> names;
        names.reserve(stack.size());
        for (const auto& frame : stack) {
            auto maybe_name = echion.string_table().lookup(frame.name);
            if (maybe_name) {
                names.push_back(maybe_name->get());
            }
        }
        return names;
    }

    PyObject* globals = nullptr;
    PyObject* loop = nullptr;
    PyObject* parent_task = nullptr;
    PyObject* grandparent_task = nullptr;
    std::vector<PyObject*> leaf_tasks;
    EchionSampler echion;
    std::unique_ptr<ThreadInfo> thread;
};

TEST_F(ThreadInfoLazyTaskUnwindTest, UnwindsOnlySelectedLeavesAndTheirSharedAncestors)
{
    constexpr unsigned int kMaxTasks = 2;
    echion.set_max_tasks_per_sample(kMaxTasks);

    auto res = unwind_tasks(*thread, echion, nullptr, 10000);
    ASSERT_TRUE(res);
    ASSERT_EQ(thread->current_tasks.size(), kMaxTasks);

    std::unordered_set<uintptr_t> selected_ids;
    for (const auto& stack_info : thread->current_tasks) {
        selected_ids.insert(stack_info->task_id);

        auto leaf_it = std::find_if(leaf_tasks.cbegin(), leaf_tasks.cend(), [&](PyObject* leaf) {
            return reinterpret_cast<uintptr_t>(leaf) == stack_info->task_id;
        });
        ASSERT_NE(leaf_it, leaf_tasks.cend());
        const size_t leaf_idx = static_cast<size_t>(std::distance(leaf_tasks.cbegin(), leaf_it));
        const std::string expected_leaf = "leaf_coro_" + std::to_string(leaf_idx);

        const auto names = frame_names(stack_info->stack);
        auto it_leaf = std::find(names.cbegin(), names.cend(), expected_leaf);
        auto it_parent = std::find(names.cbegin(), names.cend(), "parent_coro");
        auto it_grandparent = std::find(names.cbegin(), names.cend(), "grandparent_coro");
        ASSERT_NE(it_leaf, names.cend()) << "Missing leaf frame " << expected_leaf;
        ASSERT_NE(it_parent, names.cend()) << "Missing shared parent frame";
        ASSERT_NE(it_grandparent, names.cend()) << "Missing grandparent frame";
        EXPECT_LT(it_leaf, it_parent);
        EXPECT_LT(it_parent, it_grandparent);
    }

    EXPECT_TRUE(is_func_interned("parent_coro"));
    EXPECT_TRUE(is_func_interned("grandparent_coro"));

    size_t interned_leaves = 0;
    for (size_t i = 0; i < kNumLeaves; ++i) {
        const std::string fn_name = "leaf_coro_" + std::to_string(i);
        const bool was_selected = selected_ids.count(reinterpret_cast<uintptr_t>(leaf_tasks[i])) > 0;
        const bool was_interned = is_func_interned(fn_name.c_str());
        EXPECT_EQ(was_interned, was_selected) << fn_name;
        if (was_interned) {
            ++interned_leaves;
        }
    }
    EXPECT_EQ(interned_leaves, kMaxTasks);
}

TEST_F(ThreadInfoLazyTaskUnwindTest, UnwindsAllLeavesWhenMaxTasksIsUnlimited)
{
    echion.set_max_tasks_per_sample(0);

    auto res = unwind_tasks(*thread, echion, nullptr, 10000);
    ASSERT_TRUE(res);
    ASSERT_EQ(thread->current_tasks.size(), kNumLeaves);

    for (size_t i = 0; i < kNumLeaves; ++i) {
        const std::string fn_name = "leaf_coro_" + std::to_string(i);
        EXPECT_TRUE(is_func_interned(fn_name.c_str())) << fn_name;
    }
    EXPECT_TRUE(is_func_interned("parent_coro"));
    EXPECT_TRUE(is_func_interned("grandparent_coro"));
}

// Takes a sample, stops, lets the loop cancel and replace some leaves, then samples again. The loop never runs during
// a sample, so this checks that task and link state carries over correctly from one sample to the next. It says
// nothing about tasks that move during a sample: see ThreadInfoConcurrentSampleTest for that.
class ThreadInfoLazyTaskUnwindChurnTest : public ::testing::Test
{
  protected:
    static constexpr size_t kNumLeaves = 40;
    static constexpr unsigned int kMaxTasks = 5;
    static constexpr int kRounds = 80;
    static constexpr int kCancelPerRound = 8;

    void SetUp() override
    {
        if (!Py_IsInitialized()) {
            Py_Initialize();
        }
        _set_pid(getpid());

        globals = PyDict_New();
        ASSERT_NE(globals, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);

        // Bind the Event to this loop (important on 3.9, where Event() uses the current default loop).
        PyObject* num_leaves = PyLong_FromSize_t(kNumLeaves);
        ASSERT_NE(num_leaves, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "NUM_LEAVES", num_leaves), 0);
        Py_DECREF(num_leaves);

        PyObject* result = PyRun_String(R"(
import asyncio
import weakref

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
ev = asyncio.Event()

async def leaf_body():
    await ev.wait()

async def parent_coro():
    await ev.wait()

async def grandparent_coro(parent_t):
    await parent_t

def make_leaf(i):
    return loop.create_task(leaf_body(), name=f"leaf-{i}")

leaf_tasks = [make_leaf(i) for i in range(NUM_LEAVES)]
parent_task = loop.create_task(parent_coro(), name="parent")
grandparent_task = loop.create_task(grandparent_coro(parent_task), name="grandparent")

loop.call_soon(loop.stop)
loop.run_forever()

all_task_objs = [grandparent_task, parent_task, *leaf_tasks]
scheduled_direct = set(all_task_objs)
scheduled_weakrefs = {weakref.ref(t) for t in all_task_objs}
next_leaf_id = NUM_LEAVES
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        ASSERT_NE(result, nullptr) << "fixture setup failed";
        Py_DECREF(result);

        loop = PyDict_GetItemString(globals, "loop");
        parent_task = PyDict_GetItemString(globals, "parent_task");
        grandparent_task = PyDict_GetItemString(globals, "grandparent_task");
        ASSERT_NE(loop, nullptr);
        ASSERT_NE(parent_task, nullptr);
        ASSERT_NE(grandparent_task, nullptr);

        refresh_leaf_tasks_from_python();
        ASSERT_EQ(leaf_tasks.size(), kNumLeaves);
        relink_leaves_to_parent();

#if PY_VERSION_HEX >= 0x030e0000
        PyObject* scheduled = PyDict_GetItemString(globals, "scheduled_direct");
#else
        PyObject* scheduled = PyDict_GetItemString(globals, "scheduled_weakrefs");
#endif
        ASSERT_NE(scheduled, nullptr);
        echion.init_asyncio(scheduled, nullptr);

#if defined PL_LINUX
        thread = std::make_unique<ThreadInfo>(1, 1, "test-thread", CLOCK_THREAD_CPUTIME_ID);
#elif defined PL_DARWIN
        thread = std::make_unique<ThreadInfo>(1, 1, "test-thread", mach_thread_self());
#endif
        thread->asyncio_loop = reinterpret_cast<uintptr_t>(loop);
    }

    void TearDown() override
    {
        if (globals == nullptr || loop == nullptr) {
            Py_XDECREF(globals);
            return;
        }
        PyObject* result = PyRun_String(R"(
for t in list(all_task_objs):
    t.cancel()
for t in list(all_task_objs):
    try:
        loop.run_until_complete(t)
    except (asyncio.CancelledError, asyncio.InvalidStateError):
        pass
loop.close()
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        EXPECT_NE(result, nullptr);
        Py_XDECREF(result);
        Py_DECREF(globals);
    }

    static Result<void> unwind_tasks(ThreadInfo& thread_info,
                                     EchionSampler& sampler,
                                     PyThreadState* tstate,
                                     microsecond_t wall_time_us)
    {
        return thread_info.unwind_tasks(sampler, tstate, wall_time_us);
    }

    void refresh_leaf_tasks_from_python()
    {
        leaf_tasks.clear();
        PyObject* leaf_tasks_list = PyDict_GetItemString(globals, "leaf_tasks");
        ASSERT_NE(leaf_tasks_list, nullptr);
        const Py_ssize_t n = PyList_Size(leaf_tasks_list);
        ASSERT_GE(n, 0);
        leaf_tasks.reserve(static_cast<size_t>(n));
        for (Py_ssize_t i = 0; i < n; ++i) {
            PyObject* leaf = PyList_GetItem(leaf_tasks_list, i);
            ASSERT_NE(leaf, nullptr);
            leaf_tasks.push_back(leaf);
        }
    }

    void relink_leaves_to_parent()
    {
        for (PyObject* leaf : leaf_tasks) {
            echion.link_task(parent_task, leaf);
        }
    }

    // Cancel some leaves, spawn replacements, refresh the scheduled set and gather links.
    void churn_tasks()
    {
        PyObject* cancel_n = PyLong_FromLong(kCancelPerRound);
        ASSERT_NE(cancel_n, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "CANCEL_N", cancel_n), 0);
        Py_DECREF(cancel_n);
        PyObject* result = PyRun_String(R"(
# Drop finished / cancelled leaves, then cancel a batch of still-live ones.
alive = [t for t in leaf_tasks if not t.done()]
for t in alive[:CANCEL_N]:
    t.cancel()
loop.call_soon(loop.stop)
loop.run_forever()

alive = [t for t in leaf_tasks if not t.done()]
need = max(0, NUM_LEAVES - len(alive))
for _ in range(need):
    alive.append(make_leaf(next_leaf_id))
    next_leaf_id += 1
leaf_tasks[:] = alive

all_task_objs[:] = [grandparent_task, parent_task, *leaf_tasks]
scheduled_direct.clear()
scheduled_direct.update(all_task_objs)
scheduled_weakrefs.clear()
scheduled_weakrefs.update(weakref.ref(t) for t in all_task_objs)
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        ASSERT_NE(result, nullptr) << "churn failed";
        Py_DECREF(result);
        refresh_leaf_tasks_from_python();
        relink_leaves_to_parent();
    }

    std::vector<std::string> frame_names(const FrameStack& stack) const
    {
        std::vector<std::string> names;
        names.reserve(stack.size());
        for (const auto& frame : stack) {
            auto maybe_name = echion.string_table().lookup(frame.name);
            if (maybe_name) {
                names.push_back(maybe_name->get());
            }
        }
        return names;
    }

    PyObject* globals = nullptr;
    PyObject* loop = nullptr;
    PyObject* parent_task = nullptr;
    PyObject* grandparent_task = nullptr;
    std::vector<PyObject*> leaf_tasks;
    EchionSampler echion;
    std::unique_ptr<ThreadInfo> thread;
};

TEST_F(ThreadInfoLazyTaskUnwindChurnTest, UnwindsFullChainsAfterTasksChangeBetweenSamples)
{
    echion.set_max_tasks_per_sample(kMaxTasks);

    for (int round = 0; round < kRounds; ++round) {
        // current_tasks is public; clear between rounds (unwind_tasks alone appends).
        thread->current_tasks.clear();
        auto res = unwind_tasks(*thread, echion, nullptr, 10000);
        ASSERT_TRUE(res) << "round " << round;
        ASSERT_LE(thread->current_tasks.size(), static_cast<size_t>(kMaxTasks)) << "round " << round;

        if (!leaf_tasks.empty()) {
            EXPECT_GT(thread->current_tasks.size(), 0u) << "round " << round;
        }

        std::unordered_set<uintptr_t> live_leaf_ids;
        live_leaf_ids.reserve(leaf_tasks.size());
        for (PyObject* leaf : leaf_tasks) {
            live_leaf_ids.insert(reinterpret_cast<uintptr_t>(leaf));
        }

        std::unordered_set<uintptr_t> seen_task_ids;
        for (const auto& stack_info : thread->current_tasks) {
            EXPECT_LE(stack_info->stack.size(), MAX_STACK_UNWIND_SAFETY_LIMIT) << "round " << round;
            EXPECT_TRUE(seen_task_ids.insert(stack_info->task_id).second)
              << "duplicate task_id in one sample, round " << round;

            const auto names = frame_names(stack_info->stack);
            for (const auto& name : names) {
                EXPECT_FALSE(name.empty()) << "round " << round;
            }

            ASSERT_EQ(live_leaf_ids.count(stack_info->task_id), 1u)
              << "sampled task is not a live leaf, round " << round;

            // The loop is stopped while sampling, so every stack must hold the whole chain, leaf first.
            auto it_leaf_body = std::find(names.cbegin(), names.cend(), "leaf_body");
            auto it_parent = std::find(names.cbegin(), names.cend(), "parent_coro");
            auto it_grandparent = std::find(names.cbegin(), names.cend(), "grandparent_coro");
            ASSERT_NE(it_leaf_body, names.cend()) << "missing leaf_body, round " << round;
            ASSERT_NE(it_parent, names.cend()) << "missing parent_coro, round " << round;
            ASSERT_NE(it_grandparent, names.cend()) << "missing grandparent_coro, round " << round;
            EXPECT_LT(it_leaf_body, it_parent) << "round " << round;
            EXPECT_LT(it_parent, it_grandparent) << "round " << round;
        }

        ASSERT_NO_FATAL_FAILURE(churn_tasks()) << "round " << round;
        ASSERT_FALSE(leaf_tasks.empty()) << "round " << round;
    }
}

namespace {
// What the event loop thread says about one leaf. The version is odd while the leaf may run.
struct Mark
{
    std::atomic<uint32_t> version{ 1 };
    std::atomic<uintptr_t> task{ 0 };
    std::atomic<int> depth{ 0 };
};
} // namespace

// Samples from one thread, without the GIL, while an event loop keeps running on another, as the profiler does.
//
// A task that runs during a sample can legitimately get a stale or mixed stack: its coroutine chain is read before its
// frames. Those are counted and printed, not asserted on. What must hold is that a task which stayed suspended for the
// whole sample gets exactly its own stack, however much the tasks around it move.
//
// The loop marks a leaf before waking it, and again once it is suspended. A leaf whose mark is even and did not change
// across a sample was therefore suspended throughout.
class ThreadInfoConcurrentSampleTest : public ::testing::Test
{
  protected:
    static constexpr size_t kNumLeaves = 24;
    static constexpr size_t kTaskSet = kNumLeaves; // extra mark, odd while tasks are being created or are finishing
    static constexpr unsigned int kMaxTasks = 8;
    static constexpr size_t kMinChecked = 500;
    static constexpr std::chrono::seconds kDeadline{ 60 };

    static inline std::array<Mark, kNumLeaves + 1> marks;
    static inline std::atomic<bool> stopping{ false };
    static inline std::atomic<bool> loop_ready{ false };
    static inline std::atomic<bool> loop_ended{ false };
    static inline EchionSampler* sampler = nullptr;
    static inline std::unordered_set<uintptr_t> created_ids; // written under the GIL, read once the loop has ended

    static PyObject* py_begin(PyObject*, PyObject* slot)
    {
        marks.at(PyLong_AsSize_t(slot)).version.fetch_add(1);
        // The task's memory must not appear to change before the mark does.
        std::atomic_thread_fence(std::memory_order_seq_cst);
        Py_RETURN_NONE;
    }

    static PyObject* py_end(PyObject*, PyObject* args)
    {
        Py_ssize_t slot = 0;
        PyObject* task = nullptr;
        int depth = 0;
        if (!PyArg_ParseTuple(args, "nOi", &slot, &task, &depth)) {
            return nullptr;
        }
        auto& mark = marks.at(static_cast<size_t>(slot));
        mark.task = reinterpret_cast<uintptr_t>(task);
        mark.depth = depth;
        mark.version.fetch_add(1);
        Py_RETURN_NONE;
    }

    static PyObject* py_link(PyObject*, PyObject* args)
    {
        PyObject* parent = nullptr;
        PyObject* child = nullptr;
        if (!PyArg_ParseTuple(args, "OO", &parent, &child)) {
            return nullptr;
        }
        created_ids.insert(reinterpret_cast<uintptr_t>(child));
        const std::lock_guard<std::mutex> guard(sampler->task_link_map_lock());
        sampler->link_task(parent, child);
        Py_RETURN_NONE;
    }

    static PyObject* py_ready(PyObject*, PyObject*)
    {
        loop_ready = true;
        Py_RETURN_NONE;
    }

    static PyObject* py_stopping(PyObject*, PyObject*) { return PyBool_FromLong(stopping.load()); }

    static inline std::array<PyMethodDef, 5> methods{ { { "begin", py_begin, METH_O, nullptr },
                                                        { "end", py_end, METH_VARARGS, nullptr },
                                                        { "link", py_link, METH_VARARGS, nullptr },
                                                        { "ready", py_ready, METH_NOARGS, nullptr },
                                                        { "stopping", py_stopping, METH_NOARGS, nullptr } } };

    void SetUp() override
    {
        if (!Py_IsInitialized()) {
            Py_Initialize();
        }
        _set_pid(getpid());
        sampler = &echion;
        echion.set_max_tasks_per_sample(kMaxTasks);
        for (auto& mark : marks) {
            mark.version = 1;
        }
        stopping = loop_ready = loop_ended = false;
        created_ids.clear();

        globals = PyDict_New();
        ASSERT_NE(globals, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);
        for (auto& method : methods) {
            PyObject* function = PyCFunction_New(&method, nullptr);
            ASSERT_NE(function, nullptr);
            ASSERT_EQ(PyDict_SetItemString(globals, method.ml_name, function), 0);
            Py_DECREF(function);
        }
        PyObject* num_leaves = PyLong_FromSize_t(kNumLeaves);
        ASSERT_NE(num_leaves, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "NUM_LEAVES", num_leaves), 0);
        Py_DECREF(num_leaves);

        PyObject* result = PyRun_String(R"(
import asyncio
import asyncio.tasks
import random
import sys
import types

MAX_DEPTH = 4
DEEPER, RETURN = range(2)
TASK_SET = NUM_LEAVES
rng = random.Random(0)
errors = []
futures = [None] * NUM_LEAVES
leaves = [None] * NUM_LEAVES
depths = [1] * NUM_LEAVES

# Importing this before asyncio would leave asyncio.tasks with a task set of its own that stays empty.
import _asyncio

# The sets the profiler reads tasks from.
scheduled = getattr(asyncio.tasks, "_scheduled_tasks", None)
if scheduled is None:
    scheduled = asyncio.tasks._all_tasks
scheduled_data = scheduled.data
eager_data = getattr(asyncio.tasks, "_eager_tasks", None)

async def body(slot, depth):
    while True:
        futures[slot] = loop.create_future()
        command = await futures[slot]
        sum(range(200))
        if command == RETURN:
            return
        await functions[slot][depth](slot, depth + 1)

def named(name):
    changes = {"co_name": name}
    if sys.version_info >= (3, 11):
        changes["co_qualname"] = name
    return types.FunctionType(body.__code__.replace(**changes), globals(), name)

# One function per leaf and depth, so that a frame's name says which leaf it belongs to.
functions = [[named(f"wl_{slot}_{depth}") for depth in range(1, MAX_DEPTH + 1)] for slot in range(NUM_LEAVES)]

async def wl_parent():
    await loop.create_future()

async def wl_grandparent():
    await parent

def spawn(slot):
    depths[slot] = 1
    leaves[slot] = loop.create_task(functions[slot][0](slot, 1))
    link(parent, leaves[slot])

def wake():
    if stopping():
        loop.stop()
        return
    # Half of the leaves are woken all the time and the others rarely, so most samples see both kinds.
    batch = rng.sample(range(NUM_LEAVES // 2), 3)
    if rng.random() < 0.05:
        batch.append(rng.randrange(NUM_LEAVES // 2, NUM_LEAVES))
    commands = []
    for slot in batch:
        if depths[slot] == MAX_DEPTH:
            commands.append(RETURN)
        elif depths[slot] == 1:
            commands.append(RETURN if rng.random() < 0.1 else DEEPER)
        else:
            commands.append(rng.choice((DEEPER, RETURN)))
    finishing = [slot for slot, command in zip(batch, commands) if command == RETURN and depths[slot] == 1]
    if finishing:
        begin(TASK_SET)
    for slot, command in zip(batch, commands):
        begin(slot)
        depths[slot] += 1 if command == DEEPER else -1
        futures[slot].set_result(command)
    # set_result() has already queued the leaves, so they run before this.
    loop.call_soon(replace, batch, finishing)

def replace(batch, finishing):
    for slot in finishing:
        leaves[slot].result()
        spawn(slot)
    loop.call_soon(settle, batch, finishing)

def settle(batch, finishing):
    for slot in batch:
        end(slot, leaves[slot], depths[slot])
    if finishing:
        end(TASK_SET, None, 0)
    # Pause now and then, so that a slow sampler still gets samples during which some leaves stay suspended.
    if rng.random() < 0.1:
        loop.call_later(0.001, wake)
    else:
        loop.call_soon(wake)

def on_error(loop, context):
    errors.append(repr(context))
    loop.stop()

def start():
    settle(range(NUM_LEAVES), [TASK_SET])
    ready()

def run():
    global parent, grandparent
    parent = loop.create_task(wl_parent())
    grandparent = loop.create_task(wl_grandparent())
    link(grandparent, parent)
    for slot in range(NUM_LEAVES):
        spawn(slot)
    loop.call_soon(start)
    loop.run_forever()
    tasks = [*leaves, parent, grandparent]
    for task in tasks:
        task.cancel()
    outcomes = loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    loop.close()
    unexpected = [o for o in outcomes if not isinstance(o, asyncio.CancelledError)]
    if errors or unexpected:
        raise RuntimeError(f"loop errors: {errors} {unexpected}")

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
loop.set_exception_handler(on_error)
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        if (result == nullptr) {
            PyErr_Print();
        }
        ASSERT_NE(result, nullptr);
        Py_DECREF(result);

        PyObject* eager = PyDict_GetItemString(globals, "eager_data");
        echion.init_asyncio(PyDict_GetItemString(globals, "scheduled_data"), eager == Py_None ? nullptr : eager);
#if PY_VERSION_HEX >= 0x030e0000
        const auto offsets = discover_asyncio_offsets(PyDict_GetItemString(globals, "_asyncio"));
        ASSERT_TRUE(offsets);
        echion.set_asyncio_offsets(*offsets);
#endif
    }

    void TearDown() override
    {
        Py_XDECREF(globals);
        sampler = nullptr;
    }

    // Body of the event loop thread. Returns once stopping is set or the workload fails.
    void run_loop()
    {
        const PyGILState_STATE gil = PyGILState_Ensure();
        tstate = PyThreadState_Get();
#if defined PL_LINUX
        thread = std::make_unique<ThreadInfo>(1, 1, "loop", CLOCK_THREAD_CPUTIME_ID);
#elif defined PL_DARWIN
        thread = std::make_unique<ThreadInfo>(1, 1, "loop", mach_thread_self());
#endif
        thread->tstate_addr = reinterpret_cast<uintptr_t>(tstate);
        thread->asyncio_loop = reinterpret_cast<uintptr_t>(PyDict_GetItemString(globals, "loop"));
        PyObject* result = PyObject_CallObject(PyDict_GetItemString(globals, "run"), nullptr);
        if (result == nullptr) {
            PyErr_Print();
        }
        loop_succeeded = result != nullptr;
        Py_XDECREF(result);
        loop_ended = true;
        PyGILState_Release(gil);
    }

    bool is_linked(uintptr_t task)
    {
        const std::lock_guard<std::mutex> guard(echion.task_link_map_lock());
        return echion.task_link_map().count(reinterpret_cast<PyObject*>(task)) > 0; // NOLINT(performance-no-int-to-ptr)
    }

    std::vector<std::string> workload_frames(const FrameStack& stack) const
    {
        std::vector<std::string> names;
        for (const auto& frame : stack) {
            auto name = echion.string_table().lookup(frame.name);
            if (name && name->get().rfind("wl_", 0) == 0) {
                names.push_back(name->get());
            }
        }
        return names;
    }

    PyObject* globals = nullptr;
    PyThreadState* tstate = nullptr;
    bool loop_succeeded = false;
    EchionSampler echion;
    std::unique_ptr<ThreadInfo> thread;
};

TEST_F(ThreadInfoConcurrentSampleTest, SuspendedTasksGetTheirExactStackWhileOthersRun)
{
    const char* preload = std::getenv("LD_PRELOAD");
    if (preload != nullptr && std::string(preload).find("vgpreload") != std::string::npos) {
        GTEST_SKIP() << "valgrind runs one thread at a time, so the loop almost never runs during a sample";
    }

    struct Before
    {
        uint32_t version;
        uintptr_t task;
        int depth;
    };

    size_t samples = 0;
    size_t samples_with_movement = 0;
    size_t suspended = 0;
    size_t suspended_full_chain = 0;
    size_t links_dropped = 0;
    size_t moved = 0;
    size_t moved_with_foreign_frames = 0;
    size_t on_cpu = 0;
    std::unordered_set<uintptr_t> sampled_ids;

    PyThreadState* main_tstate = PyEval_SaveThread();
    std::thread loop_thread([this] { run_loop(); });
    const auto deadline = std::chrono::steady_clock::now() + kDeadline;
    while (!loop_ready && !loop_ended) {
        std::this_thread::yield();
    }

    // No fatal assertions until the loop thread has been joined.
    while (!loop_ended && !HasFailure() && std::chrono::steady_clock::now() < deadline &&
           (samples_with_movement < kMinChecked || suspended_full_chain < kMinChecked || moved < kMinChecked)) {
        std::array<Before, kNumLeaves + 1> before{};
        for (size_t i = 0; i < marks.size(); ++i) {
            before[i].version = marks[i].version;
            before[i].task = marks[i].task;
            before[i].depth = marks[i].depth;
        }
        // An even version read twice around the fields means they belong together; checked with the sample below.
        std::atomic_thread_fence(std::memory_order_seq_cst);

        PyThreadState tstate_copy;
        if (copy_type(tstate, tstate_copy) || !thread->unwind(echion, &tstate_copy, 1000)) {
            continue;
        }

        std::atomic_thread_fence(std::memory_order_seq_cst);
        std::array<bool, kNumLeaves + 1> stable{};
        bool any_movement = false;
        for (size_t i = 0; i < marks.size(); ++i) {
            const uint32_t version = marks[i].version;
            stable[i] = version % 2 == 0 && version == before[i].version;
            any_movement |= version != before[i].version;
        }
        ++samples;
        samples_with_movement += any_movement ? 1 : 0;

        EXPECT_LE(thread->current_tasks.size(), kMaxTasks);
        for (const auto& stack_info : thread->current_tasks) {
            sampled_ids.insert(stack_info->task_id);
            on_cpu += stack_info->on_cpu ? 1 : 0;
            const auto names = workload_frames(stack_info->stack);

            size_t slot = 0;
            while (slot < kNumLeaves && !(stable[slot] && before[slot].task == stack_info->task_id)) {
                ++slot;
            }
            if (slot == kNumLeaves) {
                bool is_leaf = false;
                for (size_t i = 0; i < kNumLeaves; ++i) {
                    is_leaf |= before[i].task == stack_info->task_id || marks[i].task == stack_info->task_id;
                }
                moved += is_leaf ? 1 : 0;
                std::unordered_set<std::string> owners;
                for (const auto& name : names) {
                    if (name != "wl_parent" && name != "wl_grandparent") {
                        owners.insert(name.substr(0, name.rfind('_')));
                    }
                }
                moved_with_foreign_frames += owners.size() > 1 ? 1 : 0;
                continue;
            }

            ++suspended;
            std::vector<std::string> expected;
            for (int depth = before[slot].depth; depth > 0; --depth) {
                expected.push_back("wl_" + std::to_string(slot) + "_" + std::to_string(depth));
            }
            const size_t own_frames = expected.size();
            expected.emplace_back("wl_parent");
            expected.emplace_back("wl_grandparent");
            const bool linked = is_linked(stack_info->task_id);
            links_dropped += linked ? 0 : 1;
            if (linked && stable[kTaskSet]) {
                ++suspended_full_chain;
            } else if (names.size() >= own_frames && names.size() < expected.size()) {
                // Ancestors can be missing in two cases, but the leaf's own frames cannot. Tasks were created or
                // finished while the task set was read, so the read missed an ancestor. Or the leaf itself was missed
                // by two reads in a row earlier on, so the sampler dropped its link to the parent.
                expected.resize(names.size());
            }
            EXPECT_EQ(names, expected) << "leaf " << slot << " was suspended for the whole sample";
        }
    }

    stopping = true;
    loop_thread.join();
    PyEval_RestoreThread(main_tstate);

    std::cout << "samples: " << samples << ", with movement: " << samples_with_movement
              << "; suspended tasks: " << suspended << ", with full chain required: " << suspended_full_chain
              << ", with a dropped parent link: " << links_dropped << "; tasks that ran: " << moved
              << ", with another leaf's frames: " << moved_with_foreign_frames << "; on CPU: " << on_cpu << '\n';

    ASSERT_TRUE(loop_succeeded);
    for (const uintptr_t id : sampled_ids) {
        EXPECT_EQ(created_ids.count(id), 1u) << "sampled an address that was never a task";
    }
    // Without enough samples that overlap running tasks, the checks above prove nothing.
    EXPECT_GE(samples_with_movement, kMinChecked);
    EXPECT_GE(moved, kMinChecked);
    EXPECT_GE(suspended_full_chain, kMinChecked);
}
