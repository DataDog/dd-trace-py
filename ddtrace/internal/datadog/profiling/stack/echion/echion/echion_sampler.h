#pragma once

#define PY_SSIZE_T_CLEAN
#define Py_BUILD_CORE
#include <Python.h>

#include <algorithm>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <mutex>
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
#include <echion/vm.h>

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

// The link of an asyncio child (a Task or Future) to its parent Task.
struct TaskLink
{
    PyObject* parent = nullptr;
    // Whether the child was missing from the last Task snapshot that pruned the links.
    bool missing_from_last_snapshot = false;
};

using TaskLinkMap = std::unordered_map<PyObject*, TaskLink>; // Indexed by child

// Maximum number of links in each Task link map. Links that do not fit are dropped and counted.
inline constexpr size_t MAX_TASK_LINKS = 1 << 16;

// Number of buckets of each Task link map checked per sampling cycle for children that are done. This bounds the
// memory reads of a cycle, while a map at the cap is still covered within about a hundred cycles.
inline constexpr size_t TASK_LINK_SWEEP_BUCKETS_PER_CYCLE = 1024;

class EchionSampler
{
    // Thread Info map (Thread ID -> ThreadInfo)
    std::unordered_map<uintptr_t, ThreadInfo::Ptr> thread_info_map_;
    std::mutex thread_info_map_lock_;

    // Task Link maps (Task -> Task relationships)
    TaskLinkMap task_link_map_;
    TaskLinkMap weak_task_link_map_;
    std::mutex task_link_map_lock_;
    // Sizes of the maps while with_detached_task_links has them, so that the cap still covers them. Guarded by
    // task_link_map_lock_.
    size_t detached_task_link_count_ = 0;
    size_t detached_weak_task_link_count_ = 0;
    // Links not made because their map was at MAX_TASK_LINKS, since the sampler was created or the process forked.
    std::atomic<size_t> task_link_cap_drops_{ 0 };
    // Next bucket of each map for erase_done_task_links. Only accessed from the sampling thread.
    size_t task_link_sweep_bucket_ = 0;
    size_t weak_task_link_sweep_bucket_ = 0;

    // Greenlet maps
    std::unordered_map<GreenletInfo::ID, GreenletInfo::Ptr> greenlet_info_map_;
    std::unordered_map<GreenletInfo::ID, GreenletInfo::ID> greenlet_parent_map_;
    std::unordered_map<uintptr_t, GreenletInfo::ID> greenlet_thread_map_;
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

    // RNG used for task / greenlet reservoir sampling.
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

    TaskLinkMap& task_link_map() { return task_link_map_; }
    TaskLinkMap& weak_task_link_map() { return weak_task_link_map_; }
    std::mutex& task_link_map_lock() { return task_link_map_lock_; }
    size_t task_link_cap_drops() const { return task_link_cap_drops_.load(std::memory_order_relaxed); }

  private:
    // Remove the links of children that are missing from two Task snapshots in a row. A child can be
    // missing from one snapshot without having finished: it may have been created and linked after the
    // snapshot was taken, or the lock-free snapshot may have failed to read it. Removing its link then
    // would detach it from its parent for the rest of its life.
    // A child that finished before any snapshot saw it is missing from every snapshot, so it is removed
    // as well. Requiring the child to have been seen first would keep such links forever.
    static void prune_links(TaskLinkMap& links, const std::unordered_set<PyObject*>& live_task_origins)
    {
        for (auto it = links.begin(); it != links.end();) {
            TaskLink& link = it->second;
            if (live_task_origins.find(it->first) != live_task_origins.end()) {
                link.missing_from_last_snapshot = false;
                ++it;
            } else if (link.missing_from_last_snapshot) {
                it = links.erase(it);
            } else {
                link.missing_from_last_snapshot = true;
                ++it;
            }
        }
    }

    // Whether the Future at future is still pending. A Task starts with the fields of a Future. A child that was freed
    // can read as anything; it is only kept while it reads as pending, which the cap bounds.
    static bool is_pending_future(PyObject* future)
    {
        fut_state state;
        if (copy_generic(
              reinterpret_cast<uintptr_t>(future) + offsetof(FutureObj, future_state), &state, sizeof(state))) {
            return false;
        }
        return state == STATE_PENDING;
    }

    // Remove the links of children that are done, checking TASK_LINK_SWEEP_BUCKETS_PER_CYCLE buckets from next_bucket
    // on, so that every link is checked once next_bucket has gone round the map.
    static void erase_done_links(TaskLinkMap& links, size_t& next_bucket)
    {
        const size_t bucket_count = links.bucket_count();
        if (next_bucket >= bucket_count) {
            next_bucket = 0;
        }
        const size_t buckets_to_check = std::min(bucket_count, TASK_LINK_SWEEP_BUCKETS_PER_CYCLE);
        for (size_t i = 0; i < buckets_to_check; i++) {
            for (auto it = links.begin(next_bucket); it != links.end(next_bucket);) {
                PyObject* child = it->first;
                // Erasing a link only invalidates the iterators to it.
                ++it;
                if (!is_pending_future(child)) {
                    links.erase(child);
                }
            }
            next_bucket = (next_bucket + 1) % bucket_count;
        }
    }

    // The caller must hold task_link_map_lock_.
    void add_task_link(TaskLinkMap& links, size_t detached_count, PyObject* parent, PyObject* child)
    {
        if (auto it = links.find(child); it != links.end()) {
            it->second = TaskLink{ parent };
            return;
        }
        if (links.size() + detached_count >= MAX_TASK_LINKS) {
            task_link_cap_drops_.fetch_add(1, std::memory_order_relaxed);
            return;
        }
        links.emplace(child, TaskLink{ parent });
    }

    // Make links and weak_links the Task link maps again, with the links made while they were detached. Those are
    // newer, so they replace the links of the same children. links and weak_links are left with the links made while
    // detached, for the caller to free outside the lock.
    void attach_task_links(TaskLinkMap& links, TaskLinkMap& weak_links)
    {
        std::lock_guard<std::mutex> lock(task_link_map_lock_);
        for (const auto& [child, link] : task_link_map_) {
            links.insert_or_assign(child, link);
        }
        for (const auto& [child, link] : weak_task_link_map_) {
            weak_links.insert_or_assign(child, link);
        }
        task_link_map_.swap(links);
        weak_task_link_map_.swap(weak_links);
        detached_task_link_count_ = 0;
        detached_weak_task_link_count_ = 0;
    }

  public:
    // Linking a child gives it the full grace period of prune_links, even if a finished Task at the same
    // address was missing from the last snapshot.
    // The caller must hold task_link_map_lock_.
    void link_task(PyObject* parent, PyObject* child)
    {
        add_task_link(task_link_map_, detached_task_link_count_, parent, child);
    }

    // The caller must hold task_link_map_lock_.
    void weak_link_task(PyObject* parent, PyObject* child)
    {
        add_task_link(weak_task_link_map_, detached_weak_task_link_count_, parent, child);
    }

    // Run process on the Task link maps without holding task_link_map_lock_, so that linking, which the event loop
    // does when it creates Tasks, never waits for work that grows with the number of links. The maps are swapped out
    // for process, then the links made meanwhile are merged back, so the lock is only held for those.
    // Sampling thread only. The links are not in the maps while process runs.
    template<typename Process>
    void with_detached_task_links(Process&& process)
    {
        TaskLinkMap links;
        TaskLinkMap weak_links;
        {
            std::lock_guard<std::mutex> lock(task_link_map_lock_);
            if (task_link_map_.empty() && weak_task_link_map_.empty()) {
                return;
            }
            links.swap(task_link_map_);
            weak_links.swap(weak_task_link_map_);
            detached_task_link_count_ = links.size();
            detached_weak_task_link_count_ = weak_links.size();
        }

        try {
            process(links, weak_links);
        } catch (...) {
            attach_task_links(links, weak_links);
            throw;
        }
        attach_task_links(links, weak_links);
    }

    // Prune the links of children missing from Task snapshots (see prune_links), and return the parents of the
    // remaining strong links. Like links made after the snapshot, links made while pruning are not included.
    // Sampling thread only.
    std::unordered_set<PyObject*> prune_task_links(const std::unordered_set<PyObject*>& live_task_origins)
    {
        std::unordered_set<PyObject*> parents;
        with_detached_task_links([&](TaskLinkMap& links, TaskLinkMap& weak_links) {
            prune_links(links, live_task_origins);
            prune_links(weak_links, live_task_origins);
            for (const auto& [child, link] : links) {
                parents.insert(link.parent);
            }
        });
        return parents;
    }

    // Remove the links of children that are done, which no Task snapshot may cover: the Tasks of an event loop that is
    // not tracked, or whose snapshot fails, are in none. Called once per sampling cycle. Sampling thread only.
    void erase_done_task_links()
    {
        with_detached_task_links([this](TaskLinkMap& links, TaskLinkMap& weak_links) {
            erase_done_links(links, task_link_sweep_bucket_);
            erase_done_links(weak_links, weak_task_link_sweep_bucket_);
        });
    }

    std::unordered_map<GreenletInfo::ID, GreenletInfo::Ptr>& greenlet_info_map() { return greenlet_info_map_; }
    std::unordered_map<GreenletInfo::ID, GreenletInfo::ID>& greenlet_parent_map() { return greenlet_parent_map_; }
    std::unordered_map<uintptr_t, GreenletInfo::ID>& greenlet_thread_map() { return greenlet_thread_map_; }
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

    // The Task link part of postfork_child, which abandons the link maps like the other containers.
    void reset_task_links_after_fork()
    {
        new (&task_link_map_) TaskLinkMap();
        new (&weak_task_link_map_) TaskLinkMap();
        // Maps detached by the sampling thread at fork are abandoned with it.
        detached_task_link_count_ = 0;
        detached_weak_task_link_count_ = 0;
        task_link_cap_drops_.store(0, std::memory_order_relaxed);
        task_link_sweep_bucket_ = 0;
        weak_task_link_sweep_bucket_ = 0;
    }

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
        reset_task_links_after_fork();
        new (&greenlet_info_map_) std::unordered_map<GreenletInfo::ID, GreenletInfo::Ptr>();
        new (&greenlet_parent_map_) std::unordered_map<GreenletInfo::ID, GreenletInfo::ID>();
        new (&greenlet_thread_map_) std::unordered_map<uintptr_t, GreenletInfo::ID>();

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
