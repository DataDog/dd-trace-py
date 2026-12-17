#include "dd_wrapper/include/profiler_stats.hpp"
#include "echion/echion_sampler.h"
#include "echion/greenlets.h"
#include "echion/task_name.h"
#include "sampler.hpp"

#include <gtest/gtest.h>

#include <condition_variable>
#include <cstddef>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <random>
#include <string_view>
#include <thread>
#include <tuple>
#include <unordered_set>

#include <sys/mman.h>
#include <unistd.h>

namespace {

constexpr char STACK_CAPTURE_CONTEXT[] = "StackCaptureContext";

struct StackCaptureContext
{
    EchionSampler* echion;
    FrameStack stack;
    std::optional<UnwindResult> unwind_result;
    size_t max_frames = 2;
};

PyObject*
capture_stack(PyObject* capsule, PyObject* Py_UNUSED(args))
{
    auto* context = static_cast<StackCaptureContext*>(PyCapsule_GetPointer(capsule, STACK_CAPTURE_CONTEXT));
    if (context == nullptr) {
        return nullptr;
    }

    auto unwind_result =
      unwind_python_stack(*context->echion, PyThreadState_Get(), context->stack, context->max_frames);
    if (!unwind_result) {
        PyErr_SetString(PyExc_RuntimeError, "failed to unwind test stack");
        return nullptr;
    }

    context->unwind_result = *unwind_result;
    Py_RETURN_NONE;
}

// (cycle, uninitialised, limit) interpreter walk counts, so a mismatch is reported at the asserting line.
using WalkCounts = std::tuple<size_t, size_t, size_t>;

// Takes the interpreter walk counts recorded since the last call. The counts are process-wide, so a test calls this
// before its first walk to drop the counts of earlier tests.
WalkCounts
take_walk_counts()
{
    using Datadog::ProfilerStats;
    ProfilerStats stats;
    stats.collect_pending();
    return { stats.get(ProfilerStats::Counter::interpreter_walk_cycle_count),
             stats.get(ProfilerStats::Counter::interpreter_walk_uninitialised_count),
             stats.get(ProfilerStats::Counter::interpreter_walk_limit_count) };
}

} // namespace

#if PY_VERSION_HEX >= 0x030e0000
namespace {
InterpreterInfo
interpreter(int64_t id, uint64_t generation)
{
    InterpreterInfo info;
    info.id = id;
    info.code_object_generation = generation;
    return info;
}

struct InterpreterWithAlternateGeneration
{
    PyInterpreterState interpreter{};
    uint64_t generation = 0;
};
} // namespace
#endif

#if defined PL_LINUX
TEST(ThreadInfoCreate, IgnoresNonPthreadPythonThreadId)
{
    // Linux limits TIDs to less than 2^22, so this exercises clock_gettime(EINVAL).
    constexpr unsigned long invalid_native_id = 1UL << 24;
    auto thread = ThreadInfo::create(1, invalid_native_id, "test-thread");

    ASSERT_TRUE(thread);
    EXPECT_EQ((*thread)->thread_id, 1);
    EXPECT_EQ((*thread)->cpu_time, 0);
}
#endif

TEST(SamplingCycleState, GCFrameScopeRestoresPreviousFrame)
{
    EchionSampler echion;
    PyObject outer_frame{};
    PyObject inner_frame{};

    EXPECT_EQ(echion.current_gc_frame(), nullptr);
    {
        auto outer_scope = echion.use_gc_frame(&outer_frame);
        EXPECT_EQ(echion.current_gc_frame(), &outer_frame);
        {
            auto inner_scope = echion.use_gc_frame(&inner_frame);
            EXPECT_EQ(echion.current_gc_frame(), &inner_frame);
        }
        EXPECT_EQ(echion.current_gc_frame(), &outer_frame);
    }
    EXPECT_EQ(echion.current_gc_frame(), nullptr);
}

TEST(SamplingCycleState, UnwindReplacesTaskAndGreenletStacksFromPriorCycle)
{
    EchionSampler echion;
#if defined PL_LINUX
    ThreadInfo thread(1, 1, "test-thread", CLOCK_THREAD_CPUTIME_ID);
#elif defined PL_DARWIN
    ThreadInfo thread(1, 1, "test-thread", mach_thread_self());
#endif
    PyThreadState empty_tstate{};

    thread.current_tasks.push_back(std::make_unique<StackInfo>(TaskName::from_literal("stale-task"), false, 1));
    thread.current_greenlets.push_back(std::make_unique<StackInfo>(TaskName::from_literal("stale-greenlet"), false, 2));

    auto result = thread.unwind(echion, &empty_tstate, 0);
#if PY_VERSION_HEX >= 0x030b0000 && PY_VERSION_HEX < 0x030d0000
    // A null C frame must fail, not masquerade as a successfully unwound empty stack.
    EXPECT_FALSE(result);
    EXPECT_EQ(result.error(), ErrorKind::FrameError);
#else
    EXPECT_TRUE(result);
#endif
    EXPECT_EQ(thread.python_stack_unwind_result.frames_added, 0);

    EXPECT_TRUE(thread.current_tasks.empty());
    EXPECT_TRUE(thread.current_greenlets.empty());
}

TEST(SamplingCycleState, InterpreterLimitCountsOnlyWhenInterpretersRemain)
{
    _set_pid(getpid());
    _PyRuntimeState runtime{};
    std::vector<PyInterpreterState> nodes(257);
    for (size_t i = 0; i < nodes.size(); ++i) {
        // The head is the newest interpreter, so ids decrease along the list to the main interpreter's 0.
        nodes[i].id = static_cast<int64_t>(nodes.size() - 1 - i);
        nodes[i].next = i + 1 < nodes.size() ? &nodes[i + 1] : nullptr;
    }
    std::vector<PyInterpreterState*> visited;
    auto visit = [&](InterpreterInfo& info) { visited.push_back(info.interp); };

    // Exactly as many interpreters as the limit: the walk reaches the end of the list.
    (void)take_walk_counts();
    runtime.interpreters.head = &nodes[1];
    EXPECT_TRUE(for_each_interp(&runtime, visit));
    EXPECT_EQ(visited.size(), 256u);
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 0, 0, 0 }));

    // One interpreter more: the walk stops at the limit and counts it, but the captured interpreters stay valid.
    visited.clear();
    runtime.interpreters.head = &nodes[0];
    EXPECT_TRUE(for_each_interp(&runtime, visit));
    EXPECT_EQ(visited.size(), 256u);
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 0, 0, 1 }));
}

TEST(SamplingCycleState, InterpreterCycleStopsAtFirstRepeatedInterpreter)
{
    _set_pid(getpid());
    _PyRuntimeState runtime{};
    PyInterpreterState first{};
    PyInterpreterState second{};
    first.id = 2;
    second.id = 1;
    first.next = &second;
    second.next = &first;
    runtime.interpreters.head = &first;

    std::vector<PyInterpreterState*> visited;
    (void)take_walk_counts();
    EXPECT_FALSE(for_each_interp(&runtime, [&](InterpreterInfo& info) { visited.push_back(info.interp); }));
    EXPECT_EQ(visited, (std::vector<PyInterpreterState*>{ &first, &second }));
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 1, 0, 0 }));
}

TEST(SamplingCycleState, InterpreterIdNotBelowPreviousStopsWalk)
{
    _set_pid(getpid());
    _PyRuntimeState runtime{};
    PyInterpreterState first{};
    PyInterpreterState second{};
    PyInterpreterState third{};
    first.next = &second;
    second.next = &third;
    runtime.interpreters.head = &first;

    std::vector<PyInterpreterState*> visited;
    auto visit = [&](InterpreterInfo& info) { visited.push_back(info.interp); };

    // Distinct interpreters sharing an id.
    first.id = 2;
    second.id = 2;
    third.id = 1;
    (void)take_walk_counts();
    EXPECT_FALSE(for_each_interp(&runtime, visit));
    EXPECT_EQ(visited, (std::vector<PyInterpreterState*>{ &first }));
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 1, 0, 0 }));

    // An id that increases along the list.
    visited.clear();
    first.id = 2;
    second.id = 1;
    third.id = 3;
    EXPECT_FALSE(for_each_interp(&runtime, visit));
    EXPECT_EQ(visited, (std::vector<PyInterpreterState*>{ &first, &second }));
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 1, 0, 0 }));
}

TEST(SamplingCycleState, InterpreterWithZeroIdAndNextIsSkipped)
{
    _set_pid(getpid());
    _PyRuntimeState runtime{};
    PyInterpreterState initialising{};
    PyInterpreterState older{};
    PyInterpreterState main_interpreter{};
    // A new head whose next store is visible before its id store: id still 0, next already set.
    initialising.next = &older;
    older.id = 1;
    older.next = &main_interpreter;
    runtime.interpreters.head = &initialising;

    std::vector<PyInterpreterState*> visited;
    (void)take_walk_counts();
    EXPECT_FALSE(for_each_interp(&runtime, [&](InterpreterInfo& info) { visited.push_back(info.interp); }));
    EXPECT_EQ(visited, (std::vector<PyInterpreterState*>{ &older, &main_interpreter }));
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 0, 1, 0 }));
}

namespace {
// An interpreter whose next pointer is readable but whose id lies on an inaccessible page.
class InterpreterWithUnreadableId
{
  public:
    explicit InterpreterWithUnreadableId(PyInterpreterState* next)
    {
        static_assert(offsetof(PyInterpreterState, next) + sizeof(PyInterpreterState*) <=
                      offsetof(PyInterpreterState, id));
        const size_t page = static_cast<size_t>(getpagesize());
        const size_t id_offset = offsetof(PyInterpreterState, id);
        readable_size_ = (id_offset + page - 1) / page * page;
        size_ = readable_size_ + (sizeof(PyInterpreterState) - id_offset + page - 1) / page * page;
        pages_ = static_cast<char*>(mmap(nullptr, size_, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0));
        if (pages_ == MAP_FAILED) {
            pages_ = nullptr;
            return;
        }
        address_ = pages_ + readable_size_ - id_offset;
        std::memcpy(address_ + offsetof(PyInterpreterState, next), &next, sizeof(next));
        if (mprotect(pages_ + readable_size_, size_ - readable_size_, PROT_NONE) != 0) {
            address_ = nullptr;
        }
    }

    ~InterpreterWithUnreadableId()
    {
        if (pages_ != nullptr) {
            munmap(pages_, size_);
        }
    }

    InterpreterWithUnreadableId(const InterpreterWithUnreadableId&) = delete;
    InterpreterWithUnreadableId& operator=(const InterpreterWithUnreadableId&) = delete;

    PyInterpreterState* get() const { return reinterpret_cast<PyInterpreterState*>(address_); }

  private:
    char* pages_ = nullptr;
    char* address_ = nullptr;
    size_t readable_size_ = 0;
    size_t size_ = 0;
};
} // namespace

TEST(SamplingCycleState, UnreadableInterpreterIdKeepsPreviousBound)
{
    _set_pid(getpid());
    _PyRuntimeState runtime{};
    PyInterpreterState first{};
    PyInterpreterState last{};
    InterpreterWithUnreadableId unreadable(&last);
    ASSERT_NE(unreadable.get(), nullptr);
    first.id = 2;
    first.next = unreadable.get();
    runtime.interpreters.head = &first;

    std::vector<PyInterpreterState*> visited;
    auto visit = [&](InterpreterInfo& info) { visited.push_back(info.interp); };

    // The walk continues past the unreadable id. The failed read is only counted as a copy_memory error.
    last.id = 1;
    (void)take_walk_counts();
    EXPECT_FALSE(for_each_interp(&runtime, visit));
    EXPECT_EQ(visited, (std::vector<PyInterpreterState*>{ &first, &last }));
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 0, 0, 0 }));

    // The interpreter after it is still checked against the last id that was read.
    visited.clear();
    last.id = 2;
    EXPECT_FALSE(for_each_interp(&runtime, visit));
    EXPECT_EQ(visited, (std::vector<PyInterpreterState*>{ &first }));
    EXPECT_EQ(take_walk_counts(), (WalkCounts{ 1, 0, 0 }));
}

#if PY_VERSION_HEX >= 0x030e0000
TEST(SamplingCycleState, ReadsCodeObjectGenerationFromRuntimeOffset)
{
    _PyRuntimeState runtime{};
    InterpreterWithAlternateGeneration node;
    node.interpreter.id = 1;
    node.generation = 42;
    runtime.interpreters.head = &node.interpreter;
    runtime.debug_offsets.interpreter_state.code_object_generation =
      offsetof(InterpreterWithAlternateGeneration, generation);

    InterpreterInfo result;
    ASSERT_TRUE(for_each_interp(&runtime, [&](InterpreterInfo& info) { result = info; }));
    EXPECT_EQ(result.interp, &node.interpreter);
    EXPECT_EQ(result.code_object_generation, 42);
}

TEST(SamplingCycleState, InterpreterLimitPreservesSamplingAndCacheInvalidation)
{
    _PyRuntimeState runtime{};
    std::vector<InterpreterWithAlternateGeneration> nodes(257);
    for (size_t i = 0; i < nodes.size(); ++i) {
        // The head is the newest interpreter, so ids decrease along the list.
        nodes[i].interpreter.id = static_cast<int64_t>(nodes.size() - 1 - i);
        nodes[i].interpreter.next = i + 1 < nodes.size() ? &nodes[i + 1].interpreter : nullptr;
        nodes[i].generation = 1;
    }
    runtime.interpreters.head = &nodes[0].interpreter;
    runtime.debug_offsets.interpreter_state.code_object_generation =
      offsetof(InterpreterWithAlternateGeneration, generation);

    EchionSampler echion(2);
    constexpr Frame::Key key = 42;
    std::vector<InterpreterInfo> captured;
    auto capture = [&]() {
        captured.clear();
        bool success = for_each_interp(&runtime, [&](InterpreterInfo& info) { captured.push_back(info); });
        EXPECT_TRUE(success);
        EXPECT_EQ(captured.size(), 256);
        return echion.validate_code_object_generations(captured, success);
    };

    ASSERT_TRUE(capture());
    EXPECT_EQ(captured.back().interp, &nodes[255].interpreter);
    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));
    ASSERT_TRUE(capture());
    EXPECT_TRUE(echion.frame_cache().lookup(key));

    nodes[255].generation++;
    ASSERT_TRUE(capture());
    EXPECT_FALSE(echion.frame_cache().lookup(key));

    // The omitted interpreter's generation is not part of the captured snapshot.
    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));
    nodes[256].generation++;
    ASSERT_TRUE(capture());
    EXPECT_TRUE(echion.frame_cache().lookup(key));

    // Changing the captured interpreter IDs invalidates the cache even though the count is unchanged.
    runtime.interpreters.head = &nodes[1].interpreter;
    ASSERT_TRUE(capture());
    EXPECT_EQ(captured.back().interp, &nodes[256].interpreter);
    EXPECT_FALSE(echion.frame_cache().lookup(key));
}

TEST(SamplingCycleState, CodeObjectGenerationInvalidatesFrameIdentityCache)
{
    EchionSampler echion(2);
    constexpr Frame::Key key = 42;

    ASSERT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1), interpreter(2, 1) }, true));
    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));

    EXPECT_TRUE(echion.validate_code_object_generations({ interpreter(2, 1), interpreter(1, 1) }, true));
    EXPECT_TRUE(echion.frame_cache().lookup(key));

    EXPECT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1), interpreter(2, 2) }, true));
    EXPECT_FALSE(echion.frame_cache().lookup(key));

    // Removing an interpreter invalidates, even when another one is added in its place.
    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));
    EXPECT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1), interpreter(3, 2) }, true));
    EXPECT_FALSE(echion.frame_cache().lookup(key));

    // A duplicated entry cannot stand in for a removed interpreter.
    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));
    EXPECT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1), interpreter(1, 1) }, true));
    EXPECT_FALSE(echion.frame_cache().lookup(key));

    // A newly added interpreter has nothing cached yet, so adding one keeps the cache.
    ASSERT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1) }, true));
    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));
    EXPECT_TRUE(echion.validate_code_object_generations({ interpreter(4, 1), interpreter(1, 1) }, true));
    EXPECT_TRUE(echion.frame_cache().lookup(key));

    EXPECT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1) }, true));
    EXPECT_FALSE(echion.frame_cache().lookup(key));

    (void)echion.frame_cache().get_or_insert(key, std::make_unique<Frame>(10));
    EXPECT_FALSE(echion.validate_code_object_generations({ interpreter(1, 1), interpreter(3, 2) }, false));
    EXPECT_FALSE(echion.frame_cache().lookup(key));
}

TEST(SamplingCycleState, CodeObjectGenerationInvalidatesStringIdentityCaches)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    EchionSampler echion(2);
    ASSERT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1) }, true));

    // CPython 3.14 frees a code object's mortal interned co_name with the code object, so a replacement code object
    // can get a different name at the same address. Rewriting a fresh string in place reproduces that reuse.
    constexpr std::string_view old_name = "old_name";
    constexpr std::string_view new_name = "new_name";
    PyObject* name = PyUnicode_New(static_cast<Py_ssize_t>(old_name.size()), 127);
    ASSERT_NE(name, nullptr);
    std::memcpy(PyUnicode_DATA(name), old_name.data(), old_name.size());

    auto old_key = echion.string_table().key(name, StringTag::FuncName);
    ASSERT_TRUE(old_key);
    echion.asyncio_boundary_frame() = BoundaryFrame{ *old_key, *old_key };
    echion.uvloop_boundary_frame() = BoundaryFrame{ *old_key, *old_key };
    std::memcpy(PyUnicode_DATA(name), new_name.data(), new_name.size());

    // Unchanged generations keep the cached strings.
    ASSERT_TRUE(echion.validate_code_object_generations({ interpreter(1, 1) }, true));
    auto cached = echion.string_table().lookup(*old_key);
    ASSERT_TRUE(cached);
    EXPECT_EQ(cached->get(), old_name);
    EXPECT_TRUE(echion.asyncio_boundary_frame());
    EXPECT_TRUE(echion.uvloop_boundary_frame());

    ASSERT_TRUE(echion.validate_code_object_generations({ interpreter(1, 2) }, true));
    EXPECT_FALSE(echion.string_table().lookup(*old_key));
    EXPECT_FALSE(echion.asyncio_boundary_frame());
    EXPECT_FALSE(echion.uvloop_boundary_frame());

    auto new_key = echion.string_table().key(name, StringTag::FuncName);
    ASSERT_TRUE(new_key);
    auto reread = echion.string_table().lookup(*new_key);
    ASSERT_TRUE(reread);
    EXPECT_EQ(reread->get(), new_name);

    auto invalid = echion.string_table().lookup(StringTable::INVALID);
    ASSERT_TRUE(invalid);
    EXPECT_EQ(invalid->get(), "<invalid>");

    Py_DECREF(name);
}
#endif

TEST(StackUnwind, ReportsFramesAndTruncationAtLimit)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    EchionSampler echion;
    StackCaptureContext context{ &echion, {}, std::nullopt };
    PyObject* capsule = PyCapsule_New(&context, STACK_CAPTURE_CONTEXT, nullptr);
    ASSERT_NE(capsule, nullptr);

    static PyMethodDef capture_method = {
        "capture_stack",
        capture_stack,
        METH_NOARGS,
        nullptr,
    };
    PyObject* capture = PyCFunction_NewEx(&capture_method, capsule, nullptr);
    ASSERT_NE(capture, nullptr);

    PyObject* globals = PyDict_New();
    ASSERT_NE(globals, nullptr);
    ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);
    ASSERT_EQ(PyDict_SetItemString(globals, "capture_stack", capture), 0);

    PyObject* result = PyRun_String(R"(
def outer():
    middle()
def middle():
    inner()
def inner():
    capture_stack()
outer()
)",
                                    Py_file_input,
                                    globals,
                                    globals);
    if (result == nullptr) {
        PyErr_Print();
    }
    ASSERT_NE(result, nullptr);
    ASSERT_TRUE(context.unwind_result.has_value());
    EXPECT_EQ(context.stack.size(), 2);
    EXPECT_EQ(context.unwind_result->frames_added, 2);
    EXPECT_EQ(context.unwind_result->truncation, TruncationStatus::Truncated);
    EXPECT_FALSE(context.unwind_result->has_generator_frame);

    Py_DECREF(result);
    Py_DECREF(globals);
    Py_DECREF(capture);
    Py_DECREF(capsule);
}

TEST(StackUnwind, DisabledDetectionRemainsUnknown)
{
    EchionSampler echion;
    FrameStack stack;
    auto result = unwind_frame(echion, nullptr, stack, 1, false);
    EXPECT_EQ(result.frames_added, 0);
    EXPECT_EQ(result.truncation, TruncationStatus::Unknown);

    result = unwind_frame(echion, nullptr, stack, 1, true);
    EXPECT_EQ(result.truncation, TruncationStatus::NotTruncated);
}

#if PY_VERSION_HEX >= 0x030c0000
TEST(StackUnwind, ProbeBudgetExhaustionRemainsUnknown)
{
    _set_pid(getpid());
    EchionSampler echion;
    FrameStack stack;
    std::vector<_PyInterpreterFrame> frames(MAX_STACK_UNWIND_SAFETY_LIMIT + 1);
    for (size_t i = 0; i < frames.size(); i++) {
#if PY_VERSION_HEX >= 0x030e0000
        frames[i].owner = FRAME_OWNED_BY_INTERPRETER;
#else
        frames[i].owner = FRAME_OWNED_BY_CSTACK;
#endif
        frames[i].previous = i + 1 < frames.size() ? &frames[i + 1] : nullptr;
    }

    // Ignored frames do not prove truncation, even when lookahead reaches its safety ceiling.
    std::unordered_set<PyObject*> seen_frames;
    auto result = unwind_frame(echion, reinterpret_cast<PyObject*>(frames.data()), stack, seen_frames, 0, true);
    EXPECT_EQ(seen_frames.size(), MAX_STACK_UNWIND_SAFETY_LIMIT);
    EXPECT_EQ(result.frames_added, 0);
    EXPECT_EQ(result.truncation, TruncationStatus::Unknown);

    // Within the probe budget, the same ignored chain can prove the stack is complete.
    frames[MAX_STACK_UNWIND_SAFETY_LIMIT - 1].previous = nullptr;
    result = unwind_frame(echion, reinterpret_cast<PyObject*>(frames.data()), stack, seen_frames, 0, true);
    EXPECT_EQ(result.truncation, TruncationStatus::NotTruncated);

    result = unwind_frame(echion, reinterpret_cast<PyObject*>(frames.data()), stack, seen_frames, 0, false);
    EXPECT_TRUE(seen_frames.empty());
    EXPECT_EQ(result.truncation, TruncationStatus::Unknown);
}
#endif

TEST(StackUnwind, RunningCoroutineReachesOutermostFrame)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    EchionSampler echion;
    StackCaptureContext context{ &echion, {}, std::nullopt, MAX_STACK_UNWIND_SAFETY_LIMIT };
    PyObject* capsule = PyCapsule_New(&context, STACK_CAPTURE_CONTEXT, nullptr);
    ASSERT_NE(capsule, nullptr);

    static PyMethodDef capture_method = {
        "capture_stack",
        capture_stack,
        METH_NOARGS,
        nullptr,
    };
    PyObject* capture = PyCFunction_NewEx(&capture_method, capsule, nullptr);
    ASSERT_NE(capture, nullptr);

    PyObject* globals = PyDict_New();
    ASSERT_NE(globals, nullptr);
    ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);
    ASSERT_EQ(PyDict_SetItemString(globals, "capture_stack", capture), 0);

    // A running coroutine links to the frame that resumed it, so the walk goes on to the module frame.
    PyObject* result = PyRun_String(R"(
async def running():
    capture_stack()
coro = running()
try:
    coro.send(None)
except StopIteration:
    pass
)",
                                    Py_file_input,
                                    globals,
                                    globals);
    if (result == nullptr) {
        PyErr_Print();
    }
    ASSERT_NE(result, nullptr);
    ASSERT_TRUE(context.unwind_result.has_value());
    EXPECT_EQ(context.stack.size(), 2);
    EXPECT_EQ(context.unwind_result->truncation, TruncationStatus::NotTruncated);
    EXPECT_TRUE(context.unwind_result->has_generator_frame);

    Py_DECREF(result);
    Py_DECREF(globals);
    Py_DECREF(capture);
    Py_DECREF(capsule);
}

TEST(StackUnwind, ChainEndingAtSuspendedCoroutineReportsGeneratorFrame)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    PyObject* globals = PyDict_New();
    ASSERT_NE(globals, nullptr);
    ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);

    PyObject* result = PyRun_String(R"(
import types
@types.coroutine
def suspend():
    yield
async def suspended():
    await suspend()
coro = suspended()
coro.send(None)
)",
                                    Py_file_input,
                                    globals,
                                    globals);
    if (result == nullptr) {
        PyErr_Print();
    }
    ASSERT_NE(result, nullptr);

    PyObject* coro = PyDict_GetItemString(globals, "coro");
    ASSERT_NE(coro, nullptr);
#if PY_VERSION_HEX >= 0x030b0000
    auto* frame_addr = reinterpret_cast<PyObject*>(reinterpret_cast<char*>(coro) + offsetof(PyGenObject, gi_iframe));
#else
    auto* frame_addr = reinterpret_cast<PyObject*>(reinterpret_cast<PyGenObject*>(coro)->gi_frame);
#endif

    // This is what a thread stack walk sees when the coroutine suspends after the walk read its callee: the
    // chain ends at the coroutine frame, before the outermost frame of the thread.
    EchionSampler echion;
    FrameStack stack;
    auto unwind_result = unwind_frame(echion, frame_addr, stack, MAX_STACK_UNWIND_SAFETY_LIMIT, true);
    EXPECT_EQ(unwind_result.frames_added, 1);
    EXPECT_TRUE(unwind_result.has_generator_frame);

    PyObject* close_result = PyObject_CallMethod(coro, "close", nullptr);
    EXPECT_NE(close_result, nullptr);
    Py_XDECREF(close_result);
    Py_DECREF(result);
    Py_DECREF(globals);
}

TEST(StackUnwind, ChainEndingAtUnreadableFrameRemainsUnknown)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    // A frame whose code object cannot be read, like a frame slot reused while the walk ran. copy_memory rejects
    // the zero page without reading it.
    constexpr uintptr_t unreadable_code = 0x800;
#if PY_VERSION_HEX >= 0x030b0000
    _PyInterpreterFrame frame;
    std::memset(&frame, 0, sizeof(frame));
    frame.owner = FRAME_OWNED_BY_THREAD;
    auto* instr = reinterpret_cast<_Py_CODEUNIT*>(unreadable_code + offsetof(PyCodeObject, co_code_adaptive));
#if PY_VERSION_HEX >= 0x030e0000
    frame.f_executable.bits = unreadable_code;
    frame.instr_ptr = instr;
#elif PY_VERSION_HEX >= 0x030d0000
    frame.f_executable = reinterpret_cast<PyObject*>(unreadable_code);
    frame.instr_ptr = instr;
#else
    frame.f_code = reinterpret_cast<PyCodeObject*>(unreadable_code);
    frame.prev_instr = instr;
#endif
#else
    PyFrameObject frame;
    std::memset(&frame, 0, sizeof(frame));
    frame.f_code = reinterpret_cast<PyCodeObject*>(unreadable_code);
#endif

    // The walk ends at the unreadable frame because Frame::read returns no previous frame for it. That does not
    // show the walk reached the outermost frame of the thread.
    EchionSampler echion;
    FrameStack stack;
    auto unwind_result =
      unwind_frame(echion, reinterpret_cast<PyObject*>(&frame), stack, MAX_STACK_UNWIND_SAFETY_LIMIT, true);
    ASSERT_EQ(stack.size(), 1);
    EXPECT_EQ(stack[0].name, StringTable::INVALID);
    EXPECT_EQ(unwind_result.truncation, TruncationStatus::Unknown);
}

TEST(StackUnwind, ReturnedCoroutineFrameReportsGeneratorFrame)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    PyObject* globals = PyDict_New();
    ASSERT_NE(globals, nullptr);
    ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);
    PyObject* result = PyRun_String(R"(
async def returned():
    pass
code = returned.__code__
)",
                                    Py_file_input,
                                    globals,
                                    globals);
    if (result == nullptr) {
        PyErr_Print();
    }
    ASSERT_NE(result, nullptr);
    auto* code = reinterpret_cast<PyCodeObject*>(PyDict_GetItemString(globals, "code"));
    ASSERT_NE(code, nullptr);

    // What a walk reads from a coroutine frame after the coroutine returned: before 3.11, CPython clears the
    // frame's caller and generator links, and only the code object still shows it ran a coroutine.
#if PY_VERSION_HEX >= 0x030b0000
    _PyInterpreterFrame frame;
    std::memset(&frame, 0, sizeof(frame));
    frame.owner = FRAME_OWNED_BY_THREAD;
    auto* instr =
      reinterpret_cast<_Py_CODEUNIT*>(reinterpret_cast<uintptr_t>(code) + offsetof(PyCodeObject, co_code_adaptive));
#if PY_VERSION_HEX >= 0x030e0000
    frame.f_executable.bits = reinterpret_cast<uintptr_t>(code);
    frame.instr_ptr = instr;
#elif PY_VERSION_HEX >= 0x030d0000
    frame.f_executable = reinterpret_cast<PyObject*>(code);
    frame.instr_ptr = instr;
#else
    frame.f_code = code;
    frame.prev_instr = instr;
#endif
#else
    PyFrameObject frame;
    std::memset(&frame, 0, sizeof(frame));
    frame.f_code = code;
#endif

    EchionSampler echion;
    FrameStack stack;
    auto unwind_result =
      unwind_frame(echion, reinterpret_cast<PyObject*>(&frame), stack, MAX_STACK_UNWIND_SAFETY_LIMIT, true);
    ASSERT_EQ(stack.size(), 1);
    EXPECT_EQ(unwind_result.truncation, TruncationStatus::NotTruncated);
    EXPECT_TRUE(unwind_result.has_generator_frame);

    Py_DECREF(result);
    Py_DECREF(globals);
}

namespace {

// The parent of child, or 0 if it has none. The caller must hold greenlet_info_map_lock.
GreenletInfo::ID
greenlet_parent(EchionSampler& echion, GreenletInfo::ID child)
{
    auto link = echion.greenlet_parent_map().find(child);
    return link != echion.greenlet_parent_map().end() ? link->second : 0;
}

// The greenlets linked to parent, or none if it is not a parent. The caller must hold greenlet_info_map_lock.
std::unordered_set<GreenletInfo::ID>
greenlet_children(EchionSampler& echion, GreenletInfo::ID parent)
{
    auto children = echion.greenlet_children_map().find(parent);
    return children != echion.greenlet_children_map().end() ? children->second : std::unordered_set<GreenletInfo::ID>{};
}

} // namespace

TEST(SamplingCycleState, GreenletSwitchPreservesLinkedParentFrame)
{
    constexpr GreenletInfo::ID child_id = 101;
    constexpr GreenletInfo::ID parent_id = 102;
    PyObject child_suspended_frame{};
    PyObject parent_suspended_frame{};
    PyObject running_frame{};

    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    sampler.track_greenlet(child_id, TaskName::from_literal("child"), &running_frame);
    sampler.track_greenlet(parent_id, TaskName::from_literal("parent"), &parent_suspended_frame);
    sampler.link_greenlets(child_id, parent_id);

    // The parent waits for its child, so it keeps its frame when the child switches to it.
    sampler.record_greenlet_switch(child_id, &child_suspended_frame, parent_id, &running_frame);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_EQ(echion.greenlet_info_map().at(child_id)->frame, &child_suspended_frame);
        EXPECT_EQ(echion.greenlet_info_map().at(parent_id)->frame, &parent_suspended_frame);
    }

    // The child is not a parent, so it takes the target frame.
    sampler.record_greenlet_switch(parent_id, &parent_suspended_frame, child_id, &running_frame);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_EQ(echion.greenlet_info_map().at(child_id)->frame, &running_frame);
    }

    // Once its child is gone, the parent is no longer one.
    sampler.untrack_greenlet(child_id);
    sampler.record_greenlet_switch(child_id, &child_suspended_frame, parent_id, &running_frame);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_EQ(echion.greenlet_info_map().at(parent_id)->frame, &running_frame);
    }
    sampler.untrack_greenlet(parent_id);
}

TEST(SamplingCycleState, GreenletLinksRecordEachTrackedChildOnce)
{
    constexpr GreenletInfo::ID child_id = 201;
    constexpr GreenletInfo::ID other_child_id = 202;
    constexpr GreenletInfo::ID untracked_child_id = 203;
    constexpr GreenletInfo::ID parent_id = 204;
    constexpr GreenletInfo::ID old_parent_id = 205;
    constexpr GreenletInfo::ID old_parent_child_id = 206;

    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    for (GreenletInfo::ID id : { child_id, other_child_id, parent_id, old_parent_id, old_parent_child_id }) {
        sampler.track_greenlet(id, TaskName::from_literal("greenlet"), nullptr);
    }

    // Only untrack_greenlet removes links, so a greenlet that is not tracked (e.g. a finished one) is not linked.
    sampler.link_greenlets(untracked_child_id, parent_id);
    // A greenlet joined again (e.g. after a join timed out) moves to its new parent, and is recorded once.
    sampler.link_greenlets(child_id, old_parent_id);
    sampler.link_greenlets(old_parent_child_id, old_parent_id);
    sampler.link_greenlets(child_id, parent_id);
    sampler.link_greenlets(child_id, parent_id);
    sampler.link_greenlets(other_child_id, parent_id);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_FALSE(echion.greenlet_parent_map().contains(untracked_child_id));
        EXPECT_EQ(greenlet_parent(echion, child_id), parent_id);
        EXPECT_EQ(greenlet_parent(echion, other_child_id), parent_id);
        EXPECT_EQ(greenlet_children(echion, parent_id),
                  (std::unordered_set<GreenletInfo::ID>{ child_id, other_child_id }));
        EXPECT_EQ(greenlet_children(echion, old_parent_id),
                  std::unordered_set<GreenletInfo::ID>{ old_parent_child_id });
    }

    // A finished child is no longer a child of its parent.
    sampler.untrack_greenlet(other_child_id);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_FALSE(echion.greenlet_parent_map().contains(other_child_id));
        EXPECT_EQ(greenlet_children(echion, parent_id), std::unordered_set<GreenletInfo::ID>{ child_id });
    }

    // A parent can finish before its children (e.g. its join timed out): their links to it go too, and only theirs.
    sampler.untrack_greenlet(parent_id);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_FALSE(echion.greenlet_parent_map().contains(child_id));
        EXPECT_FALSE(echion.greenlet_children_map().contains(parent_id));
        EXPECT_EQ(greenlet_parent(echion, old_parent_child_id), old_parent_id);
        EXPECT_EQ(greenlet_children(echion, old_parent_id),
                  std::unordered_set<GreenletInfo::ID>{ old_parent_child_id });
    }

    sampler.untrack_greenlet(child_id);
    sampler.untrack_greenlet(old_parent_id);
    sampler.untrack_greenlet(old_parent_child_id);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_TRUE(echion.greenlet_parent_map().empty());
        EXPECT_TRUE(echion.greenlet_children_map().empty());
    }
}

namespace {

// The IDs of the greenlets selected by an uncapped snapshot of the thread native_id. Expects a running leaf, if any,
// to come first.
std::unordered_set<GreenletInfo::ID>
greenlet_snapshot_leaves(EchionSampler& echion, unsigned long native_id)
{
    const unsigned int max_tasks = echion.max_tasks_per_sample();
    echion.set_max_tasks_per_sample(0);
    auto snapshots = snapshot_greenlets(echion, native_id);
    echion.set_max_tasks_per_sample(max_tasks);

    EXPECT_EQ(snapshots.n_leaves, snapshots.selected.size());
    std::unordered_set<GreenletInfo::ID> ids;
    for (const auto& snap : snapshots.selected) {
        EXPECT_TRUE(ids.insert(snap.greenlet_id).second) << "duplicate leaf " << snap.greenlet_id;
        if (snap.frame == Py_None) {
            EXPECT_EQ(snapshots.selected[0].frame, Py_None) << "running leaf " << snap.greenlet_id << " is not first";
        }
    }
    return ids;
}

} // namespace

TEST(SamplingCycleState, GreenletSnapshotSelectsTheLeavesOfItsThread)
{
    constexpr GreenletInfo::ID parent_id = 301;
    constexpr GreenletInfo::ID child_id = 302;
    constexpr GreenletInfo::ID other_thread_id = 303;
    PyObject suspended_frame{};

    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    const unsigned long native_id = PyThread_get_thread_native_id();
    sampler.track_greenlet(parent_id, TaskName::from_literal("parent"), &suspended_frame);
    sampler.track_greenlet(child_id, TaskName::from_literal("child"), &suspended_frame);
    std::thread([&] {
        sampler.track_greenlet(other_thread_id, TaskName::from_literal("other"), &suspended_frame);
    }).join();

    // The greenlet tracked by the other thread runs there.
    EXPECT_EQ(greenlet_snapshot_leaves(echion, native_id),
              (std::unordered_set<GreenletInfo::ID>{ parent_id, child_id }));

    // A greenlet with children is not a leaf, even when one of them switches to it.
    sampler.link_greenlets(child_id, parent_id);
    EXPECT_EQ(greenlet_snapshot_leaves(echion, native_id), std::unordered_set<GreenletInfo::ID>{ child_id });
    sampler.record_greenlet_switch(child_id, &suspended_frame, parent_id, Py_None);
    EXPECT_EQ(greenlet_snapshot_leaves(echion, native_id), std::unordered_set<GreenletInfo::ID>{ child_id });

    // A finished greenlet is not a leaf, and its parent is a leaf again once it is untracked.
    sampler.record_greenlet_switch(parent_id, &suspended_frame, child_id, Py_None);
    sampler.record_greenlet_switch(child_id, FRAME_NOT_SET, parent_id, Py_None);
    EXPECT_TRUE(greenlet_snapshot_leaves(echion, native_id).empty());
    sampler.untrack_greenlet(child_id);
    EXPECT_EQ(greenlet_snapshot_leaves(echion, native_id), std::unordered_set<GreenletInfo::ID>{ parent_id });

    sampler.untrack_greenlet(parent_id);
    sampler.untrack_greenlet(other_thread_id);
    EXPECT_TRUE(greenlet_snapshot_leaves(echion, native_id).empty());
}

namespace {

// Runs functions on a second native thread, one at a time, while the caller waits.
class OtherNativeThread
{
  public:
    ~OtherNativeThread()
    {
        run(nullptr);
        thread_.join();
    }

    void run(std::function<void()> fn)
    {
        std::unique_lock<std::mutex> lock(mutex_);
        fn_ = std::move(fn);
        pending_ = true;
        cv_.notify_all();
        cv_.wait(lock, [this] { return !pending_; });
    }

  private:
    void loop()
    {
        std::unique_lock<std::mutex> lock(mutex_);
        for (bool stop = false; !stop;) {
            cv_.wait(lock, [this] { return pending_; });
            stop = fn_ == nullptr;
            if (!stop) {
                fn_();
            }
            pending_ = false;
            cv_.notify_all();
        }
    }

    std::mutex mutex_;
    std::condition_variable cv_;
    std::function<void()> fn_;
    bool pending_ = false;
    // Last, so that it starts after the other members are initialized.
    std::thread thread_{ [this] { loop(); } };
};

} // namespace

// The snapshot selects from leaf lists that the Sampler updates on every change to the greenlet maps. After each of a
// random sequence of changes, including greenlet IDs reused on another thread, the lists must match a scan of the
// maps.
TEST(SamplingCycleState, GreenletLeafListsMatchTheGreenletMaps)
{
    constexpr GreenletInfo::ID first_id = 401;
    constexpr GreenletInfo::ID n_ids = 12;
    PyObject frames[2]{};
    PyObject* const frame_choices[] = { FRAME_NOT_SET, Py_None, &frames[0], &frames[1] };

    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    OtherNativeThread other_thread;
    const unsigned long native_id = PyThread_get_thread_native_id();
    unsigned long other_native_id = 0;
    other_thread.run([&] { other_native_id = PyThread_get_thread_native_id(); });
    // The native ID of the thread that last tracked each tracked greenlet.
    std::map<GreenletInfo::ID, unsigned long> greenlet_threads;

    std::minstd_rand rng(54321);
    auto random_id = [&] { return first_id + std::uniform_int_distribution<GreenletInfo::ID>(0, n_ids - 1)(rng); };
    auto random_frame = [&] { return frame_choices[std::uniform_int_distribution<size_t>(0, 3)(rng)]; };
    for (int step = 0; step < 2000; step++) {
        const GreenletInfo::ID id = random_id();
        const GreenletInfo::ID other_id = random_id();
        switch (std::uniform_int_distribution<int>(0, 4)(rng)) {
            case 0: {
                PyObject* frame = random_frame();
                auto track = [&] { sampler.track_greenlet(id, TaskName::from_literal("greenlet"), frame); };
                if (std::uniform_int_distribution<int>(0, 1)(rng) == 0) {
                    track();
                    greenlet_threads[id] = native_id;
                } else {
                    other_thread.run(track);
                    greenlet_threads[id] = other_native_id;
                }
                break;
            }
            case 1:
                sampler.untrack_greenlet(id);
                greenlet_threads.erase(id);
                break;
            case 2:
                if (id != other_id) {
                    sampler.link_greenlets(id, other_id);
                }
                break;
            default:
                sampler.record_greenlet_switch(id, random_frame(), other_id, random_frame());
                break;
        }

        for (unsigned long thread_id : { native_id, other_native_id }) {
            std::unordered_set<GreenletInfo::ID> expected;
            {
                std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
                for (const auto& [greenlet_id, greenlet] : echion.greenlet_info_map()) {
                    auto owner = greenlet_threads.find(greenlet_id);
                    if (owner != greenlet_threads.end() && owner->second == thread_id &&
                        greenlet->frame != FRAME_NOT_SET && !echion.greenlet_children_map().contains(greenlet_id)) {
                        expected.insert(greenlet_id);
                    }
                }
            }
            ASSERT_EQ(greenlet_snapshot_leaves(echion, thread_id), expected) << "step " << step;
        }
    }

    for (GreenletInfo::ID id = first_id; id < first_id + n_ids; id++) {
        sampler.untrack_greenlet(id);
    }
    EXPECT_TRUE(greenlet_snapshot_leaves(echion, native_id).empty());
    EXPECT_TRUE(greenlet_snapshot_leaves(echion, other_native_id).empty());
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_TRUE(echion.greenlet_parent_map().empty());
        EXPECT_TRUE(echion.greenlet_children_map().empty());
    }
}
