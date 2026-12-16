#include "echion/echion_sampler.h"
#include "echion/threads.h"

#include <gtest/gtest.h>

#include <string>
#include <unordered_map>
#include <vector>

class ThreadInfoTaskTraversalTest : public ::testing::Test
{
  protected:
#if PY_VERSION_HEX >= 0x030e0000
    void SetUp() override
    {
        Py_Initialize();
        globals = PyDict_New();
        ASSERT_NE(globals, nullptr);
        ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);

        PyObject* result = PyRun_String(R"(
import asyncio
loop = asyncio.new_event_loop()
async def wait_forever():
    await asyncio.Event().wait()
valid_task = loop.create_task(wait_forever())
task = loop.create_task(wait_forever())
)",
                                        Py_file_input,
                                        globals,
                                        globals);
        ASSERT_NE(result, nullptr);
        Py_DECREF(result);

        loop = PyDict_GetItemString(globals, "loop");
        valid_task = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "valid_task"));
        task = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "task"));
        ASSERT_NE(loop, nullptr);
        ASSERT_NE(valid_task, nullptr);
        ASSERT_NE(task, nullptr);

#if defined PL_LINUX
        thread = std::make_unique<ThreadInfo>(1, 1, "test-thread", CLOCK_THREAD_CPUTIME_ID);
#elif defined PL_DARWIN
        thread = std::make_unique<ThreadInfo>(1, 1, "test-thread", mach_thread_self());
#endif
        thread->asyncio_loop = reinterpret_cast<uintptr_t>(loop);
        echion.set_asyncio_offsets(
          AsyncioOffsets{ .interpreter_tasks_head = offsetof(PyInterpreterState, asyncio_tasks_head),
                          .thread_tasks_head = offsetof(_PyThreadStateImpl, asyncio_tasks_head) });
    }

    void TearDown() override
    {
        if (globals == nullptr || loop == nullptr || valid_task == nullptr || task == nullptr) {
            Py_XDECREF(globals);
            return;
        }

        // Process cancellation and close the loop so no Task remains pending at process exit.
        PyObject* result = PyRun_String(R"(
for pending in (valid_task, task):
    pending.cancel()
for pending in (valid_task, task):
    try:
        loop.run_until_complete(pending)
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

    // Keep the production visitor private while allowing deterministic linked-list topologies in this test.
    static Result<void> visit_thread_tasks(ThreadInfo& thread,
                                           EchionSampler& echion,
                                           std::vector<TaskObj*>& task_addresses)
    {
        return thread.for_each_task_address_from_thread_list(echion,
                                                             [&task_addresses](TaskObj* task_address) -> Result<void> {
                                                                 task_addresses.push_back(task_address);
                                                                 return Result<void>::ok();
                                                             });
    }

    static Result<void> fail_task_visit(ThreadInfo& thread,
                                        EchionSampler& echion,
                                        PyThreadState* tstate,
                                        size_t& visit_count)
    {
        return thread.for_each_task_address(echion, tstate, [&visit_count](TaskObj*) -> Result<void> {
            ++visit_count;
            return ErrorKind::LocationError;
        });
    }

    static Result<std::vector<TaskInfo::Ptr>> get_all_tasks(ThreadInfo& thread,
                                                            EchionSampler& echion,
                                                            PyThreadState* tstate)
    {
        return thread.get_all_tasks(echion, tstate);
    }

    static Result<void> unwind_tasks(ThreadInfo& thread,
                                     EchionSampler& echion,
                                     PyThreadState* tstate,
                                     microsecond_t wall_time_us)
    {
        return thread.unwind_tasks(echion, tstate, wall_time_us);
    }

    PyObject* globals = nullptr;
    PyObject* loop = nullptr;
    TaskObj* valid_task = nullptr;
    TaskObj* task = nullptr;
    EchionSampler echion;
    std::unique_ptr<ThreadInfo> thread;
#endif
};

#if PY_VERSION_HEX >= 0x030e0000
TEST_F(ThreadInfoTaskTraversalTest, SkipsTaskMovedToAnotherListWithoutPublishingAddresses)
{
    // Seed the output to verify a failed source does not publish addresses while preserving earlier results.
    std::vector<TaskObj*> task_addresses{ task };

    // Model Echion reading A and V from A <-> V <-> T before CPython moves T under head B. Reading T afterward
    // produces this mixed-time view:
    //
    //   copied nodes: A -> V -> T
    //   live task:              B <-> T
    //
    // Traversal reads V before T.prev != V reveals the malformed edge. It must not publish V.
    const llist_node original_valid_task_node = valid_task->task_node;
    const llist_node original_task_node = task->task_node;
    struct RemoteThreadState
    {
        uintptr_t padding[17];
        llist_node tasks_head;
    } remote_tstate{};
    llist_node& expected_head = remote_tstate.tasks_head;
    llist_node moved_head{};
    expected_head.next = &valid_task->task_node;
    expected_head.prev = &task->task_node;
    valid_task->task_node.prev = &expected_head;
    valid_task->task_node.next = &task->task_node;
    moved_head.next = moved_head.prev = &task->task_node;
    task->task_node.next = task->task_node.prev = &moved_head;
    thread->tstate_addr = reinterpret_cast<uintptr_t>(&remote_tstate);

    // The synthetic layout proves the walker uses the sampler's offset rather than the compile-time one.
    echion.set_asyncio_offsets(
      AsyncioOffsets{ .interpreter_tasks_head = offsetof(PyInterpreterState, asyncio_tasks_head),
                      .thread_tasks_head = offsetof(RemoteThreadState, tasks_head) });

    auto traversal = visit_thread_tasks(*thread, echion, task_addresses);

    // Restore CPython's real links before assertions or object destruction can inspect them.
    valid_task->task_node = original_valid_task_node;
    task->task_node = original_task_node;

    EXPECT_TRUE(traversal);
    ASSERT_EQ(task_addresses.size(), 1);
    EXPECT_EQ(task_addresses.front(), task);
}

TEST_F(ThreadInfoTaskTraversalTest, PropagatesTaskAddressCallbackErrorsAndStopsTraversal)
{
    const llist_node original_task_node = task->task_node;
    const llist_node original_valid_task_node = valid_task->task_node;
    _PyThreadStateImpl remote_tstate{};
    llist_node& head = remote_tstate.asyncio_tasks_head;
    head.next = &task->task_node;
    head.prev = &valid_task->task_node;
    task->task_node.prev = &head;
    task->task_node.next = &valid_task->task_node;
    valid_task->task_node.prev = &task->task_node;
    valid_task->task_node.next = &head;
    thread->tstate_addr = reinterpret_cast<uintptr_t>(&remote_tstate);
    PyThreadState local_tstate{};
    size_t visit_count = 0;

    auto traversal = fail_task_visit(*thread, echion, &local_tstate, visit_count);

    // Restore CPython's real links before assertions or object destruction can inspect them.
    task->task_node = original_task_node;
    valid_task->task_node = original_valid_task_node;

    ASSERT_FALSE(traversal);
    EXPECT_EQ(traversal.error(), ErrorKind::LocationError);
    EXPECT_EQ(visit_count, 1);
}

TEST_F(ThreadInfoTaskTraversalTest, DeduplicatesTaskFoundInMultipleSources)
{
    // Expose the same Task through a valid thread list and the eager-task set.
    PyObject* eager_tasks = PySet_New(nullptr);
    ASSERT_NE(eager_tasks, nullptr);
    ASSERT_EQ(PySet_Add(eager_tasks, reinterpret_cast<PyObject*>(task)), 0);
    echion.init_asyncio(nullptr, eager_tasks);

    const llist_node original_task_node = task->task_node;
    _PyThreadStateImpl remote_tstate{};
    remote_tstate.asyncio_tasks_head.next = remote_tstate.asyncio_tasks_head.prev = &task->task_node;
    task->task_node.next = task->task_node.prev = &remote_tstate.asyncio_tasks_head;
    thread->tstate_addr = reinterpret_cast<uintptr_t>(&remote_tstate);
    PyThreadState local_tstate{};

    auto all_tasks = get_all_tasks(*thread, echion, &local_tstate);

    // Restore CPython's real links before assertions or object destruction can inspect them.
    task->task_node = original_task_node;
    Py_DECREF(eager_tasks);

    ASSERT_TRUE(all_tasks);
    EXPECT_EQ(all_tasks->size(), 1);
}

TEST_F(ThreadInfoTaskTraversalTest, SuspendedRunningTaskDoesNotClaimCpuTime)
{
    // Advance the tasks once so both coroutines are suspended at their await point.
    PyObject* stepped = PyRun_String(R"(
loop.call_soon(loop.stop)
loop.run_forever()
)",
                                     Py_file_input,
                                     globals,
                                     globals);
    ASSERT_NE(stepped, nullptr);
    Py_DECREF(stepped);

    // Model a task that suspended between reading asyncio_running_task and snapshotting its coroutine:
    // asyncio_running_task still points to valid_task, while valid_task's coroutine is already suspended.
    const llist_node original_valid_task_node = valid_task->task_node;
    _PyThreadStateImpl remote_tstate{};
    remote_tstate.asyncio_running_task = reinterpret_cast<PyObject*>(valid_task);
    remote_tstate.asyncio_tasks_head.next = remote_tstate.asyncio_tasks_head.prev = &valid_task->task_node;
    valid_task->task_node.next = valid_task->task_node.prev = &remote_tstate.asyncio_tasks_head;
    thread->tstate_addr = reinterpret_cast<uintptr_t>(&remote_tstate);
    echion.set_asyncio_offsets(
      AsyncioOffsets{ .interpreter_tasks_head = offsetof(PyInterpreterState, asyncio_tasks_head),
                      .thread_tasks_head = offsetof(_PyThreadStateImpl, asyncio_tasks_head),
                      .thread_running_task = offsetof(_PyThreadStateImpl, asyncio_running_task) });
    PyThreadState local_tstate{};

    auto res = unwind_tasks(*thread, echion, &local_tstate, 10000);

    // Restore CPython's real links before assertions or object destruction can inspect them.
    valid_task->task_node = original_valid_task_node;

    ASSERT_TRUE(res);
    ASSERT_EQ(thread->current_tasks.size(), 1);
    EXPECT_EQ(thread->current_tasks[0]->task_id, reinterpret_cast<uintptr_t>(valid_task));
    EXPECT_FALSE(thread->current_tasks[0]->on_cpu);
}

namespace {
// Link the given Tasks into a per-thread task list headed by remote_tstate. Returns their original links.
std::vector<llist_node>
link_thread_tasks(_PyThreadStateImpl& remote_tstate, const std::vector<TaskObj*>& tasks)
{
    std::vector<llist_node> original_nodes;
    llist_node* prev = &remote_tstate.asyncio_tasks_head;
    for (TaskObj* linked_task : tasks) {
        original_nodes.push_back(linked_task->task_node);
        prev->next = &linked_task->task_node;
        linked_task->task_node.prev = prev;
        prev = &linked_task->task_node;
    }
    prev->next = &remote_tstate.asyncio_tasks_head;
    remote_tstate.asyncio_tasks_head.prev = prev;
    return original_nodes;
}

void
restore_thread_tasks(const std::vector<TaskObj*>& tasks, const std::vector<llist_node>& original_nodes)
{
    for (size_t i = 0; i < tasks.size(); i++) {
        tasks[i]->task_node = original_nodes[i];
    }
}

bool
function_name_interned(EchionSampler& echion, PyObject* globals, const char* function_name)
{
    PyObject* function = PyDict_GetItemString(globals, function_name);
    if (function == nullptr) {
        return false;
    }
    auto* code = reinterpret_cast<PyCodeObject*>(PyFunction_GetCode(function));
    auto key = StringTable::make_tagged_key(reinterpret_cast<uintptr_t>(code->co_qualname), StringTag::FuncName);
    return static_cast<bool>(echion.string_table().lookup(key));
}
} // namespace

TEST_F(ThreadInfoTaskTraversalTest, UnwindsCoroutinesOfSelectedTasksOnly)
{
    // Two leaf Tasks of this loop with distinct coroutine functions.
    PyObject* stepped = PyRun_String(R"(
async def coro_alpha():
    await asyncio.Event().wait()
async def coro_beta():
    await asyncio.Event().wait()
alpha = loop.create_task(coro_alpha())
beta = loop.create_task(coro_beta())
loop.call_soon(loop.stop)
loop.run_forever()
)",
                                     Py_file_input,
                                     globals,
                                     globals);
    ASSERT_NE(stepped, nullptr);
    Py_DECREF(stepped);

    std::vector<TaskObj*> tasks{ reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "alpha")),
                                 reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "beta")) };
    _PyThreadStateImpl remote_tstate{};
    const auto original_nodes = link_thread_tasks(remote_tstate, tasks);
    thread->tstate_addr = reinterpret_cast<uintptr_t>(&remote_tstate);
    echion.set_max_tasks_per_sample(1);
    PyThreadState local_tstate{};

    auto res = unwind_tasks(*thread, echion, &local_tstate, 10000);

    // Restore CPython's real links before assertions or object destruction can inspect them.
    restore_thread_tasks(tasks, original_nodes);
    const bool alpha_unwound = function_name_interned(echion, globals, "coro_alpha");
    const bool beta_unwound = function_name_interned(echion, globals, "coro_beta");

    PyObject* cleanup = PyRun_String(R"(
for pending in (alpha, beta):
    pending.cancel()
    try:
        loop.run_until_complete(pending)
    except asyncio.CancelledError:
        pass
)",
                                     Py_file_input,
                                     globals,
                                     globals);
    EXPECT_NE(cleanup, nullptr);
    Py_XDECREF(cleanup);

    ASSERT_TRUE(res);
    ASSERT_EQ(thread->current_tasks.size(), 1);
    // Only the Task kept by the per-sample cap has its coroutine unwound.
    EXPECT_NE(alpha_unwound, beta_unwound);
}

TEST_F(ThreadInfoTaskTraversalTest, ResolvesTaskWaitersWithinSample)
{
    // first and second await each other, third awaits first, fourth awaits outside, a Task left out of this sample,
    // and valid_task awaits a plain Future.
    PyObject* stepped = PyRun_String(R"(
awaited = {}
async def await_named(name):
    await awaited[name]
first = loop.create_task(await_named("second"))
second = loop.create_task(await_named("first"))
third = loop.create_task(await_named("first"))
outside = loop.create_task(wait_forever())
fourth = loop.create_task(await_named("outside"))
awaited.update(first=first, second=second, outside=outside)
loop.call_soon(loop.stop)
loop.run_forever()
)",
                                     Py_file_input,
                                     globals,
                                     globals);
    ASSERT_NE(stepped, nullptr);
    Py_DECREF(stepped);

    auto* first = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "first"));
    auto* second = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "second"));
    auto* third = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "third"));
    auto* outside = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "outside"));
    auto* fourth = reinterpret_cast<TaskObj*>(PyDict_GetItemString(globals, "fourth"));
    std::vector<TaskObj*> tasks{ first, second, third, fourth, valid_task };
    _PyThreadStateImpl remote_tstate{};
    const auto original_nodes = link_thread_tasks(remote_tstate, tasks);
    thread->tstate_addr = reinterpret_cast<uintptr_t>(&remote_tstate);
    PyThreadState local_tstate{};

    auto all_tasks = get_all_tasks(*thread, echion, &local_tstate);
    auto res = unwind_tasks(*thread, echion, &local_tstate, 10000);

    // Restore CPython's real links before assertions or object destruction can inspect them.
    restore_thread_tasks(tasks, original_nodes);

    // The new Tasks stay pending: cancelling first, second or third would recurse through the cycle without end.

    ASSERT_TRUE(all_tasks);
    std::unordered_map<PyObject*, PyObject*> waiters;
    for (const auto& task_info : *all_tasks) {
        waiters.emplace(task_info->origin, task_info->waiter);
    }
    ASSERT_EQ(waiters.size(), 5);
    EXPECT_EQ(waiters[reinterpret_cast<PyObject*>(first)], reinterpret_cast<PyObject*>(second));
    EXPECT_EQ(waiters[reinterpret_cast<PyObject*>(second)], reinterpret_cast<PyObject*>(first));
    EXPECT_EQ(waiters[reinterpret_cast<PyObject*>(third)], reinterpret_cast<PyObject*>(first));
    EXPECT_EQ(waiters[reinterpret_cast<PyObject*>(fourth)], reinterpret_cast<PyObject*>(outside));
    EXPECT_EQ(waiters[reinterpret_cast<PyObject*>(valid_task)], nullptr);

    // The cycle has no leaf and outside is not in this sample, so only the Task awaiting a Future is sampled.
    ASSERT_TRUE(res);
    ASSERT_EQ(thread->current_tasks.size(), 1);
    EXPECT_EQ(thread->current_tasks[0]->task_id, reinterpret_cast<uintptr_t>(valid_task));
    std::vector<std::string> frame_names;
    for (const auto& frame : thread->current_tasks[0]->stack) {
        auto maybe_name = echion.string_table().lookup(frame.name);
        frame_names.push_back(maybe_name ? maybe_name->get() : "<unknown>");
    }
    EXPECT_EQ(frame_names, (std::vector<std::string>{ "Event.wait", "wait_forever" }));
}
#endif
