#include <echion/greenlets.h>

#include <echion/echion_sampler.h>

#include <algorithm>
#include <iterator>
#include <mutex>
#include <random>
#include <unordered_set>

#include "dd_wrapper/include/profiler_state.hpp"

// The parent-chain walk runs under the lock that every greenlet switch takes, whatever the frame limit is.
constexpr size_t MAX_GREENLET_PARENT_DEPTH = 512;

void
GreenletInfo::unwind(EchionSampler& echion, PyObject* cur_frame, PyThreadState* tstate, FrameStack& stack)
{
    PyObject* frame_addr = NULL;
#if PY_VERSION_HEX >= 0x030d0000
    if (cur_frame == Py_None) {
        frame_addr = reinterpret_cast<PyObject*>(tstate->current_frame);
    } else {
        // cur_frame may be a stale pointer if the greenlet finished between
        // the snapshot (Phase 1) and unwind (Phase 2). Use copy_type to read
        // safely instead of dereferencing directly.
        struct _frame frame_copy;
        if (copy_type(cur_frame, frame_copy))
            return;

        frame_addr = reinterpret_cast<PyObject*>(frame_copy.f_frame);
    }
#elif PY_VERSION_HEX >= 0x030b0000
    if (cur_frame == Py_None) {
        _PyCFrame cframe;
        _PyCFrame* cframe_addr = tstate->cframe;
        if (copy_type(cframe_addr, cframe)) {
            return;
        }

        frame_addr = reinterpret_cast<PyObject*>(cframe.current_frame);
    } else {
        // cur_frame may be a stale pointer if the greenlet finished between
        // the snapshot (Phase 1) and unwind (Phase 2). Use copy_type to read
        // safely instead of dereferencing directly.
        struct _frame frame_copy;
        if (copy_type(cur_frame, frame_copy))
            return;
        frame_addr = reinterpret_cast<PyObject*>(frame_copy.f_frame);
    }
#else // Python < 3.11
    frame_addr = cur_frame == Py_None ? reinterpret_cast<PyObject*>(tstate->frame) : cur_frame;
#endif
    unwind_frame(echion, frame_addr, stack, echion.seen_frames_scratch(), MAX_STACK_UNWIND_SAFETY_LIMIT, false);
}

GreenletSnapshots
snapshot_greenlets(EchionSampler& echion, unsigned long native_id)
{
    GreenletSnapshots snapshots;

    // record_greenlet_switch() takes this lock on every greenlet switch, so the work done here blocks the
    // application. Beyond one pass over the maps, it is bounded by max_tasks_per_sample (unless that is 0).
    const std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());

    auto& greenlet_info_map = echion.greenlet_info_map();
    auto& greenlet_parent_map = echion.greenlet_parent_map();
    auto& greenlet_thread_map = echion.greenlet_thread_map();

    if (greenlet_thread_map.find(native_id) == greenlet_thread_map.end())
        return snapshots;

    std::unordered_set<GreenletInfo::ID> parent_greenlets;
    parent_greenlets.reserve(greenlet_parent_map.size());

    // Collect all parent greenlets
    std::transform(greenlet_parent_map.cbegin(),
                   greenlet_parent_map.cend(),
                   std::inserter(parent_greenlets, parent_greenlets.begin()),
                   [](const std::pair<GreenletInfo::ID, GreenletInfo::ID>& kv) { return kv.second; });

    // Select the leaf greenlets before copying names or walking parent chains. The first on-CPU leaf is always
    // kept; the others are chosen by reservoir sampling (Algorithm R).
    const size_t max_tasks = echion.max_tasks_per_sample();
    auto& rng = echion.rng();
    const GreenletInfo* on_cpu_leaf = nullptr;
    std::vector<const GreenletInfo*> off_cpu_leaves;
    off_cpu_leaves.reserve(max_tasks > 0 ? std::min(max_tasks, greenlet_info_map.size()) : greenlet_info_map.size());
    size_t n_off_cpu_leaves = 0;
    for (auto& [gid, greenlet] : greenlet_info_map) {
        if (parent_greenlets.contains(gid))
            continue;

        if (greenlet->frame == FRAME_NOT_SET) {
            // The greenlet has not been started yet or has finished
            continue;
        }

        if (greenlet->frame == Py_None && on_cpu_leaf == nullptr) {
            on_cpu_leaf = greenlet.get();
            continue;
        }

        if (max_tasks == 0 || off_cpu_leaves.size() < max_tasks) {
            off_cpu_leaves.push_back(greenlet.get());
        } else {
            std::uniform_int_distribution<size_t> dist(0, n_off_cpu_leaves);
            const size_t j = dist(rng);
            if (j < max_tasks) {
                off_cpu_leaves[j] = greenlet.get();
            }
        }
        ++n_off_cpu_leaves;
    }
    snapshots.n_leaves = n_off_cpu_leaves + (on_cpu_leaf != nullptr ? 1 : 0);
    if (snapshots.n_leaves == 0) {
        return snapshots;
    }

    // The on-CPU leaf takes one of the max_tasks slots. Dropping a uniformly chosen entry keeps the others a uniform
    // sample.
    if (on_cpu_leaf != nullptr && max_tasks > 0 && off_cpu_leaves.size() == max_tasks) {
        std::uniform_int_distribution<size_t> dist(0, max_tasks - 1);
        off_cpu_leaves[dist(rng)] = off_cpu_leaves.back();
        off_cpu_leaves.pop_back();
    }

    // Each parent adds at least one frame to the stack, and rendering cuts it at the sample's frame limit keeping the
    // leaf side, so deeper parents would not be shown. The walk goes one parent past the limit because the leaf may
    // add no frames (if its frame cannot be read): a chain cut here then still exceeds the limit, so the renderer
    // marks the stack truncated. For such chains, "<N frames omitted>" is a lower bound.
    const size_t max_parent_depth =
      std::min<size_t>(Datadog::ProfilerState::get().max_nframes, MAX_GREENLET_PARENT_DEPTH - 1) + 1;
    // Reuse visited set for cycle detection across all leaf greenlets to minimize allocations
    std::unordered_set<GreenletInfo::ID> visited;

    auto snapshot_leaf = [&](const GreenletInfo& greenlet) {
        GreenletSnapshot snap{ greenlet.greenlet_id, greenlet.name, greenlet.frame, {} };
        ++snapshots.copied_names;

        auto current_id = greenlet.greenlet_id;
        visited.clear();

        // Safety: prevent infinite loops from cycles or corrupted parent maps
        for (size_t iteration_count = 0; iteration_count < max_parent_depth; ++iteration_count) {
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
            ++snapshots.copied_names;

            // Move up the greenlet chain
            current_id = parent_id;
        }

        snapshots.selected.push_back(std::move(snap));
    };

    snapshots.selected.reserve(off_cpu_leaves.size() + (on_cpu_leaf != nullptr ? 1 : 0));
    if (on_cpu_leaf != nullptr) {
        snapshot_leaf(*on_cpu_leaf);
    }
    for (const GreenletInfo* greenlet : off_cpu_leaves) {
        snapshot_leaf(*greenlet);
    }

    return snapshots;
}
