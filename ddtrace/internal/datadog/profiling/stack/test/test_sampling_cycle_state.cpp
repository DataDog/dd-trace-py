#include "dd_wrapper/include/profiler_stats.hpp"
#include "echion/echion_sampler.h"
#include "echion/task_name.h"
#include "sampler.hpp"

#include <gtest/gtest.h>

#include <chrono>
#include <cstddef>
#include <cstring>
#include <functional>
#include <future>
#include <memory>
#include <optional>
#include <string_view>
#include <thread>
#include <tuple>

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

TEST(SamplingCycleState, GreenletSwitchPreservesLinkedParentFrame)
{
    constexpr GreenletInfo::ID child_id = 101;
    constexpr GreenletInfo::ID parent_id = 102;
    PyObject child_running_frame{};
    PyObject child_suspended_frame{};
    PyObject parent_suspended_frame{};
    PyObject parent_resumed_frame{};

    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        auto& greenlets = echion.greenlet_info_map();
        greenlets.emplace(
          child_id, std::make_unique<GreenletInfo>(child_id, &child_running_frame, TaskName::from_literal("child")));
        greenlets.emplace(
          parent_id,
          std::make_unique<GreenletInfo>(parent_id, &parent_suspended_frame, TaskName::from_literal("parent")));
    }
    sampler.link_greenlets(parent_id, child_id);

    sampler.record_greenlet_switch(child_id, &child_suspended_frame, parent_id, &parent_resumed_frame, false);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_EQ(echion.greenlet_parent_map().at(child_id), parent_id);
        EXPECT_EQ(echion.greenlet_info_map().at(child_id)->frame, &child_suspended_frame);
        EXPECT_EQ(echion.greenlet_info_map().at(parent_id)->frame, &parent_suspended_frame);
    }

    sampler.record_greenlet_switch(child_id, &child_running_frame, parent_id, &parent_resumed_frame, true);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_EQ(echion.greenlet_info_map().at(child_id)->frame, &child_running_frame);
        EXPECT_EQ(echion.greenlet_info_map().at(parent_id)->frame, &parent_resumed_frame);
        echion.greenlet_info_map().erase(child_id);
        echion.greenlet_info_map().erase(parent_id);
        echion.greenlet_parent_map().erase(child_id);
    }
}

TEST(SamplingCycleState, GreenletLinksOnlyTrackedChildren)
{
    constexpr GreenletInfo::ID child_id = 201;
    constexpr GreenletInfo::ID untracked_child_id = 202;
    constexpr GreenletInfo::ID parent_id = 203;
    PyObject child_frame{};

    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    sampler.track_greenlet(child_id, TaskName::from_literal("child"), &child_frame);

    sampler.link_greenlets(parent_id, untracked_child_id);
    sampler.link_greenlets(parent_id, child_id);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        auto& parent_map = echion.greenlet_parent_map();
        EXPECT_FALSE(parent_map.contains(untracked_child_id));
        auto link = parent_map.find(child_id);
        EXPECT_EQ(link != parent_map.end() ? link->second : 0, parent_id);
    }

    sampler.unlink_greenlet(child_id);
    {
        std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
        EXPECT_FALSE(echion.greenlet_parent_map().contains(child_id));
    }
    sampler.untrack_greenlet(child_id);
}

namespace {

constexpr auto THREAD_HOOK_TIMEOUT = std::chrono::seconds(5);

// Samples a fake interpreter whose only thread is thread_id with for_each_thread on another thread. The callback
// signals started, waits for finish (called by the destructor at the latest), then runs sample.
class BlockedThreadSample
{
  public:
    BlockedThreadSample(EchionSampler& echion,
                        uintptr_t thread_id,
                        std::function<void(PyThreadState*, ThreadInfo&)> sample)
    {
        tstate_.thread_id = thread_id;
        interp_.tstate_head = &tstate_;
        auto started = started_.get_future();
        auto finish = finish_.get_future().share();
        sampling_thread_ = std::thread([this, &echion, finish, sample = std::move(sample)] {
            for_each_thread(echion, interp_, [&](PyThreadState* tstate, ThreadInfo& thread) {
                started_.set_value();
                finish.wait();
                sample(tstate, thread);
            });
        });
        is_started_ = started.wait_for(THREAD_HOOK_TIMEOUT) == std::future_status::ready;
    }

    ~BlockedThreadSample() { finish(); }

    bool is_started() const { return is_started_; }

    void finish()
    {
        if (sampling_thread_.joinable()) {
            finish_.set_value();
            sampling_thread_.join();
        }
    }

  private:
    PyThreadState tstate_{};
    InterpreterInfo interp_{};
    std::promise<void> started_;
    std::promise<void> finish_;
    bool is_started_ = false;
    std::thread sampling_thread_;
};

} // namespace

TEST(ThreadInfoMapLock, ThreadHooksDoNotWaitForThreadSample)
{
    _set_pid(getpid());
    constexpr uintptr_t sampled_thread_id = 0x5a0001;
    constexpr uintptr_t new_thread_id = 0x5a0002;
    Datadog::Sampler& sampler = Datadog::Sampler::get();
    sampler.register_thread(sampled_thread_id, getpid(), "sampled");

    bool sampled_using_uvloop = true;
    BlockedThreadSample sample(sampler.get_echion(), sampled_thread_id, [&](PyThreadState*, ThreadInfo& thread) {
        sampled_using_uvloop = thread.using_uvloop;
    });
    ASSERT_TRUE(sample.is_started());

    auto hooks = std::async(std::launch::async, [&] {
        sampler.set_uvloop_mode(sampled_thread_id, true);
        sampler.register_thread(new_thread_id, getpid(), "new");
    });
    EXPECT_EQ(hooks.wait_for(THREAD_HOOK_TIMEOUT), std::future_status::ready)
      << "the thread hooks waited for the thread sample to end";
    sample.finish();
    hooks.wait();

    // The sample uses the value set before it started.
    EXPECT_FALSE(sampled_using_uvloop);
    sampler.unregister_thread(sampled_thread_id);
    sampler.unregister_thread(new_thread_id);
}

TEST(ThreadInfoMapLock, UnregisterDuringThreadSample)
{
    _set_pid(getpid());
    constexpr uintptr_t sampled_thread_id = 0x5a0003;
    Datadog::Sampler& sampler = Datadog::Sampler::get();
    EchionSampler& echion = sampler.get_echion();
    sampler.register_thread(sampled_thread_id, getpid(), "sampled");

    std::optional<uintptr_t> sampled_id;
    BlockedThreadSample sample(echion, sampled_thread_id, [&](PyThreadState* tstate, ThreadInfo& thread) {
        (void)thread.unwind(echion, tstate, 0);
        sampled_id = thread.thread_id;
    });
    ASSERT_TRUE(sample.is_started());

    auto unregister = std::async(std::launch::async, [&] { sampler.unregister_thread(sampled_thread_id); });
    EXPECT_EQ(unregister.wait_for(THREAD_HOOK_TIMEOUT), std::future_status::ready)
      << "unregister_thread waited for the thread sample to end";
    sample.finish();
    unregister.wait();

    EXPECT_EQ(sampled_id, sampled_thread_id);
    const std::lock_guard<std::mutex> guard(echion.thread_info_map_lock());
    EXPECT_EQ(echion.thread_info_map().count(sampled_thread_id), 0u);
}
