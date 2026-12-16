#pragma once

#define PY_SSIZE_T_CLEAN
#define Py_BUILD_CORE
#include <Python.h>

#include <algorithm>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <random>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <echion/cache.h>
#include <echion/config.h>
#include <echion/cpython/asyncio_debug.h>
#include <echion/frame.h>
#include <echion/interp.h>
#include <echion/strings.h>
#include <echion/threads.h>

#include "constants.hpp"
#include "stack_renderer.hpp"

// Forward declaration
class Frame;

// Identity of the frame that separates the asyncio machinery from the pure Python stack.
// We memoize the interned name and filename rather than a Frame cache key: the cache key
// mixes in the bytecode offset, so it only matches the boundary frame while it sits on the
// very instruction it happened to be on when we first identified it.
struct BoundaryFrame
{
    StringTable::Key name = 0;
    StringTable::Key filename = 0;
};

class EchionSampler
{
    // Thread Info map (Thread ID -> ThreadInfo)
    std::unordered_map<uintptr_t, ThreadInfo::Ptr> thread_info_map_;
    std::mutex thread_info_map_lock_;

    // Task Link maps (Task -> Task relationships)
    std::unordered_map<PyObject*, PyObject*> task_link_map_;
    std::unordered_map<PyObject*, PyObject*> weak_task_link_map_;
    std::mutex task_link_map_lock_;

    // Greenlet maps
    // Native thread ID -> the leaves among the greenlets tracked on that thread (see GreenletLeaves). An entry is
    // added when the thread tracks its first greenlet and is never removed (the tracked greenlets of the thread point
    // to it), so there is one per thread that ever tracked a greenlet. Declared before greenlet_info_map_ so that it
    // outlives the GreenletInfo objects, which remove themselves from it when they are destroyed.
    std::unordered_map<uintptr_t, GreenletLeaves> greenlet_thread_leaves_;
    std::unordered_map<GreenletInfo::ID, GreenletInfo::Ptr> greenlet_info_map_;
    // The children linked to each greenlet in greenlet_parent_map_. A greenlet has an entry only while it has
    // children, so a switch can tell whether its target is a parent, and a parent that finishes can unlink its
    // children, without scanning greenlet_parent_map_. Kept in step with greenlet_parent_map_ under
    // greenlet_info_map_lock.
    std::unordered_map<GreenletInfo::ID, std::unordered_set<GreenletInfo::ID>> greenlet_children_map_;
    std::unordered_map<GreenletInfo::ID, GreenletInfo::ID> greenlet_parent_map_;
    std::mutex greenlet_info_map_lock_;

    // Asyncio state. init_asyncio runs on Python threads, usually after the sampling thread has started.
    std::atomic<PyObject*> asyncio_scheduled_tasks_{ nullptr };
    std::atomic<PyObject*> asyncio_eager_tasks_{ nullptr };
    std::atomic<bool> asyncio_initialized_{ false };
    std::atomic<size_t> asyncio_interpreter_tasks_head_offset_{ 0 };
    std::atomic<size_t> asyncio_thread_tasks_head_offset_{ 0 };
    std::atomic<size_t> asyncio_thread_running_task_offset_{ 0 };

    // Task unwinding state
    std::optional<BoundaryFrame> asyncio_boundary_frame_;
    std::optional<BoundaryFrame> uvloop_boundary_frame_;
    // Linked children that were missing from the last Task snapshot. Always a subset of the keys of
    // task_link_map_ and weak_task_link_map_ respectively. Guarded by task_link_map_lock_.
    std::unordered_set<PyObject*> missing_link_children_;
    std::unordered_set<PyObject*> missing_weak_link_children_;

    // Sampling-thread scratch buffer. Only the single sampling thread
    // (Sampler::sampling_thread) touches this. unwind_frame clears it on
    // entry; reusing the hash table across calls eliminates per-call
    // allocator churn.
    std::unordered_set<PyObject*> seen_frames_scratch_;

    // This GC frame is sample-local ambient state. Nested scopes
    // intentionally suppress it while suspended greenlet stacks are unwound.
    // The pointer is borrowed and used as an address only by the sampling thread.
    PyObject* current_gc_frame_ = nullptr;

    // Whether a sampled thread had a tracked asyncio loop, and the accumulated asyncio task count, in the current
    // sampling cycle. When thread subsampling is enabled (_DD_PROFILING_STACK_MAX_THREADS), these only reflect the
    // sampled subset, not all threads in the process. Only accessed from the sampling thread, so no lock/atomic is
    // needed.
    bool asyncio_loop_tracked_ = false;
    size_t asyncio_task_count_ = 0;

    // Maximum number of frames to collect for plain thread stacks.
    size_t stack_max_frames_ = g_default_max_nframes;

    // Maximum number of leaf tasks / greenlets to unwind and emit per cycle.
    // 0 means unlimited.
    unsigned int max_tasks_per_sample_ = g_default_max_tasks_per_sample;

    // RNG used to sample tasks and greenlets.
    std::minstd_rand rng_{ std::random_device{}() };

    // Caches
    StringTable string_table_;
    LRUCache<uintptr_t, Frame> frame_cache_;
#if PY_VERSION_HEX >= 0x030e0000
    struct InterpreterCodeGeneration
    {
        int64_t interpreter_id = 0;
        uint64_t generation = 0;
    };

    // Code object generation of each interpreter seen in the previous sampling cycle.
    std::vector<InterpreterCodeGeneration> code_object_generations_;
#endif

    // Stack renderer for outputting samples
    Datadog::StackRenderer renderer_;

  public:
    class GCFrameScope
    {
        EchionSampler& echion_;
        PyObject* previous_;

      public:
        GCFrameScope(EchionSampler& echion, PyObject* frame)
          : echion_(echion)
          , previous_(echion.current_gc_frame_)
        {
            echion_.current_gc_frame_ = frame;
        }

        ~GCFrameScope() { echion_.current_gc_frame_ = previous_; }

        GCFrameScope(const GCFrameScope&) = delete;
        GCFrameScope& operator=(const GCFrameScope&) = delete;
    };

    EchionSampler(size_t frame_cache_capacity = 1024)
      : frame_cache_(frame_cache_capacity)
    {
    }
    ~EchionSampler() = default;

    Datadog::StackRenderer& renderer() { return renderer_; }

    std::unordered_map<uintptr_t, ThreadInfo::Ptr>& thread_info_map() { return thread_info_map_; }
    std::mutex& thread_info_map_lock() { return thread_info_map_lock_; }

    std::unordered_map<PyObject*, PyObject*>& task_link_map() { return task_link_map_; }
    std::unordered_map<PyObject*, PyObject*>& weak_task_link_map() { return weak_task_link_map_; }
    std::mutex& task_link_map_lock() { return task_link_map_lock_; }

  private:
    // Remove the links of children that are missing from two Task snapshots in a row. A child can be
    // missing from one snapshot without having finished: it may have been created and linked after the
    // snapshot was taken, or the lock-free snapshot may have failed to read it. Removing its link then
    // would detach it from its parent for the rest of its life.
    // A child that finished before any snapshot saw it is missing from every snapshot, so it is removed
    // as well. Requiring the child to have been seen first would keep such links forever.
    static void prune_links(std::unordered_map<PyObject*, PyObject*>& links,
                            std::unordered_set<PyObject*>& missing_children,
                            const std::unordered_set<PyObject*>& live_task_origins)
    {
        for (auto it = links.begin(); it != links.end();) {
            PyObject* child = it->first;
            if (live_task_origins.find(child) != live_task_origins.end()) {
                missing_children.erase(child);
                ++it;
            } else if (missing_children.erase(child) > 0) {
                it = links.erase(it);
            } else {
                missing_children.insert(child);
                ++it;
            }
        }
    }

  public:
    // Linking a child gives it the full grace period of prune_links, even if a finished Task at the same
    // address was missing from the last snapshot.
    // The caller must hold task_link_map_lock_.
    void link_task(PyObject* parent, PyObject* child)
    {
        task_link_map_[child] = parent;
        missing_link_children_.erase(child);
    }

    // The caller must hold task_link_map_lock_.
    void weak_link_task(PyObject* parent, PyObject* child)
    {
        weak_task_link_map_[child] = parent;
        missing_weak_link_children_.erase(child);
    }

    // The caller must hold task_link_map_lock_.
    void prune_task_links(const std::unordered_set<PyObject*>& live_task_origins)
    {
        prune_links(task_link_map_, missing_link_children_, live_task_origins);
    }

    // The caller must hold task_link_map_lock_.
    void prune_weak_task_links(const std::unordered_set<PyObject*>& live_task_origins)
    {
        prune_links(weak_task_link_map_, missing_weak_link_children_, live_task_origins);
    }

    std::unordered_map<uintptr_t, GreenletLeaves>& greenlet_thread_leaves() { return greenlet_thread_leaves_; }
    std::unordered_map<GreenletInfo::ID, GreenletInfo::Ptr>& greenlet_info_map() { return greenlet_info_map_; }
    std::unordered_map<GreenletInfo::ID, std::unordered_set<GreenletInfo::ID>>& greenlet_children_map()
    {
        return greenlet_children_map_;
    }
    std::unordered_map<GreenletInfo::ID, GreenletInfo::ID>& greenlet_parent_map() { return greenlet_parent_map_; }
    std::mutex& greenlet_info_map_lock() { return greenlet_info_map_lock_; }

    PyObject* asyncio_scheduled_tasks() const { return asyncio_scheduled_tasks_.load(std::memory_order_relaxed); }
    PyObject* asyncio_eager_tasks() const { return asyncio_eager_tasks_.load(std::memory_order_relaxed); }
    bool asyncio_initialized() const { return asyncio_initialized_.load(std::memory_order_relaxed); }

#if PY_VERSION_HEX >= 0x030e0000
    // The TaskObj layout Echion's task unwinding was compiled against. Runtime AsyncioDebug tables must match it
    // exactly before their list-head offsets are used.
    static AsyncioTaskLayout asyncio_mirror_task_layout()
    {
        return AsyncioTaskLayout{ sizeof(TaskObj),
                                  offsetof(TaskObj, task_name),
                                  offsetof(TaskObj, task_awaited_by),
                                  offsetof(TaskObj, task_is_task),
                                  offsetof(TaskObj, task_awaited_by_is_set),
                                  offsetof(TaskObj, task_coro),
                                  offsetof(TaskObj, task_node) };
    }
#endif

    void set_asyncio_offsets(const AsyncioOffsets& offsets)
    {
        asyncio_interpreter_tasks_head_offset_.store(offsets.interpreter_tasks_head, std::memory_order_relaxed);
        asyncio_thread_tasks_head_offset_.store(offsets.thread_tasks_head, std::memory_order_relaxed);
        asyncio_thread_running_task_offset_.store(offsets.thread_running_task, std::memory_order_relaxed);
    }

    size_t asyncio_interpreter_tasks_head_offset() const
    {
        return asyncio_interpreter_tasks_head_offset_.load(std::memory_order_relaxed);
    }

    size_t asyncio_thread_tasks_head_offset() const
    {
        return asyncio_thread_tasks_head_offset_.load(std::memory_order_relaxed);
    }

    // Offset of asyncio_running_task in _PyThreadStateImpl (Python 3.14+), or 0 when unknown.
    size_t asyncio_thread_running_task_offset() const
    {
        return asyncio_thread_running_task_offset_.load(std::memory_order_relaxed);
    }

    void init_asyncio(PyObject* scheduled_tasks, PyObject* eager_tasks)
    {
        asyncio_scheduled_tasks_.store(scheduled_tasks, std::memory_order_relaxed);
        asyncio_eager_tasks_.store((eager_tasks != Py_None) ? eager_tasks : nullptr, std::memory_order_relaxed);
        asyncio_initialized_.store(true, std::memory_order_relaxed);
    }

    std::optional<BoundaryFrame>& asyncio_boundary_frame() { return asyncio_boundary_frame_; }
    std::optional<BoundaryFrame>& uvloop_boundary_frame() { return uvloop_boundary_frame_; }

    std::unordered_set<PyObject*>& seen_frames_scratch() { return seen_frames_scratch_; }

    PyObject* current_gc_frame() const { return current_gc_frame_; }
    [[nodiscard]] GCFrameScope use_gc_frame(PyObject* frame) { return GCFrameScope(*this, frame); }

    void reset_cycle_counts()
    {
        asyncio_loop_tracked_ = false;
        asyncio_task_count_ = 0;
    }
    void mark_asyncio_loop_tracked() { asyncio_loop_tracked_ = true; }
    bool asyncio_loop_tracked() const { return asyncio_loop_tracked_; }
    void add_asyncio_task_count(size_t count) { asyncio_task_count_ += count; }
    size_t asyncio_task_count() const { return asyncio_task_count_; }

    void set_max_frames(size_t max_frames) { stack_max_frames_ = std::max<size_t>(max_frames, 1); }
    [[nodiscard]] size_t stack_max_frames() const { return stack_max_frames_; }

    unsigned int max_tasks_per_sample() const { return max_tasks_per_sample_; }
    void set_max_tasks_per_sample(unsigned int value) { max_tasks_per_sample_ = value; }

    std::minstd_rand& rng() { return rng_; }

    // Accessor for StringTable operations
    StringTable& string_table() { return string_table_; }
    const StringTable& string_table() const { return string_table_; }

    // Accessor for frame cache operations
    LRUCache<uintptr_t, Frame>& frame_cache() { return frame_cache_; }

    // Clears every cache keyed by a CPython object address (code objects and their name/filename strings), since
    // CPython 3.14 can free and reuse them together. Sampling thread only: lookups return references into the table.
    void invalidate_frame_identity_cache()
    {
        frame_cache_.clear();
        string_table_.clear();
        renderer_.clear_string_id_cache();
        asyncio_boundary_frame_.reset();
        uvloop_boundary_frame_.reset();
    }

#if PY_VERSION_HEX >= 0x030e0000
    // CPython keeps a code object generation per interpreter, but the frame identity caches are shared by all
    // interpreters, so a generation change or removal of any one interpreter thrashes them for every interpreter.
    // Returns false, after invalidating, when the snapshot is incomplete and the cycle must not be sampled.
    bool validate_code_object_generations(const std::vector<InterpreterInfo>& interpreters,
                                          bool all_interpreter_data_captured)
    {
        if (!all_interpreter_data_captured || interpreters.empty()) {
            invalidate_frame_identity_cache();
            code_object_generations_.clear();
            return false;
        }

        // Invalidate only if a previously seen interpreter is gone or its generation changed. A newly added interpreter
        // has nothing cached yet, so it is only recorded.
        for (const auto& previous : code_object_generations_) {
            const auto current = std::find_if(interpreters.begin(), interpreters.end(), [&](const auto& interpreter) {
                return interpreter.id == previous.interpreter_id;
            });
            if (current == interpreters.end() || current->code_object_generation != previous.generation) {
                invalidate_frame_identity_cache();
                break;
            }
        }

        code_object_generations_.clear();
        for (const auto& interpreter : interpreters) {
            code_object_generations_.push_back({ interpreter.id, interpreter.code_object_generation });
        }
        return true;
    }
#endif

    void postfork_child()
    {
        // Re-init mutexes (placement new to avoid UB)
        new (&thread_info_map_lock_) std::mutex;
        new (&task_link_map_lock_) std::mutex;
        new (&greenlet_info_map_lock_) std::mutex;

        // Reset string_table mutex
        string_table_.postfork_child();

        // Reset frame cache. Use postfork_child (placement new) instead of std::list::clear
        // because the Sampling Thread may have been modifying the cache when fork
        // took its snapshot. Traversing a corrupted list to free nodes would crash.
        frame_cache_.postfork_child();
#if PY_VERSION_HEX >= 0x030e0000
        new (&code_object_generations_) std::vector<InterpreterCodeGeneration>();
#endif

        // Also use placement new for all containers touched by the sampling thread.
        // Using placement new means the existing containers are abandoned and
        // their memory leaked in the child and we may lose some data (e.g. relationships
        // between asyncio Tasks).
        // However, this is the only way to safely continue working after fork.
        new (&thread_info_map_) std::unordered_map<uintptr_t, ThreadInfo::Ptr>();
        new (&task_link_map_) std::unordered_map<PyObject*, PyObject*>();
        new (&weak_task_link_map_) std::unordered_map<PyObject*, PyObject*>();
        new (&greenlet_thread_leaves_) std::unordered_map<uintptr_t, GreenletLeaves>();
        new (&greenlet_info_map_) std::unordered_map<GreenletInfo::ID, GreenletInfo::Ptr>();
        new (&greenlet_children_map_) std::unordered_map<GreenletInfo::ID, std::unordered_set<GreenletInfo::ID>>();
        new (&greenlet_parent_map_) std::unordered_map<GreenletInfo::ID, GreenletInfo::ID>();
        new (&missing_link_children_) std::unordered_set<PyObject*>();
        new (&missing_weak_link_children_) std::unordered_set<PyObject*>();

        asyncio_boundary_frame_.reset();
        uvloop_boundary_frame_.reset();
        asyncio_loop_tracked_ = false;
        asyncio_task_count_ = 0;
        rng_ = std::minstd_rand{ std::random_device{}() };

        new (&seen_frames_scratch_) std::unordered_set<PyObject*>();
        current_gc_frame_ = nullptr;

        // Clear renderer caches to avoid using stale interned IDs from the
        // parent's Profiles Dictionary
        renderer_.postfork_child();
    }
};
