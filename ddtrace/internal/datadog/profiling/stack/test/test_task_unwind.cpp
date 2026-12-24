#include "echion/echion_sampler.h"
#include "echion/strings.h"
#include "echion/tasks.h"
#include "echion/threads.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <cstdint>
#include <memory>
#include <string>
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

// Stresses lazy post-sample coro unwind while the asyncio task graph churns between samples.
// The old unwind-all-first path is gone on this branch, so this checks stacking invariants on the
// new path under create/cancel/relink load rather than A/B'ing the two orders.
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
import weakref

# Drop finished / cancelled leaves, then cancel a batch of still-live ones.
alive = [t for t in leaf_tasks if not t.done()]
for t in alive[:CANCEL_N]:
    t.cancel()
try:
    loop.call_soon(loop.stop)
    loop.run_forever()
except Exception:
    pass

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

    static bool truncation_is_known(TruncationStatus status)
    {
        return status == TruncationStatus::NotTruncated || status == TruncationStatus::Truncated ||
               status == TruncationStatus::Unknown;
    }

    PyObject* globals = nullptr;
    PyObject* loop = nullptr;
    PyObject* parent_task = nullptr;
    PyObject* grandparent_task = nullptr;
    std::vector<PyObject*> leaf_tasks;
    EchionSampler echion;
    std::unique_ptr<ThreadInfo> thread;
};

TEST_F(ThreadInfoLazyTaskUnwindChurnTest, StackingInvariantsHoldUnderCreateCancelRelinkChurn)
{
    echion.set_max_tasks_per_sample(kMaxTasks);

    size_t samples_with_leaves = 0;
    size_t samples_with_full_chain = 0;
    size_t selected_leaf_samples = 0;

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
            ASSERT_TRUE(truncation_is_known(stack_info->truncation)) << "round " << round;
            EXPECT_LE(stack_info->stack.size(), MAX_STACK_UNWIND_SAFETY_LIMIT) << "round " << round;
            EXPECT_TRUE(seen_task_ids.insert(stack_info->task_id).second)
              << "duplicate task_id in one sample, round " << round;

            const auto names = frame_names(stack_info->stack);
            for (const auto& name : names) {
                EXPECT_FALSE(name.empty()) << "round " << round;
            }

            // Refuse parent-before-leaf order when both frames are present: stacking is leaf-first.
            auto it_leaf_body = std::find(names.cbegin(), names.cend(), "leaf_body");
            auto it_parent = std::find(names.cbegin(), names.cend(), "parent_coro");
            auto it_grandparent = std::find(names.cbegin(), names.cend(), "grandparent_coro");
            if (it_leaf_body != names.cend() && it_parent != names.cend()) {
                EXPECT_LT(it_leaf_body, it_parent) << "round " << round;
            }
            if (it_parent != names.cend() && it_grandparent != names.cend()) {
                EXPECT_LT(it_parent, it_grandparent) << "round " << round;
            }

            if (live_leaf_ids.count(stack_info->task_id) > 0) {
                ++selected_leaf_samples;
                // A still-linked live leaf should keep its gather ancestors on the stacked path.
                EXPECT_NE(it_leaf_body, names.cend()) << "missing leaf_body, round " << round;
                if (it_leaf_body != names.cend() && it_parent != names.cend() && it_grandparent != names.cend()) {
                    ++samples_with_full_chain;
                }
            }
        }

        if (!thread->current_tasks.empty()) {
            ++samples_with_leaves;
        }

        churn_tasks();
        ASSERT_FALSE(leaf_tasks.empty()) << "round " << round;
    }

    EXPECT_EQ(samples_with_leaves, static_cast<size_t>(kRounds));
    EXPECT_GT(selected_leaf_samples, 0u);
    // Under this fixture the parent/grandparent stay alive and every leaf is re-linked each round, so
    // nearly every selected live leaf should show the full gather chain. Allow a small miss budget for
    // races where a leaf's coro became unreadable between snapshot and unwind.
    EXPECT_GE(samples_with_full_chain * 100, selected_leaf_samples * 90)
      << "full_chain=" << samples_with_full_chain << " selected_leaves=" << selected_leaf_samples;
}
