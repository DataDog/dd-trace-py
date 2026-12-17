#include <echion/echion_sampler.h>
#include <echion/tasks.h>

#include <echion/long.h>

#include <array>
#include <stack>
#include <utility>
#include <vector>

namespace {
Result<TaskName>
read_task_name(PyObject* task_name)
{
#if PY_VERSION_HEX >= 0x030c0000
    // CPython stores the default asyncio task name as a PyLong and formats
    // "Task-N" lazily. Keep the integer in the task snapshot and format the
    // label only when rendering the sample, instead of adding high-cardinality
    // default names to the global StringTable.
    auto maybe_long = pylong_to_llong(task_name);
    if (maybe_long) {
        return TaskName::from_asyncio_task_id(static_cast<std::uint64_t>(*maybe_long));
    }
#endif

    auto maybe_unicode = pyunicode_to_utf8(task_name);
    if (!maybe_unicode) {
        return ErrorKind::PyUnicodeError;
    }

    return TaskName::from_literal(std::move(*maybe_unicode));
}
} // namespace

Result<GenInfo::Ptr>
GenInfo::create(PyObject* gen_addr)
{
    return create_impl(gen_addr);
}

Result<GenInfo::Ptr>
GenInfo::create_impl(PyObject* gen_addr)
{
    // Each node records the coroutine address, its frame address, and the fields
    // needed to compute is_running for the leaf of the await chain.
    struct Node
    {
        PyObject* origin;
        PyObject* frame;
#if PY_VERSION_HEX >= 0x030b0000
        int8_t gi_frame_state;
#elif PY_VERSION_HEX >= 0x030a0000
        bool frame_is_executing;
#else
        int gi_running;
#endif
    };
    static_assert(sizeof(Node) * MAX_RECURSION_DEPTH <= static_cast<size_t>(10) * 1024,
                  "Node array too large (max 10KB)");
    std::array<Node, MAX_RECURSION_DEPTH> chain;
    size_t chain_size = 0;
    bool chain_cut = false;

    PyObject* cur = gen_addr;
    // Each coroutine can be reached through one PyAsyncGenASend wrapper, and one more coroutine is looked at to
    // tell a chain that fills the array from one that does not fit.
    for (size_t step = 0; step < 2 * (MAX_RECURSION_DEPTH + 1); ++step) {
        PyGenObject gen;
        if (copy_type(cur, gen)) {
            break;
        }

        // PyAsyncGenASend is a transparent wrapper: follow its ags_gen pointer
        // without adding a node to the chain.
        if (PyAsyncGenASend_CheckExact(&gen)) {
            static_assert(
              sizeof(PyAsyncGenASend) <= sizeof(PyGenObject),
              "PyAsyncGenASend must be smaller than PyGenObject in order for copy_type to have copied enough data.");
            PyAsyncGenASend* asend = reinterpret_cast<PyAsyncGenASend*>(&gen);
            cur = reinterpret_cast<PyObject*>(asend->ags_gen);
            continue;
        }

        if (!PyCoro_CheckExact(&gen) && !PyAsyncGen_CheckExact(&gen)) {
            break;
        }

#if PY_VERSION_HEX >= 0x030b0000
        auto gen_frame =
          (gen.gi_frame_state == FRAME_CLEARED)
            ? NULL
            : reinterpret_cast<PyObject*>(reinterpret_cast<char*>(cur) + offsetof(PyGenObject, gi_iframe));
#else
        auto gen_frame = reinterpret_cast<PyObject*>(gen.gi_frame);
#endif

        PyFrameObject f;
        if (copy_type(gen_frame, f)) {
            break;
        }

        if (chain_size == MAX_RECURSION_DEPTH) {
            chain_cut = true;
            break;
        }

        PyObject* yf = (gen_frame != NULL ? PyGen_yf(&gen, gen_frame) : NULL);

        Node node;
        node.origin = cur;
        node.frame = gen_frame;
#if PY_VERSION_HEX >= 0x030b0000
        node.gi_frame_state = gen.gi_frame_state;
#elif PY_VERSION_HEX >= 0x030a0000
        node.frame_is_executing = (gen_frame != NULL) && _PyFrame_IsExecuting(&f);
#else
        node.gi_running = gen.gi_running;
#endif
        chain[chain_size++] = node;

        if (yf == NULL || yf == cur) {
            break;
        }
        cur = yf;
    }

    if (chain_size == 0) {
        return ErrorKind::GenInfoError;
    }

    // is_running propagates from the leaf (deepest awaited coroutine) all the way
    // up to the root: each coroutine that is awaiting another one is "running" iff
    // the coroutine it awaits is running.
    bool chain_is_running = false;
    {
        const auto& leaf = chain[chain_size - 1];
#if PY_VERSION_HEX >= 0x030b0000
        chain_is_running = (leaf.gi_frame_state == FRAME_EXECUTING);
#elif PY_VERSION_HEX >= 0x030a0000
        chain_is_running = leaf.frame_is_executing;
#else
        chain_is_running = (leaf.gi_running != 0);
#endif
    }

    // Build the GenInfo linked list from the leaf back to the root.
    GenInfo::Ptr result = nullptr;
    for (size_t i = chain_size; i > 0; --i) {
        const auto& node = chain[i - 1];
        result = std::make_unique<GenInfo>(node.origin, node.frame, std::move(result), chain_is_running);
    }
    result->chain_cut = chain_cut;

    return result;
}

// ----------------------------------------------------------------------------
Result<TaskInfo::Ptr>
TaskInfo::create(EchionSampler& echion, TaskObj* task_addr)
{
    return create_impl(echion, task_addr, 0);
}

Result<TaskInfo::Ptr>
TaskInfo::create_impl(EchionSampler& echion, TaskObj* task_addr, size_t recursion_depth)
{
    if (recursion_depth > MAX_RECURSION_DEPTH) {
        return ErrorKind::TaskInfoError;
    }

    TaskObj task;
    if (copy_type(task_addr, task)) {
        return ErrorKind::TaskInfoError;
    }

    auto maybe_coro = GenInfo::create(task.task_coro);
    if (!maybe_coro) {
        return ErrorKind::TaskInfoGeneratorError;
    }

    auto maybe_name = read_task_name(task.task_name);
    if (!maybe_name) {
        return ErrorKind::TaskInfoError;
    }

    auto task_name = std::move(*maybe_name);
    auto task_loop = task.task_loop;

    TaskInfo::Ptr task_waiter = nullptr;
    if (task.task_fut_waiter) {
        auto maybe_waiter =
          TaskInfo::create_impl(echion, reinterpret_cast<TaskObj*>(task.task_fut_waiter), recursion_depth + 1);
        if (maybe_waiter) {
            task_waiter = std::move(*maybe_waiter);
        }
    }

    return std::make_unique<TaskInfo>(reinterpret_cast<PyObject*>(task_addr),
                                      task_loop,
                                      std::move(*maybe_coro),
                                      std::move(task_name),
                                      std::move(task_waiter));
}

// When uvloop.run() is used, the top-level Task contains a wrapper coroutine
// named "run.<locals>.wrapper" that just validates the loop type and awaits the user's main
// coroutine. We skip this frame to keep the stack clean and consistent with regular asyncio.
bool
is_uvloop_wrapper_frame(EchionSampler& echion, bool using_uvloop, const Frame& frame)
{
    if (!using_uvloop) {
        return false;
    }

    auto maybe_name = echion.string_table().lookup(frame.name);
    if (!maybe_name) {
        return false;
    }
    const auto& frame_name = maybe_name->get();

#if PY_VERSION_HEX >= 0x030b0000
    // Python 3.11+: qualified name includes the enclosing function
    constexpr std::string_view wrapper_name = "run.<locals>.wrapper";
    return frame_name == wrapper_name;
#else
    // Python < 3.11: just check for "wrapper" in uvloop/__init__.py
    constexpr std::string_view uvloop_init_py = "uvloop/__init__.py";
    constexpr std::string_view wrapper = "wrapper";
    auto maybe_filename = echion.string_table().lookup(frame.filename);
    if (!maybe_filename) {
        return false;
    }
    const auto& filename = maybe_filename->get();
    auto is_uvloop = filename.size() >= uvloop_init_py.size() &&
                     filename.rfind(uvloop_init_py) == filename.size() - uvloop_init_py.size();
    return is_uvloop && (frame_name == wrapper);
#endif
}

UnwindResult
TaskInfo::unwind(EchionSampler& echion, FrameStack& stack, bool using_uvloop, size_t max_depth)
{
    // TODO: Check for running task.
    (void)echion;

    // Use a vector-based std::stack as we only push_back/pop_back
    std::stack<PyObject*, std::vector<PyObject*>> coro_frames;

    // Unwind the coro chain
    size_t coro_chain_depth = 0;
    for (auto py_coro = this->coro.get(); py_coro != NULL; py_coro = py_coro->await.get()) {
        coro_chain_depth++;
        if (coro_chain_depth > MAX_RECURSION_DEPTH) {
            break;
        }

        if (py_coro->frame != NULL) {
            coro_frames.push(py_coro->frame);
        }
    }

    // Total number of frames added to the Stack
    size_t count = 0;
    const size_t initial_stack_size = stack.size();

    // Unwind the coro frames
    while (!coro_frames.empty() && count < max_depth) {
        PyObject* frame = coro_frames.top();
        coro_frames.pop();

        // We only need the single Task frame from each coroutine, not the full Python stack (which we already have
        // from the Thread Stack).
        // For a running Task, unwind_frame would also yield the asyncio runtime frames "on top"
        // of the Task frame, but we would discard those anyway. Limiting to 1 frame avoids walking
        // the Frame chain unnecessarily.
        // A coroutine that triggers a collection itself (e.g. by calling gc.collect) is both the
        // interpreter's on-CPU frame and a Task frame. unwind_tasks substitutes these frames for
        // their python_stack counterparts, so the marker has to be carried here as well.
        auto frame_unwind_result = unwind_frame(echion, frame, stack, echion.seen_frames_scratch(), 1, false, nullptr);
        assert(frame_unwind_result.frames_added <= 1 &&
               "expected exactly 1 frame to be unwound (or 0 in case of an error)");

        // The coroutine chain was read before its frames, so a frame that can't be read means the chain changed in
        // between, for example because the Task resumed and its inner coroutines completed. The frames read so far
        // no longer belong to a consistent stack, so leave out all of this Task's coroutine frames rather than
        // report a partial chain.
        if (frame_unwind_result.frames_added == 0) {
            stack.erase(stack.begin() + static_cast<std::ptrdiff_t>(initial_stack_size), stack.end());
            return UnwindResult::Unknown();
        }

        // Skip the uvloop wrapper frame if present (only at the outermost level of the top-level Task)
        if (!stack.empty() && is_uvloop_wrapper_frame(echion, using_uvloop, stack.back())) {
            stack.pop_back();
            continue;
        }

        count += 1;
    }

    // The frames left over are not read, so a uvloop wrapper frame among them still counts as an omitted frame.
    const bool truncated = !coro_frames.empty() || (this->coro != nullptr && this->coro->chain_cut);
    return UnwindResult{ count, truncated ? TruncationStatus::Truncated : TruncationStatus::NotTruncated };
}
