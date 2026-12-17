#include <echion/greenlets.h>

#include <echion/echion_sampler.h>

#include <algorithm>
#include <mutex>
#include <random>
#include <unordered_set>
#include <vector>

// The parent-chain walk runs under the lock that every greenlet switch takes, so it is capped at this many parents.
// The cap does not depend on the frame limit: a parent's frames are only read after the lock is released, and may
// yield none.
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

void
GreenletInfo::leave_leaf_list()
{
    if (leaf_list_ == nullptr) {
        return;
    }
    GreenletInfo* last = leaf_list_->back();
    (*leaf_list_)[leaf_index_] = last;
    last->leaf_index_ = leaf_index_;
    leaf_list_->pop_back();
    leaf_list_ = nullptr;
}

void
GreenletInfo::update_leaf(EchionSampler& echion)
{
    if (thread_leaves_ == nullptr) {
        return;
    }
    std::vector<GreenletInfo*>* wanted = nullptr;
    // A greenlet that has not been started yet or has finished has no frame.
    if (frame != FRAME_NOT_SET && !echion.greenlet_children_map().contains(greenlet_id)) {
        wanted = frame == Py_None ? &thread_leaves_->running_ : &thread_leaves_->suspended_;
    }
    if (wanted == leaf_list_) {
        return;
    }
    leave_leaf_list();
    if (wanted != nullptr) {
        leaf_index_ = wanted->size();
        wanted->push_back(this);
        leaf_list_ = wanted;
    }
}

GreenletSnapshots
snapshot_greenlets(EchionSampler& echion, unsigned long native_id)
{
    GreenletSnapshots snapshots;

    // record_greenlet_switch() takes this lock on every greenlet switch, so the work done here blocks the
    // application. It is bounded by max_tasks_per_sample (unless that is 0) times the length of the parent chains,
    // whatever the number of greenlets.
    const std::lock_guard<std::mutex> guard(echion.greenlet_info_map_lock());

    auto& greenlet_info_map = echion.greenlet_info_map();
    auto& greenlet_parent_map = echion.greenlet_parent_map();
    auto& greenlet_thread_leaves = echion.greenlet_thread_leaves();

    auto thread_leaves = greenlet_thread_leaves.find(native_id);
    if (thread_leaves == greenlet_thread_leaves.end())
        return snapshots;
    const auto& running = thread_leaves->second.running();
    const auto& suspended = thread_leaves->second.suspended();
    snapshots.n_leaves = running.size() + suspended.size();
    if (snapshots.n_leaves == 0) {
        return snapshots;
    }

    // Select the leaf greenlets before copying names or walking parent chains. The first running leaf is always kept
    // as the on-CPU leaf, and takes one of the max_tasks slots. The other leaves are numbered from 0: the other
    // running ones first, then the suspended ones.
    const GreenletInfo* on_cpu_leaf = running.empty() ? nullptr : running.front();
    const size_t n_other_running = running.empty() ? 0 : running.size() - 1;
    const size_t n_others = n_other_running + suspended.size();
    auto other_leaf = [&](size_t i) -> const GreenletInfo* {
        return i < n_other_running ? running[i + 1] : suspended[i - n_other_running];
    };

    const size_t max_tasks = echion.max_tasks_per_sample();
    const size_t n_selected_others =
      max_tasks == 0 ? n_others : std::min(n_others, max_tasks - (on_cpu_leaf != nullptr ? 1 : 0));
    std::vector<const GreenletInfo*> other_leaves;
    other_leaves.reserve(n_selected_others);
    if (n_selected_others == n_others) {
        for (size_t i = 0; i < n_others; i++) {
            other_leaves.push_back(other_leaf(i));
        }
    } else {
        // Floyd's algorithm: a uniform sample of the other leaves, in n_selected_others steps.
        auto& rng = echion.rng();
        std::unordered_set<size_t> chosen;
        chosen.reserve(n_selected_others);
        for (size_t j = n_others - n_selected_others; j < n_others; j++) {
            size_t i = std::uniform_int_distribution<size_t>(0, j)(rng);
            if (!chosen.insert(i).second) {
                i = j;
                chosen.insert(j);
            }
            other_leaves.push_back(other_leaf(i));
        }
    }

    // Reuse visited set for cycle detection across all leaf greenlets to minimize allocations
    std::unordered_set<GreenletInfo::ID> visited;

    auto snapshot_leaf = [&](const GreenletInfo& greenlet) {
        GreenletSnapshot snap{ greenlet.greenlet_id, greenlet.name, greenlet.frame, {} };
        ++snapshots.copied_names;

        auto current_id = greenlet.greenlet_id;
        visited.clear();

        // Safety: prevent infinite loops from cycles or corrupted parent maps
        for (size_t iteration_count = 0; iteration_count < MAX_GREENLET_PARENT_DEPTH; ++iteration_count) {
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

    snapshots.selected.reserve(other_leaves.size() + (on_cpu_leaf != nullptr ? 1 : 0));
    if (on_cpu_leaf != nullptr) {
        snapshot_leaf(*on_cpu_leaf);
    }
    for (const GreenletInfo* greenlet : other_leaves) {
        snapshot_leaf(*greenlet);
    }

    return snapshots;
}
