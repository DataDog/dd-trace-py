#include <echion/state.h>
#include <echion/tasks.h>
#include <echion/threads.h>

#include "cpu_timer.hpp"

#include <echion/echion_sampler.h>

#include "dd_wrapper/include/defer.hpp"

#include <algorithm>
#include <limits>
#include <optional>
#include <random>
#include <string_view>

void
ThreadInfo::reset_cycle_state() noexcept
{
    current_tasks.clear();
    current_greenlets.clear();
}

Result<void>
ThreadInfo::unwind(EchionSampler& echion, PyThreadState* tstate, microsecond_t wall_time_us)
{
    // This entry reset is a precondition for a new snapshot: never append to logical state from an earlier cycle.
    reset_cycle_state();

    // Asyncio stitching needs the root-side event-loop boundary and overlap
    // metadata, so preserve Echion's existing discovery depth for task-aware
    // stacks. Non-task thread stacks can stop at the configured reporting limit.
    const size_t max_frames = asyncio_loop ? MAX_STACK_UNWIND_SAFETY_LIMIT : echion.stack_max_frames();
    python_stack_unwind_result = UnwindResult::Unknown();
    // Mark before unwinding so a failed stack copy is not reported as a missing tracked loop.
    if (asyncio_loop) {
        echion.mark_asyncio_loop_tracked();
    }
    auto frame_unwind_result = unwind_python_stack(echion, tstate, python_stack, max_frames);
    if (!frame_unwind_result) {
        return frame_unwind_result.error();
    }
    python_stack_unwind_result = *frame_unwind_result;

    if (asyncio_loop) {
        // unwind_tasks returns a [[nodiscard]] Result<void>.
        // We cast it to void to ignore failures.
        (void)unwind_tasks(echion, tstate, wall_time_us);
    } else {
        // We make the assumption that gevent and asyncio are not mixed
        // together to keep the logic here simple. We can always revisit this
        // should there be a substantial demand for it.
        unwind_greenlets(echion, tstate, native_id, wall_time_us);
    }
    return Result<void>::ok();
}

// ----------------------------------------------------------------------------
size_t
ThreadInfo::find_upper_python_stack_size(EchionSampler& echion) const
{
    // Defaults to the full Python stack size (and updated if we find the boundary frame)
    size_t upper_python_stack_size = python_stack.size();

    // Check if the Python stack contains the asyncio boundary frame.
    // For regular asyncio, this is "Handle._run" from asyncio/events.py.
    // For uvloop, this is "Runner.run" from asyncio/runners.py (uvloop uses asyncio.Runner internally).
    // To avoid having to do string comparisons every time we unwind Tasks, we memoize the interned
    // name and filename of the boundary Frame the first time we identify it.
    // Note: We memoize asyncio and uvloop separately because switching between them
    // (though unlikely at runtime) would cause incorrect boundary detection otherwise.
    auto& asyncio_boundary_frame = echion.asyncio_boundary_frame();
    auto& uvloop_boundary_frame = echion.uvloop_boundary_frame();

    auto& boundary_frame = using_uvloop ? uvloop_boundary_frame : asyncio_boundary_frame;

    for (size_t i = 0; i < python_stack.size(); i++) {
        const auto& frame = python_stack[i];

        bool is_boundary_frame = false;

        if (boundary_frame) {
            is_boundary_frame = frame.name == boundary_frame->name && frame.filename == boundary_frame->filename;
        } else {
            auto maybe_frame_name = echion.string_table().lookup(frame.name);
            if (!maybe_frame_name) {
                continue;
            }
            const auto& frame_name = maybe_frame_name->get();

            if (using_uvloop) {
                // For uvloop, the boundary frame depends on the Python version:
                // - Python 3.11+: Runner.run from asyncio/runners.py (uvloop uses asyncio.Runner)
                // - Python < 3.11: run from uvloop/__init__.py (uvloop has its own implementation)
#if PY_VERSION_HEX >= 0x030b0000
                constexpr std::string_view runner_run = "Runner.run";
                is_boundary_frame = frame_name == runner_run;
#else
                constexpr std::string_view uvloop_init_py = "uvloop/__init__.py";
                constexpr std::string_view run = "run";
                auto maybe_filename = echion.string_table().lookup(frame.filename);
                if (!maybe_filename) {
                    continue;
                }
                const auto& filename = maybe_filename->get();
                auto is_uvloop = filename.rfind(uvloop_init_py) == filename.size() - uvloop_init_py.size();
                is_boundary_frame = is_uvloop && (frame_name == run);
#endif
            } else {
                // For regular asyncio, the boundary frame is Handle._run from asyncio/events.py
#if PY_VERSION_HEX >= 0x030b0000
                // After Python 3.11, function names in Frames are qualified with e.g. the class name, so we
                // can use the qualified name to identify the "_run" Frame.
                constexpr std::string_view _run = "Handle._run";
                is_boundary_frame = frame_name == _run;
#else
                // Before Python 3.11, function names in Frames are not qualified, so we
                // can use the filename to identify the "_run" Frame.
                constexpr std::string_view asyncio_events_py = "asyncio/events.py";
                constexpr std::string_view _run = "_run";
                auto maybe_filename = echion.string_table().lookup(frame.filename);
                if (!maybe_filename) {
                    continue;
                }
                const auto& filename = maybe_filename->get();
                auto is_asyncio = filename.size() >= asyncio_events_py.size() &&
                                  filename.rfind(asyncio_events_py) == filename.size() - asyncio_events_py.size();
                is_boundary_frame = is_asyncio && (frame_name.size() >= _run.size() &&
                                                   frame_name.rfind(_run) == frame_name.size() - _run.size());
#endif
            }

            if (is_boundary_frame) {
                boundary_frame = BoundaryFrame{ frame.name, frame.filename };
            }
        }

        if (is_boundary_frame) {
            upper_python_stack_size = python_stack.size() - i;
            break;
        }
    }

    return upper_python_stack_size;
}

// ----------------------------------------------------------------------------
Result<void>
ThreadInfo::unwind_tasks(EchionSampler& echion, PyThreadState* tstate, microsecond_t wall_time_us)
{
    // The size of the "pure Python" stack (before asyncio Frames).
    const size_t upper_python_stack_size = find_upper_python_stack_size(echion);

#if PY_VERSION_HEX >= 0x030e0000
    // Read before the Task snapshots, to stay close to the thread stack.
    const std::optional<PyObject*> maybe_running_task = read_asyncio_running_task(echion);
#endif

    std::vector<TaskInfo::Ref> leaf_tasks;
    std::unordered_set<PyObject*> parent_tasks;
    std::unordered_map<PyObject*, TaskInfo::Ref> waitee_map; // Indexed by task origin
    std::unordered_map<PyObject*, TaskInfo::Ref> origin_map; // Indexed by task origin

    auto maybe_all_tasks = get_all_tasks(echion, tstate);
    if (!maybe_all_tasks) {
        return ErrorKind::TaskInfoError;
    }

    auto all_tasks = std::move(*maybe_all_tasks);
    echion.add_asyncio_task_count(all_tasks.size());

    // Build the set of live task origins outside the lock. all_tasks is a local
    // that no other thread touches, so this is safe
    std::unordered_set<PyObject*> all_task_origins;
    all_task_origins.reserve(all_tasks.size());
    std::transform(all_tasks.cbegin(),
                   all_tasks.cend(),
                   std::inserter(all_task_origins, all_task_origins.begin()),
                   [](const TaskInfo::Ptr& task) { return task->origin; });

    {
        std::lock_guard<std::mutex> lock(echion.task_link_map_lock());

        auto& task_link_map = echion.task_link_map();
        auto& weak_task_link_map = echion.weak_task_link_map();

        // Clean up the task_link_map. Remove entries associated to tasks that
        // no longer exist.
        echion.prune_task_links(all_task_origins);

        // Determine the parent tasks from the gather links.
        std::transform(task_link_map.cbegin(),
                       task_link_map.cend(),
                       std::inserter(parent_tasks, parent_tasks.begin()),
                       [](const std::pair<PyObject*, PyObject*>& kv) { return kv.second; });

        // Clean up the weak_task_link_map. Reuse the same all_task_origins set
        echion.prune_weak_task_links(all_task_origins);

        // Determine the parent tasks from the gather (strong) links.
        for (auto& link : task_link_map) {
            auto parent = link.second;

            // Check if the parent is actually the child of another Task
            auto is_child = weak_task_link_map.find(parent) != weak_task_link_map.end();

            // Only insert if we do not know of a Task that created the current Task
            if (!is_child) {
                parent_tasks.insert(parent);
            }
        }
    }

    for (auto& task : all_tasks) {
        origin_map.emplace(task->origin, std::ref(*task));

        if (task->waiter != nullptr)
            waitee_map.emplace(task->waiter->origin, std::ref(*task));
        else if (parent_tasks.find(task->origin) == parent_tasks.end()) {
            leaf_tasks.push_back(std::ref(*task));
        }
    }

    // Pre-compute per-task coroutine stacks so that each task's coroutine chain is walked exactly once.
    // Without this, a parent task's coroutine chain would be walked once for each child task that
    // references it in its task chain (e.g. 10 children from asyncio.gather = 10 redundant unwinds
    // of the parent's coroutine chain).
    // Off-CPU tasks keep only their innermost max_frames coroutine frames: rendering stops at
    // that limit, and tasks are stitched leaf first, so deeper frames would be dropped anyway.
    // The on-CPU task stays complete because its depth is needed to split the thread stack.
    const size_t max_frames = echion.stack_max_frames();
    std::unordered_map<PyObject*, FrameStack> task_coro_stacks;
    for (auto& task : all_tasks) {
        FrameStack task_stack;
        task->unwind(echion, task_stack, using_uvloop, task->is_on_cpu ? MAX_RECURSION_DEPTH : max_frames);
        task_coro_stacks.emplace(task->origin, std::move(task_stack));
    }

    // The thread's CPU time goes to one leaf, the running task. Before 3.14, that is the first leaf whose coroutine
    // executes. On 3.14+, CPython records the running task. Another leaf whose coroutine executes, such as the
    // creator of an eager task during its first step, is below the running task on the same thread stack, so it gets
    // no sample of its own.
    std::optional<size_t> running_leaf;
#if PY_VERSION_HEX >= 0x030e0000
    if (maybe_running_task) {
        PyObject* running_task = *maybe_running_task;
        if (running_task != nullptr) {
            std::erase_if(leaf_tasks, [running_task](const TaskInfo::Ref& task) {
                return task.get().is_on_cpu && task.get().origin != running_task;
            });
        }
        for (size_t i = 0; running_task != nullptr && i < leaf_tasks.size(); i++) {
            // asyncio_running_task is read before the task snapshots, so the task may have suspended in between.
            // Its snapshot then shows the suspended coroutine without the thread stack it ran on. Leave such a task
            // off CPU so the tick's CPU time goes to the thread sample, which has that stack.
            if (leaf_tasks[i].get().origin == running_task && leaf_tasks[i].get().is_on_cpu) {
                running_leaf = i;
                break;
            }
        }
    } else
#endif
    {
        for (size_t i = 0; i < leaf_tasks.size(); i++) {
            if (leaf_tasks[i].get().is_on_cpu) {
                running_leaf = i;
                break;
            }
        }
    }

    // Swap the on-CPU task to slot 0 so it is always retained by reservoir sampling.
    const bool found_on_cpu = running_leaf.has_value();
    if (found_on_cpu && *running_leaf > 0) {
        std::swap(leaf_tasks[*running_leaf], leaf_tasks[0]);
    }

    // Algorithm R reservoir sampling
    const size_t n_total = leaf_tasks.size();
    const unsigned int max_tasks = echion.max_tasks_per_sample();
    size_t n_selected = n_total;
    if (max_tasks > 0 && n_total > static_cast<size_t>(max_tasks)) {
        n_selected = max_tasks;
        auto& rng = echion.rng();
        for (size_t i = max_tasks; i < n_total; i++) {
            std::uniform_int_distribution<size_t> dist(found_on_cpu ? 1 : 0, i);
            const size_t j = dist(rng);
            if (j < max_tasks) {
                std::swap(leaf_tasks[j], leaf_tasks[i]);
            }
        }
        leaf_tasks.erase(leaf_tasks.begin() + static_cast<std::ptrdiff_t>(n_selected), leaf_tasks.end());
    }

    // Per-task wall-time scaling. Slot 0 keeps the unscaled thread wall time and the remaining
    // n_selected-1 slots each represent (n_total-1)/(n_selected-1) tasks, so the per-thread total is correct.
    // XXX: Known limitation
    // Slot 0 cannot be scaled, which is why the factor is spread over n_selected-1 slots
    // rather than applied uniformly. StackRenderer::render_thread_begin has already committed
    // push_walltime(thread_walltime) before we know n_total, and render_task_begin reuses that sample
    // for the first task on the thread, taking the branch that never reads walltime_ns_override. So an
    // override on slot 0 is silently dropped, and push_walltime accumulates rather than assigns, so it
    // cannot be corrected after the fact either.
    // Consequence: max_tasks == 1 under-reports task wall time by a factor of n_total, because slot 0
    // is then the only slot and there is nothing left to carry the other n_total-1 tasks. Fixing that
    // means deferring the walltime push out of render_thread_begin, which affects every non-task
    // thread too. See test_task_reservoir_sampling_single_slot_under_reports for the characterization.
    const int64_t thread_walltime_ns = static_cast<int64_t>(1000) * static_cast<int64_t>(wall_time_us);
    int64_t scaled_walltime_ns = thread_walltime_ns;
    if (n_selected > 1 && n_selected < n_total) {
        scaled_walltime_ns =
          thread_walltime_ns * static_cast<int64_t>(n_total - 1) / static_cast<int64_t>(n_selected - 1);
    }

    size_t leaf_task_idx = 0;
    for (auto& leaf_task : leaf_tasks) {
        // Must match _task.task_object_address() so lock and stack samples correlate.
        auto task_id = reinterpret_cast<uintptr_t>(leaf_task.get().origin);
        // Only the running task's sample is on CPU, so the thread's CPU time is charged once.
        const bool owns_cpu_time = found_on_cpu && leaf_task_idx == 0;
        auto stack_info = std::make_unique<StackInfo>(leaf_task.get().name, owns_cpu_time, task_id);
        auto& stack = stack_info->stack;
        if (leaf_task_idx > 0) {
            stack_info->walltime_ns = scaled_walltime_ns;
        }
        ++leaf_task_idx;

        // Safety: prevent infinite loops from cycles in task chain maps
        size_t task_chain_depth = 0;
        for (auto current_task = leaf_task;;) {
            if (++task_chain_depth > MAX_RECURSION_DEPTH) {
                break;
            }
            auto& task = current_task.get();

            // Only the emitted leaf task can own the GC marker. Every other task in the chain is
            // context for that leaf, and must not make a suspended leaf look like the collection
            // ran in it.
            const bool leaf_owns_gc_marker = task_chain_depth == 1 && stack_info->on_cpu;

            // Look up the pre-computed coroutine stack for this task.
            // FrameStack order is leaf-to-root. For on-CPU tasks, synchronous frames from
            // python_stack must be appended before coroutine frames.
            // Decide how many coroutine frames to keep before appending the on-CPU sync frames below.
            // This preserves the previous task-stack truncation behavior while avoiding front insertion.
            const FrameStack* task_stack = nullptr;
            size_t task_stack_size = 0;
            size_t task_frames_to_push = 0;
            if (auto it = task_coro_stacks.find(task.origin); it != task_coro_stacks.end()) {
                task_stack = &it->second;
                task_stack_size = task_stack->size();
                if (stack.size() < MAX_STACK_UNWIND_SAFETY_LIMIT) {
                    task_frames_to_push = std::min(task_stack_size, MAX_STACK_UNWIND_SAFETY_LIMIT - stack.size());
                }
            }
            if (task.is_on_cpu) {
                // Get the "bottom" part of the Python synchronous Stack, that is to say the
                // synchronous functions and coroutines called by the Task's outermost coroutine
                // The number of Frames to push is the total number of Frames in the Python stack, from which we
                // subtract the number of Frames in the "upper Python stack" (asyncio machinery + sync entrypoint)
                // This gives us [outermost coroutine, ... , innermost coroutine, outermost sync function, ... ,
                // innermost sync function]
                // TODO: This may be incorrect if the Task that we know is on CPU does not match the Task that
                //       actually was on CPU when the Python Thread Stack was captured. One way to work around this
                //       may be to look at every Task Stack and match it against the Thread Stack. This would be
                //       somewhat costly though, and so far I have not seen a single instance of this race condition.
                size_t frames_to_push = (python_stack.size() > upper_python_stack_size + task_stack_size)
                                          ? python_stack.size() - upper_python_stack_size - task_stack_size
                                          : 0;
                // These frames should render before the coroutine frames. Append them first in leaf-to-root order.
                for (size_t i = 0; i < frames_to_push; i++) {
                    auto python_frame = python_stack[i];

                    // Skip the uvloop wrapper frame if present in the Python stack
                    if (is_uvloop_wrapper_frame(echion, using_uvloop, python_frame)) {
                        continue;
                    }
                    if (!leaf_owns_gc_marker) {
                        python_frame.is_in_gc = false;
                    }
                    stack.push_back(python_frame);
                }
            }
            if (task_stack != nullptr) {
                for (size_t i = 0; i < task_frames_to_push; i++) {
                    auto task_frame = (*task_stack)[i];
                    if (!leaf_owns_gc_marker) {
                        task_frame.is_in_gc = false;
                    }
                    stack.push_back(task_frame);
                }
            }

            // Task labels are rendered separately from frames; do not add a synthetic
            // frame for the task name here.

            // Get the next task in the chain
            PyObject* task_origin = task.origin;
            if (auto maybe_waitee = waitee_map.find(task_origin); maybe_waitee != waitee_map.end()) {
                current_task = maybe_waitee->second;
                continue;
            }

            {
                // Check for, e.g., gather links
                std::lock_guard<std::mutex> lock(echion.task_link_map_lock());
                auto& task_link_map = echion.task_link_map();
                auto& weak_task_link_map = echion.weak_task_link_map();

                if (auto maybe_parent = task_link_map.find(task_origin); maybe_parent != task_link_map.end()) {
                    if (auto maybe_origin = origin_map.find(maybe_parent->second); maybe_origin != origin_map.end()) {
                        current_task = maybe_origin->second;
                        continue;
                    }
                }

                // Check for weak links
                if (weak_task_link_map.find(task_origin) != weak_task_link_map.end() &&
                    origin_map.find(weak_task_link_map[task_origin]) != origin_map.end()) {
                    current_task = origin_map.find(weak_task_link_map[task_origin])->second;
                    continue;
                }
            }

            break;
        }

        // Finish off with the remaining thread stack
        // If we have seen an on-CPU Task, then upper_python_stack_size will be set and will include the sync entry
        // point and the asyncio machinery Frames. Otherwise, we are in `select` (idle) and we should push all the
        // Frames.

        // There could be a race condition where relevant partial Python Thread Stack ends up being different from the
        // one we saw in TaskInfo::unwind. This is extremely unlikely, I believe, but failing to account for it would
        // cause an underflow, so let's be conservative.
        size_t start_index = 0;
        if (python_stack.size() >= upper_python_stack_size) {
            start_index = python_stack.size() - upper_python_stack_size;
        }
        for (size_t i = start_index; i < python_stack.size(); i++) {
            auto python_frame = python_stack[i];
            if (!stack_info->on_cpu) {
                python_frame.is_in_gc = false;
            }
            stack.push_back(python_frame);
        }

        current_tasks.push_back(std::move(stack_info));
    }

    return Result<void>::ok();
}

// ----------------------------------------------------------------------------
#if PY_VERSION_HEX >= 0x030e0000
std::optional<PyObject*>
ThreadInfo::read_asyncio_running_task(EchionSampler& echion) const
{
    const size_t running_task_offset = echion.asyncio_thread_running_task_offset();
    if (this->tstate_addr == 0 || running_task_offset == 0 ||
        running_task_offset > std::numeric_limits<uintptr_t>::max() - this->tstate_addr) {
        return std::nullopt;
    }

    PyObject* running_task = nullptr;
    if (copy_type(reinterpret_cast<void*>(this->tstate_addr + running_task_offset), running_task)) {
        return std::nullopt;
    }
    return running_task;
}

Result<void>
ThreadInfo::for_each_task_address_from_thread_list(EchionSampler& echion, const TaskAddressCallback& callback)
{
    const size_t tasks_head_offset = echion.asyncio_thread_tasks_head_offset();
    if (this->tstate_addr == 0 || this->asyncio_loop == 0 || tasks_head_offset == 0 ||
        tasks_head_offset > std::numeric_limits<uintptr_t>::max() - this->tstate_addr) {
        return Result<void>::ok();
    }

    const uintptr_t head_addr = this->tstate_addr + tasks_head_offset;
    auto maybe_task_addresses = get_task_addresses_from_linked_list(head_addr);
    if (!maybe_task_addresses) {
        // Lock-free list snapshots are best effort. Treat an inconsistent source as empty so other sources remain
        // available, and reserve this function's error result for callback failures.
        return Result<void>::ok();
    }

    for (TaskObj* task_addr : *maybe_task_addresses) {
        auto result = callback(task_addr);
        if (!result) {
            return result.error();
        }
    }
    return Result<void>::ok();
}

Result<void>
ThreadInfo::for_each_task_address_from_interpreter_list(EchionSampler& echion,
                                                        PyThreadState* tstate,
                                                        const TaskAddressCallback& callback)
{
    const size_t tasks_head_offset = echion.asyncio_interpreter_tasks_head_offset();
    if (tstate == nullptr || tstate->interp == nullptr || this->asyncio_loop == 0 || tasks_head_offset == 0) {
        return Result<void>::ok();
    }

    const uintptr_t interpreter_addr = reinterpret_cast<uintptr_t>(tstate->interp);
    if (tasks_head_offset > std::numeric_limits<uintptr_t>::max() - interpreter_addr) {
        return Result<void>::ok();
    }
    const uintptr_t head_addr = interpreter_addr + tasks_head_offset;
    auto maybe_task_addresses = get_task_addresses_from_linked_list(head_addr);
    if (!maybe_task_addresses) {
        // Lock-free list snapshots are best effort. Treat an inconsistent source as empty so other sources remain
        // available, and reserve this function's error result for callback failures.
        return Result<void>::ok();
    }

    for (TaskObj* task_addr : *maybe_task_addresses) {
        auto result = callback(task_addr);
        if (!result) {
            return result.error();
        }
    }
    return Result<void>::ok();
}

Result<std::vector<TaskObj*>>
ThreadInfo::get_task_addresses_from_linked_list(uintptr_t head_addr)
{
    if (head_addr == 0) {
        return ErrorKind::TaskInfoError;
    }

    struct llist_node head_node;
    if (copy_type(reinterpret_cast<void*>(head_addr), head_node)) {
        return ErrorKind::TaskInfoError;
    }
    llist_node current_node = head_node;

    constexpr size_t max_iterations = 1 << 16;
    size_t iteration_count = 0;
    uintptr_t current_node_addr = head_addr;
    std::unordered_set<uintptr_t> visited;
    std::vector<TaskObj*> task_addresses;

    // A valid circular list must return to the expected head within the hard bound without null, repeated, unreadable,
    // or backward-inconsistent nodes. Do not return any addresses until the whole source has been validated.
    while (reinterpret_cast<uintptr_t>(current_node.next) != head_addr) {
        if (++iteration_count > max_iterations || current_node.next == nullptr) {
            return ErrorKind::TaskInfoError;
        }

        const uintptr_t next_node_addr = reinterpret_cast<uintptr_t>(current_node.next);
        if (!visited.insert(next_node_addr).second) {
            return ErrorKind::TaskInfoError;
        }

        struct llist_node next_node;
        if (copy_type(reinterpret_cast<void*>(next_node_addr), next_node) ||
            reinterpret_cast<uintptr_t>(next_node.prev) != current_node_addr) {
            return ErrorKind::TaskInfoError;
        }

        const uintptr_t task_addr = next_node_addr - offsetof(TaskObj, task_node);
        task_addresses.push_back(reinterpret_cast<TaskObj*>(task_addr));

        current_node_addr = next_node_addr;
        current_node = next_node;
    }

    if (reinterpret_cast<uintptr_t>(head_node.prev) != current_node_addr) {
        return ErrorKind::TaskInfoError;
    }

    return task_addresses;
}

Result<void>
ThreadInfo::for_each_task_address(EchionSampler& echion, PyThreadState* tstate, const TaskAddressCallback& callback)
{
    if (this->asyncio_loop == 0)
        return Result<void>::ok();

    // Python 3.14+ task discovery combines four sources:
    // - per-thread linked lists for active native Tasks;
    // - the per-interpreter linked list for native Tasks surviving thread-state clearing;
    // - _scheduled_tasks for third-party Task implementations;
    // - _eager_tasks for Tasks executing their first eager step.
    // The stack sampler reads Python threads without acquiring the GIL or stopping them. It can therefore observe a
    // Task moving between sources. get_all_tasks deduplicates the resulting snapshots by address. Invalid linked-list
    // snapshots are treated as empty sources, while callback failures stop traversal and propagate to the caller.
    if (tstate != nullptr && this->tstate_addr != 0) {
        auto result = for_each_task_address_from_thread_list(echion, callback);
        if (!result) {
            return result.error();
        }
        result = for_each_task_address_from_interpreter_list(echion, tstate, callback);
        if (!result) {
            return result.error();
        }
    }

    auto asyncio_scheduled_tasks = echion.asyncio_scheduled_tasks();
    if (asyncio_scheduled_tasks != nullptr) {
        if (auto maybe_scheduled_tasks_set = MirrorSet::create(asyncio_scheduled_tasks)) {
            auto scheduled_tasks_set = std::move(*maybe_scheduled_tasks_set);
            if (auto maybe_scheduled_tasks = scheduled_tasks_set.as_unordered_set()) {
                auto scheduled_tasks = std::move(*maybe_scheduled_tasks);
                for (auto task_addr : scheduled_tasks) {
                    // WeakSet.data contains the Task objects themselves on Python 3.14.
                    auto result = callback(reinterpret_cast<TaskObj*>(task_addr));
                    if (!result) {
                        return result.error();
                    }
                }
            }
        }
    }

    auto asyncio_eager_tasks = echion.asyncio_eager_tasks();
    if (asyncio_eager_tasks != nullptr) {
        auto maybe_eager_tasks_set = MirrorSet::create(asyncio_eager_tasks);
        if (!maybe_eager_tasks_set) {
            return ErrorKind::TaskInfoError;
        }

        auto eager_tasks_set = std::move(*maybe_eager_tasks_set);
        auto maybe_eager_tasks = eager_tasks_set.as_unordered_set();
        if (!maybe_eager_tasks) {
            return ErrorKind::TaskInfoError;
        }

        auto eager_tasks = std::move(*maybe_eager_tasks);
        for (auto task_addr : eager_tasks) {
            auto result = callback(reinterpret_cast<TaskObj*>(task_addr));
            if (!result) {
                return result.error();
            }
        }
    }

    return Result<void>::ok();
}
#else
// Before Python 3.14, asyncio tracks tasks through Python weak sets.
Result<void>
ThreadInfo::for_each_task_address(EchionSampler& echion, PyThreadState*, const TaskAddressCallback& callback)
{
    if (this->asyncio_loop == 0)
        return Result<void>::ok();

    auto asyncio_scheduled_tasks = echion.asyncio_scheduled_tasks();
    auto maybe_scheduled_tasks_set = MirrorSet::create(asyncio_scheduled_tasks);
    if (!maybe_scheduled_tasks_set) {
        return ErrorKind::TaskInfoError;
    }

    auto scheduled_tasks_set = std::move(*maybe_scheduled_tasks_set);
    auto maybe_scheduled_tasks = scheduled_tasks_set.as_unordered_set();
    if (!maybe_scheduled_tasks) {
        return ErrorKind::TaskInfoError;
    }

    auto scheduled_tasks = std::move(*maybe_scheduled_tasks);
    for (auto task_wr_addr : scheduled_tasks) {
        PyWeakReference task_wr;
        if (copy_type(task_wr_addr, task_wr))
            continue;

        auto result = callback(reinterpret_cast<TaskObj*>(task_wr.wr_object));
        if (!result) {
            return result.error();
        }
    }

    auto asyncio_eager_tasks = echion.asyncio_eager_tasks();
    if (asyncio_eager_tasks != nullptr) {
        auto maybe_eager_tasks_set = MirrorSet::create(asyncio_eager_tasks);
        if (!maybe_eager_tasks_set) {
            return ErrorKind::TaskInfoError;
        }

        auto eager_tasks_set = std::move(*maybe_eager_tasks_set);
        auto maybe_eager_tasks = eager_tasks_set.as_unordered_set();
        if (!maybe_eager_tasks) {
            return ErrorKind::TaskInfoError;
        }

        auto eager_tasks = std::move(*maybe_eager_tasks);
        for (auto task_addr : eager_tasks) {
            auto result = callback(reinterpret_cast<TaskObj*>(task_addr));
            if (!result) {
                return result.error();
            }
        }
    }

    return Result<void>::ok();
}
#endif // PY_VERSION_HEX >= 0x030e0000

Result<std::vector<TaskInfo::Ptr>>
ThreadInfo::get_all_tasks(EchionSampler& echion, PyThreadState* tstate)
{
    std::vector<TaskInfo::Ptr> tasks;
    auto result = for_each_task_address(echion, tstate, [&](TaskObj* task_addr) -> Result<void> {
        auto maybe_task_info = TaskInfo::create(echion, task_addr);
        if (maybe_task_info && reinterpret_cast<uintptr_t>((*maybe_task_info)->loop) == this->asyncio_loop) {
            tasks.push_back(std::move(*maybe_task_info));
        }
        // Individual unreadable Tasks are expected in a lock-free snapshot and remain best effort.
        return Result<void>::ok();
    });
    if (!result) {
        return result.error();
    }

#if PY_VERSION_HEX >= 0x030e0000
    // A Task may appear in multiple sources. Keep the earliest snapshot because it is closest to the thread stack
    // captured for this sample.
    std::unordered_set<PyObject*> seen;
    std::erase_if(tasks, [&seen](const TaskInfo::Ptr& task) { return !seen.insert(task->origin).second; });
#endif
    return tasks;
}

// ----------------------------------------------------------------------------
namespace {

std::optional<GreenletSnapshot>
snapshot_greenlet(EchionSampler& echion, GreenletInfo::ID greenlet_id)
{
    const std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());
    auto& greenlets = echion.greenlet_info_map();
    auto selected = greenlets.find(greenlet_id);
    if (selected == greenlets.end() || selected->second->frame == FRAME_NOT_SET) {
        return std::nullopt;
    }

    GreenletSnapshot snapshot{ greenlet_id, selected->second->name, selected->second->frame, {} };
    auto& parents = echion.greenlet_parent_map();
    std::unordered_set<GreenletInfo::ID> visited;
    GreenletInfo::ID current = greenlet_id;
    constexpr size_t max_greenlet_depth = 512;
    for (size_t depth = 0; depth < max_greenlet_depth && visited.insert(current).second; depth++) {
        auto parent = parents.find(current);
        if (parent == parents.end()) {
            break;
        }
        auto parent_info = greenlets.find(parent->second);
        if (parent_info == greenlets.end() || parent_info->second->frame == FRAME_NOT_SET ||
            parent_info->second->frame == Py_None) {
            break;
        }
        snapshot.parent_chain.emplace_back(parent_info->second->name, parent_info->second->frame);
        current = parent->second;
    }
    return snapshot;
}

} // namespace

void
ThreadInfo::unwind_greenlets(EchionSampler& echion,
                             PyThreadState* tstate,
                             unsigned long cur_native_id,
                             microsecond_t wall_time_us)
{
    std::vector<GreenletSnapshot> snapshots;

    // Phase 1: Snapshot greenlet data under the lock.
    // This minimises the time we hold greenlet_info_map_lock, which is also
    // acquired by record_greenlet_switch() on every greenlet switch. Holding
    // the lock during the expensive unwind (Phase 2) would block ALL greenlet
    // switches and lead to resource exhaustion (e.g. DB connection pools).
    {
        const std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());

        auto& greenlet_info_map = echion.greenlet_info_map();
        auto& greenlet_parent_map = echion.greenlet_parent_map();
        auto& greenlet_thread_map = echion.greenlet_thread_map();

        if (greenlet_thread_map.find(cur_native_id) == greenlet_thread_map.end())
            return;

        snapshots.reserve(greenlet_info_map.size());

        std::unordered_set<GreenletInfo::ID> parent_greenlets;
        parent_greenlets.reserve(greenlet_parent_map.size());

        // Collect all parent greenlets
        std::transform(greenlet_parent_map.cbegin(),
                       greenlet_parent_map.cend(),
                       std::inserter(parent_greenlets, parent_greenlets.begin()),
                       [](const std::pair<GreenletInfo::ID, GreenletInfo::ID>& kv) { return kv.second; });

        // Reuse visited set for cycle detection across all leaf greenlets to minimize allocations
        // The limit here is arbitrary, but it should be more than enough for most use cases.
        const size_t MAX_GREENLET_DEPTH = 512;
        std::unordered_set<GreenletInfo::ID> visited;
        visited.reserve(MAX_GREENLET_DEPTH);

        // Snapshot the leaf greenlets and precompute their parent chains
        for (auto& [gid, greenlet] : greenlet_info_map) {
            if (parent_greenlets.contains(gid))
                continue;

            auto frame = greenlet->frame;
            if (frame == FRAME_NOT_SET) {
                // The greenlet has not been started yet or has finished
                continue;
            }

            GreenletSnapshot snap{ gid, greenlet->name, frame, {} };

            // Precompute parent chain while we still hold the lock
            auto current_id = gid;
            visited.clear();

            // Safety: prevent infinite loops from cycles or corrupted parent maps
            for (size_t iteration_count = 0; iteration_count < MAX_GREENLET_DEPTH; ++iteration_count) {
                // Check for cycles
                if (visited.contains(current_id))
                    break;
                visited.insert(current_id);

                auto pit = greenlet_parent_map.find(current_id);
                if (pit == greenlet_parent_map.end())
                    break;

                auto parent_id = pit->second;
                auto git = greenlet_info_map.find(parent_id);
                if (git == greenlet_info_map.end())
                    break;

                auto parent_frame = git->second->frame;
                if (parent_frame == FRAME_NOT_SET || parent_frame == Py_None)
                    break;

                snap.parent_chain.emplace_back(git->second->name, parent_frame);

                // Move up the greenlet chain
                current_id = parent_id;
            }

            snapshots.push_back(std::move(snap));
        }
    } // Lock released here

    // Move the on-CPU greenlet to slot 0 before reservoir sampling, so the on-CPU entry is always present.
    bool found_on_cpu = false;
    for (size_t i = 0; i < snapshots.size(); i++) {
        if (snapshots[i].frame == Py_None) {
            if (i > 0) {
                std::swap(snapshots[i], snapshots[0]);
            }
            found_on_cpu = true;
            break;
        }
    }

    // Algorithm R reservoir sampling on the greenlet snapshots
    const size_t n_greenlets_total = snapshots.size();
    const unsigned int max_tasks = echion.max_tasks_per_sample();
    size_t n_selected_greenlets = n_greenlets_total;
    if (max_tasks > 0 && n_greenlets_total > static_cast<size_t>(max_tasks)) {
        n_selected_greenlets = max_tasks;
        auto& rng = echion.rng();
        for (size_t i = max_tasks; i < n_greenlets_total; i++) {
            std::uniform_int_distribution<size_t> dist(found_on_cpu ? 1 : 0, i);
            const size_t j = dist(rng);
            if (j < max_tasks) {
                std::swap(snapshots[j], snapshots[i]);
            }
        }
        snapshots.erase(snapshots.begin() + static_cast<std::ptrdiff_t>(n_selected_greenlets), snapshots.end());
    }
    // Slot 0 keeps the unscaled thread wall time (the first entry on a thread reuses the sample created by
    // render_thread_begin, with no way to override it).
    const int64_t thread_walltime_ns_g = static_cast<int64_t>(1000) * static_cast<int64_t>(wall_time_us);
    int64_t scaled_walltime_ns_g = thread_walltime_ns_g;
    if (n_selected_greenlets > 1 && n_selected_greenlets < n_greenlets_total) {
        scaled_walltime_ns_g = thread_walltime_ns_g * static_cast<int64_t>(n_greenlets_total - 1) /
                               static_cast<int64_t>(n_selected_greenlets - 1);
    }

    // Phase 2: Unwind outside the lock.
    // The expensive process_vm_readv / copy_type calls happen here, without
    // blocking greenlet switches.  Snapshotted frame pointers may have become
    // stale, but unwind_frame() handles invalid pointers gracefully via
    // copy_type() which returns non-zero on failure.
    size_t snap_idx = 0;
    for (auto& snap : snapshots) {
        bool on_cpu = snap.frame == Py_None;
        auto stack_info = std::make_unique<StackInfo>(snap.name, on_cpu, snap.greenlet_id);
        auto& stack = stack_info->stack;
        if (snap_idx > 0) {
            stack_info->walltime_ns = scaled_walltime_ns_g;
        }
        ++snap_idx;

        GreenletInfo temp(snap.greenlet_id, snap.frame, snap.name);
        {
            auto gc_frame = echion.use_gc_frame(on_cpu ? echion.current_gc_frame() : nullptr);
            temp.unwind(echion, snap.frame, tstate, stack);
        }

        for (auto& [parent_name, parent_frame] : snap.parent_chain) {
            GreenletInfo parent_temp(0, parent_frame, parent_name);
            // No GC marker: only the running greenlet can hold the on-CPU frame.
            auto gc_frame = echion.use_gc_frame(nullptr);
            parent_temp.unwind(echion, parent_frame, tstate, stack);
        }

        current_greenlets.push_back(std::move(stack_info));
    }

    // Make sure the on-CPU greenlet is first. render_task_begin reuses the
    // sample created by render_thread_begin for the first task it renders;
    // that sample already received push_cputime via render_cpu_time. The
    // renderer charges CPU time once per tick, so an on-CPU greenlet rendered
    // later would get none of it.
    //
    // unwind_tasks performs the analogous swap on leaf_tasks above. Note that
    // the "on-CPU" signal differs: asyncio's is_on_cpu is derived from frame
    // matching during unwind, while a greenlet's on_cpu is set from
    // snap.frame == Py_None (see the loop above), which is the sentinel
    // greenlet uses for its currently-running greenlet. If that sentinel
    // changes, this swap silently no-ops and CPU time goes to the wrong greenlet.
    //
    // If no greenlet is on CPU (e.g. all workers are sleeping while the Hub
    // is running, which is filtered out as a parent), no entry triggers
    // render_task_begin's push_cputime branch, so order does not matter and
    // this loop falls through harmlessly. Empty current_greenlets is also
    // safe (loop body never executes).
    for (size_t i = 1; i < current_greenlets.size(); i++) {
        if (current_greenlets[i]->on_cpu) {
            std::swap(current_greenlets[i], current_greenlets[0]);
            break;
        }
    }
}

namespace {

using Datadog::CpuTimer::CoroutineFingerprint;
using Datadog::CpuTimer::RawSample;

bool
fingerprint_matches_frame(const CoroutineFingerprint& fingerprint, const Frame& frame)
{
    return fingerprint.code_object == frame.code_object && fingerprint.lasti == frame.lasti &&
           fingerprint.first_lineno == frame.first_lineno;
}

const GenInfo*
active_coroutine(const TaskInfo& task)
{
    const GenInfo* active = task.coro.get();
    while (active != nullptr && active->await != nullptr) {
        active = active->await.get();
    }
    return active;
}

struct TaskIdentity
{
    TaskObj* origin;
    PyObject* coroutine;
    PyObject* waiter;
};

bool
raw_contains_coroutine(const RawSample& raw, PyObject* coroutine)
{
    for (uint8_t i = 0; i < raw.coroutine_fingerprint_count; i++) {
        if (raw.coroutine_fingerprints[i].coroutine == reinterpret_cast<uintptr_t>(coroutine)) {
            return true;
        }
    }
    return false;
}

bool
coroutine_chain_matches(PyObject* coroutine, const RawSample& raw)
{
    for (size_t depth = 0; coroutine != nullptr && depth < MAX_RECURSION_DEPTH; depth++) {
        if (raw_contains_coroutine(raw, coroutine)) {
            return true;
        }

        PyGenObject gen;
        if (copy_type(coroutine, gen)) {
            return false;
        }
        PyTypeObject* type = gen.ob_base.ob_type;
        if (type == &_PyAsyncGenASend_Type) {
            PyAsyncGenASend asend;
            if (copy_type(coroutine, asend)) {
                return false;
            }
            coroutine = reinterpret_cast<PyObject*>(asend.ags_gen);
            continue;
        }
        if (type != &PyCoro_Type && type != &PyAsyncGen_Type) {
            return false;
        }

#if PY_VERSION_HEX >= 0x030b0000
        PyObject* frame =
          gen.gi_frame_state == FRAME_CLEARED
            ? nullptr
            : reinterpret_cast<PyObject*>(reinterpret_cast<char*>(coroutine) + offsetof(PyGenObject, gi_iframe));
#else
        PyObject* frame = reinterpret_cast<PyObject*>(gen.gi_frame);
#endif
        PyObject* awaited = frame != nullptr ? PyGen_yf(&gen, frame) : nullptr;
        if (awaited == nullptr || awaited == coroutine) {
            return false;
        }
        coroutine = awaited;
    }
    return false;
}

template<typename Predicate>
TaskObj*
find_unique_task(const std::vector<TaskIdentity>& tasks, Predicate&& matches)
{
    TaskObj* selected = nullptr;
    for (const auto& task : tasks) {
        if (!matches(task)) {
            continue;
        }
        if (selected != nullptr && selected != task.origin) {
            return nullptr;
        }
        selected = task.origin;
    }
    return selected;
}

TaskObj*
find_captured_task(const std::vector<TaskIdentity>& tasks, const RawSample& raw)
{
    if (raw.asyncio_task != 0) {
        return find_unique_task(tasks, [&](const TaskIdentity& task) {
            return reinterpret_cast<uintptr_t>(task.origin) == raw.asyncio_task;
        });
    }

    // The task's root coroutine is normally present in the captured physical stack.
    // Check it first so unrelated tasks do not require await-chain traversal.
    TaskObj* root_match = nullptr;
    for (const auto& task : tasks) {
        if (!raw_contains_coroutine(raw, task.coroutine)) {
            continue;
        }
        if (root_match != nullptr && root_match != task.origin) {
            return nullptr;
        }
        root_match = task.origin;
    }
    if (root_match != nullptr) {
        return root_match;
    }

    return find_unique_task(tasks,
                            [&](const TaskIdentity& task) { return coroutine_chain_matches(task.coroutine, raw); });
}

void
unwind_selected_task(EchionSampler& echion,
                     TaskInfo& selected,
                     const std::vector<TaskIdentity>& tasks,
                     bool using_uvloop,
                     FrameStack& stack)
{
    std::unordered_map<PyObject*, TaskObj*> tasks_by_origin;
    std::unordered_map<PyObject*, PyObject*> waiter_parents;
    for (const auto& task : tasks) {
        tasks_by_origin.emplace(reinterpret_cast<PyObject*>(task.origin), task.origin);
        if (task.waiter != nullptr) {
            waiter_parents.emplace(task.waiter, reinterpret_cast<PyObject*>(task.origin));
        }
    }

    std::unordered_set<PyObject*> visited;
    TaskInfo* current = &selected;
    TaskInfo::Ptr parent;
    for (size_t depth = 0; current != nullptr && depth < MAX_RECURSION_DEPTH; depth++) {
        if (!visited.insert(current->origin).second) {
            break;
        }
        // Match wall sampling: the running task stays complete for stitching, and each suspended
        // parent keeps its innermost max_frames, since rendering stops at that limit.
        (void)current->unwind(
          echion, stack, using_uvloop, current == &selected ? MAX_RECURSION_DEPTH : echion.stack_max_frames());

        PyObject* parent_origin = nullptr;
        if (auto waiter_parent = waiter_parents.find(current->origin); waiter_parent != waiter_parents.end()) {
            parent_origin = waiter_parent->second;
        } else {
            std::lock_guard<std::mutex> lock(echion.task_link_map_lock());
            auto& task_link_map = echion.task_link_map();
            auto& weak_task_link_map = echion.weak_task_link_map();
            if (auto task_parent = task_link_map.find(current->origin); task_parent != task_link_map.end()) {
                parent_origin = task_parent->second;
            } else if (auto weak_parent = weak_task_link_map.find(current->origin);
                       weak_parent != weak_task_link_map.end()) {
                parent_origin = weak_parent->second;
            }
        }

        auto parent_address = tasks_by_origin.find(parent_origin);
        if (parent_address == tasks_by_origin.end()) {
            break;
        }
        auto maybe_parent = TaskInfo::create(echion, parent_address->second);
        if (!maybe_parent) {
            break;
        }
        parent = std::move(*maybe_parent);
        current = parent.get();
    }
}

const CoroutineFingerprint*
matching_active_fingerprint(EchionSampler& echion, const TaskInfo& task, const RawSample& raw)
{
    if (!task.is_on_cpu) {
        return nullptr;
    }

    const GenInfo* active = active_coroutine(task);
    if (active == nullptr || active->frame == nullptr) {
        return nullptr;
    }

    const uintptr_t active_origin = reinterpret_cast<uintptr_t>(active->origin);
    const CoroutineFingerprint* fingerprint = nullptr;
    for (uint8_t i = 0; i < raw.coroutine_fingerprint_count; i++) {
        if (raw.coroutine_fingerprints[i].coroutine == active_origin) {
            fingerprint = &raw.coroutine_fingerprints[i];
            break;
        }
    }
    if (fingerprint == nullptr) {
        return nullptr;
    }

    FrameStack active_stack;
    auto unwind_result = unwind_frame(echion, active->frame, active_stack, echion.seen_frames_scratch(), 1, false);
    if (unwind_result.frames_added != 1) {
        return nullptr;
    }
    return fingerprint_matches_frame(*fingerprint, active_stack[0]) ? fingerprint : nullptr;
}

bool
greenlet_snapshot_matches(EchionSampler& echion,
                          const GreenletSnapshot& snapshot,
                          PyThreadState* tstate,
                          unsigned long native_id,
                          const FrameStack& captured_stack)
{
    if (snapshot.frame == Py_None) {
        return Datadog::CpuTimer::Engine::get().current_greenlet(native_id) == snapshot.greenlet_id;
    }

    FrameStack snapshot_stack;
    GreenletInfo selected(snapshot.greenlet_id, snapshot.frame, snapshot.name);
    selected.unwind(echion, snapshot.frame, tstate, snapshot_stack);
    return std::any_of(snapshot_stack.begin(), snapshot_stack.end(), [&](const Frame& snapshot_frame) {
        return std::any_of(captured_stack.begin(), captured_stack.end(), [&](const Frame& captured_frame) {
            return snapshot_frame.code_object == captured_frame.code_object &&
                   snapshot_frame.first_lineno == captured_frame.first_lineno;
        });
    });
}

void
append_greenlet_parents(EchionSampler& echion,
                        const GreenletSnapshot& snapshot,
                        PyThreadState* tstate,
                        FrameStack& captured_stack)
{
    for (const auto& [parent_name, parent_frame] : snapshot.parent_chain) {
        FrameStack parent_stack;
        GreenletInfo parent(0, parent_frame, parent_name);
        parent.unwind(echion, parent_frame, tstate, parent_stack);
        for (const Frame& frame : parent_stack) {
            if (captured_stack.size() >= MAX_STACK_UNWIND_SAFETY_LIMIT) {
                return;
            }
            const bool already_captured =
              std::any_of(captured_stack.begin(), captured_stack.end(), [&](const Frame& captured) {
                  return captured.cache_key == frame.cache_key;
              });
            if (!already_captured) {
                captured_stack.push_back(frame);
            }
        }
    }
}

FrameStack
stitch_captured_stack(FrameStack captured_stack,
                      const FrameStack& logical_stack,
                      const CoroutineFingerprint& fingerprint)
{
    auto captured_boundary = std::find_if(captured_stack.begin(), captured_stack.end(), [&](const Frame& frame) {
        return fingerprint_matches_frame(fingerprint, frame);
    });
    auto logical_boundary = std::find_if(logical_stack.begin(), logical_stack.end(), [&](const Frame& frame) {
        return fingerprint_matches_frame(fingerprint, frame);
    });
    if (captured_boundary == captured_stack.end() || logical_boundary == logical_stack.end() ||
        captured_stack.size() >= MAX_STACK_UNWIND_SAFETY_LIMIT) {
        return captured_stack;
    }

    const size_t available = MAX_STACK_UNWIND_SAFETY_LIMIT - captured_stack.size();
    std::vector<Frame> logical_ancestors;
    logical_ancestors.reserve(std::min(available, static_cast<size_t>(logical_stack.end() - logical_boundary - 1)));
    for (auto it = logical_boundary + 1; it != logical_stack.end() && logical_ancestors.size() < available; ++it) {
        const bool already_captured = std::any_of(captured_stack.begin(),
                                                  captured_stack.end(),
                                                  [&](const Frame& frame) { return frame.cache_key == it->cache_key; });
        if (!already_captured) {
            logical_ancestors.push_back(*it);
        }
    }

    captured_stack.insert(captured_boundary + 1, logical_ancestors.begin(), logical_ancestors.end());
    return captured_stack;
}

} // namespace

// ----------------------------------------------------------------------------
void
ThreadInfo::render_unwound_stacks(EchionSampler& echion)
{
    auto& renderer = echion.renderer();

    // Render in this order of priority
    // 1. asyncio Tasks stacks (if any)
    // 2. Greenlets stacks (if any)
    // 3. The normal thread stack (if no asyncio tasks or greenlets)
    if (!current_tasks.empty()) {
        for (auto& task_stack_info : current_tasks) {
            task_stack_info->task_name.visit_string([&](std::string_view task_name) {
                renderer.render_task_begin(
                  task_name, task_stack_info->on_cpu, task_stack_info->task_id, task_stack_info->walltime_ns);
            });

            task_stack_info->stack.render(echion, TruncationStatus::Unknown);

            renderer.render_stack_end();
        }

        // No task runs, for example when the loop is idle or runs a callback that is not a task. The thread's CPU
        // time goes to its physical stack, never to a pending task.
        if (renderer.render_cpu_only_thread_begin()) {
            python_stack.render(echion, python_stack_unwind_result.truncation);
            renderer.render_stack_end();
        }
    } else if (!current_greenlets.empty()) {
        for (auto& greenlet_stack : current_greenlets) {
            greenlet_stack->task_name.visit_string([&](std::string_view task_name) {
                renderer.render_task_begin(
                  task_name, greenlet_stack->on_cpu, greenlet_stack->task_id, greenlet_stack->walltime_ns);
            });

            auto& stack = greenlet_stack->stack;
            stack.render(echion, TruncationStatus::Unknown);

            renderer.render_stack_end();
        }
    } else {
        python_stack.render(echion, python_stack_unwind_result.truncation);
        renderer.render_stack_end();
    }
}

// ----------------------------------------------------------------------------
Result<void>
ThreadInfo::sample(EchionSampler& echion, PyThreadState* tstate, microsecond_t delta, bool include_cpu_time)
{
    auto& renderer = echion.renderer();

    // This exit reset complements unwind's entry reset. It covers returns before unwind and exceptions after partial
    // task or greenlet state has been populated, so no logical snapshot survives the cycle that created it.
    defer
    {
        reset_cycle_state();
        renderer.abort_sample();
    };

    renderer.render_thread_begin(tstate, name, delta, thread_id, native_id);

    microsecond_t cpu_time_delta = 0;
    if (include_cpu_time) {
        microsecond_t previous_cpu_time = cpu_time;
        auto update_cpu_time_success = update_cpu_time();
        if (!update_cpu_time_success) {
            return ErrorKind::CpuTimeError;
        }
        cpu_time_delta = cpu_time - previous_cpu_time;
    }

    auto unwind_result = this->unwind(echion, tstate, delta);
    if (!unwind_result) {
        return unwind_result.error();
    }

    if (include_cpu_time) {
        if (current_tasks.empty()) {
            renderer.render_cpu_time(cpu_time_delta);
        } else {
            // The running task's sample takes the CPU time, or a thread sample when no task runs.
            renderer.defer_cpu_time(cpu_time_delta);
        }
    }

    this->render_unwound_stacks(echion);

    return Result<void>::ok();
}

void
ThreadInfo::sample_cpu_timer(EchionSampler& echion,
                             PyThreadState* tstate,
                             FrameStack&& captured_stack,
                             microsecond_t cpu_time_us,
                             const Datadog::CpuTimer::RawSample& raw)
{
    auto& renderer = echion.renderer();
    renderer.render_cpu_sample_begin(name, cpu_time_us, thread_id, native_id);

    current_tasks.clear();
    current_greenlets.clear();

    // timer_create CPU samples capture physical frames and task
    // identity in the signal handler. A later task snapshot may contribute
    // logical ancestors only after exact object-identity and active-coroutine
    // fingerprint checks. Never select a task from drain-time on_cpu state or
    // code-location overlap alone.
    if (asyncio_loop) {
        // Without signal-time task identity, no drain-time task snapshot can be matched safely.
        if (raw.asyncio_task == 0 && raw.coroutine_fingerprint_count == 0) {
            captured_stack.render(echion, TruncationStatus::Unknown);
            renderer.render_stack_end();
            return;
        }

        // Snapshot each lightweight identity in the shared visitor callback, after linked-list validation.
        // Unreadable tasks remain best effort, just as they do for wall sampling.
        std::vector<TaskIdentity> tasks;
        auto visit_result = for_each_task_address(echion, tstate, [&](TaskObj* address) -> Result<void> {
            TaskObj task;
            if (!copy_type(address, task) && reinterpret_cast<uintptr_t>(task.task_loop) == asyncio_loop) {
                tasks.push_back({ address, task.task_coro, task.task_fut_waiter });
            }
            return Result<void>::ok();
        });
        if (visit_result) {
            if (TaskObj* address = find_captured_task(tasks, raw)) {
                auto maybe_task = TaskInfo::create(echion, address);
                if (maybe_task) {
                    auto task = std::move(*maybe_task);
                    task->name.visit_string([&](std::string_view task_name) {
                        renderer.render_task_begin(task_name, true, reinterpret_cast<uintptr_t>(task->origin));
                    });

                    if (const CoroutineFingerprint* fingerprint = matching_active_fingerprint(echion, *task, raw)) {
                        FrameStack logical_stack;
                        unwind_selected_task(echion, *task, tasks, using_uvloop, logical_stack);
                        captured_stack = stitch_captured_stack(std::move(captured_stack), logical_stack, *fingerprint);
                    }
                }
            }
        }

        captured_stack.render(echion, TruncationStatus::Unknown);
        renderer.render_stack_end();
        return;
    }

    if (raw.greenlet_id != 0) {
        auto snapshot = snapshot_greenlet(echion, raw.greenlet_id);
        if (snapshot && greenlet_snapshot_matches(echion, *snapshot, tstate, native_id, captured_stack)) {
            snapshot->name.visit_string(
              [&](std::string_view task_name) { renderer.render_task_begin(task_name, true, snapshot->greenlet_id); });
            append_greenlet_parents(echion, *snapshot, tstate, captured_stack);
        }
    }

    captured_stack.render(echion, TruncationStatus::Unknown);
    renderer.render_stack_end();
}

Result<void>
ThreadInfo::update_cpu_time()
{
#if defined PL_LINUX
    struct timespec ts;
    if (clock_gettime(cpu_clock_id, &ts)) {
        // If the clock is invalid, we skip updating the CPU time.
        // This can happen if we try to compute CPU time for a thread that has exited.
        if (errno == EINVAL) {
            return Result<void>::ok();
        }

        return ErrorKind::CpuTimeError;
    }

    this->cpu_time = TS_TO_MICROSECOND(ts);
#elif defined PL_DARWIN
    thread_basic_info_data_t info;
    mach_msg_type_number_t count = THREAD_BASIC_INFO_COUNT;
    kern_return_t kr = thread_info(
      static_cast<thread_act_t>(this->mach_port), THREAD_BASIC_INFO, reinterpret_cast<thread_info_t>(&info), &count);

    if (kr != KERN_SUCCESS) {
        // If the thread is invalid, we skip updating the CPU time.
        // This can happen if we try to compute CPU time for a thread that has exited.
        if (kr == KERN_INVALID_ARGUMENT) {
            return Result<void>::ok();
        }

        return ErrorKind::CpuTimeError;
    }

    if (info.flags & TH_FLAGS_IDLE) {
        return Result<void>::ok();
    }

    this->cpu_time = TV_TO_MICROSECOND(info.user_time) + TV_TO_MICROSECOND(info.system_time);
#endif

    return Result<void>::ok();
}

void
for_each_thread(EchionSampler& echion, InterpreterInfo& interp, const PyThreadStateCallback& callback)
{
    std::unordered_set<PyThreadState*> threads;
    std::unordered_set<PyThreadState*> seen_threads;

    // Start from the thread list head
    threads.insert(static_cast<PyThreadState*>(interp.tstate_head));

    while (!threads.empty()) {
        // Pop the next thread
        PyThreadState* tstate_addr = *threads.begin();
        threads.erase(threads.begin());

        // Mark the thread as seen
        seen_threads.insert(tstate_addr);

        // Since threads can be created and destroyed at any time, we make
        // a copy of the structure before trying to read its fields.
        PyThreadState tstate;
        if (copy_type(tstate_addr, tstate))
            // We failed to copy the thread so we skip it.
            continue;

        // Enqueue the unseen threads that we can reach from this thread.
        if (tstate.next != NULL && seen_threads.find(tstate.next) == seen_threads.end())
            threads.insert(tstate.next);
        if (tstate.prev != NULL && seen_threads.find(tstate.prev) == seen_threads.end())
            threads.insert(tstate.prev);

#if PY_VERSION_HEX >= 0x030c0000
        const uint64_t native_thread_id = tstate.native_thread_id;
#else
        const uint64_t native_thread_id = 0;
#endif

        {
            const std::lock_guard<std::mutex> guard(echion.thread_info_map_lock());

            auto it = echion.thread_info_map().find(tstate.thread_id);
            if (it == echion.thread_info_map().end()) {
                // PyThreadState is copied from a concurrently changing interpreter
                // list. Do not create ThreadInfo from its pthread_t: the thread may
                // already have exited, and pthread_getcpuclockid() is unsafe for a
                // stale pthread_t on glibc.
                continue;
            }

            // timer_create CPU timers are per native thread, while the historical
            // ThreadInfo map is metadata for wall sampling. A thread can have
            // ThreadInfo from best-effort registration but no armed CPU timer, for
            // example an already-existing main thread when profiling starts from an
            // auxiliary thread. Reconcile CPU timer arming from the PyThreadState
            // walk so wall-sampler discovery is the safety net. The CPU timer's
            // supported CPython versions expose native_thread_id here.
            if (native_thread_id != 0 &&
                !Datadog::CpuTimer::Engine::get().has_thread(tstate.thread_id, native_thread_id)) {
                Datadog::CpuTimer::Engine::get().register_thread(
                  tstate.thread_id, native_thread_id, "Thread", tstate_addr);
            }

            // Update the tstate_addr for thread info, so we can access
            // asyncio_tasks_head field from `_PyThreadStateImpl` struct
            // later when we unwind tasks.
            auto thread_info = it->second.get();
            thread_info->tstate_addr = reinterpret_cast<uintptr_t>(tstate_addr);

            // Call back with the copied thread state
            callback(&tstate, *thread_info);
        }
    }
}
