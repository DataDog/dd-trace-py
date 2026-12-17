// This file is part of "echion" which is released under MIT.
//
// Copyright (c) 2025 Gabriele N. Tornetta <phoenix1987@gmail.com>.

#pragma once

#define Py_BUILD_CORE
#include <Python.h>

#if PY_VERSION_HEX >= 0x030e0000
#include <internal/pycore_frame.h>
#endif

#include <echion/stacks.h>
#include <echion/task_name.h>

#include <cstddef>
#include <functional>
#include <memory>
#include <utility>
#include <vector>

#define FRAME_NOT_SET Py_False // Sentinel for frame cell

class EchionSampler;
class GreenletInfo;

// The leaf greenlets of one thread, which are the ones a sample of that thread selects from: its tracked greenlets
// that have started, have not finished and have no greenlets linked to them. With these lists, a snapshot does not
// scan every greenlet under greenlet_info_map_lock. Only GreenletInfo adds itself to them and removes itself from
// them (in update_leaf and its destructor), under greenlet_info_map_lock.
class GreenletLeaves
{
  public:
    // Leaves whose frame is Py_None: normally only the greenlet running on the thread.
    const std::vector<GreenletInfo*>& running() const { return running_; }
    // Leaves suspended in a frame.
    const std::vector<GreenletInfo*>& suspended() const { return suspended_; }

  private:
    friend class GreenletInfo;
    std::vector<GreenletInfo*> running_;
    std::vector<GreenletInfo*> suspended_;
};

class GreenletInfo
{
  public:
    typedef std::unique_ptr<GreenletInfo> Ptr;
    typedef std::reference_wrapper<GreenletInfo> Ref;
    typedef uintptr_t ID;

    ID greenlet_id = 0;
    TaskName name;
    // Call update_leaf after changing it.
    PyObject* frame = NULL;

    // thread_leaves holds the leaves of the thread the greenlet runs on, or is null for a greenlet that is not in
    // greenlet_info_map.
    GreenletInfo(ID id, PyObject* frame, TaskName name, GreenletLeaves* thread_leaves = nullptr)
      : greenlet_id(id)
      , name(std::move(name))
      , frame(frame)
      , thread_leaves_(thread_leaves)
    {
    }
    // The leaf lists point to the greenlet, so it cannot be copied or moved.
    GreenletInfo(const GreenletInfo&) = delete;
    GreenletInfo& operator=(const GreenletInfo&) = delete;
    ~GreenletInfo() { leave_leaf_list(); }

    void unwind(EchionSampler& echion, PyObject*, PyThreadState*, FrameStack&);

    // Moves the greenlet to the leaf list of its thread that its frame calls for, or out of the leaf lists if it has
    // not started, has finished or has children in greenlet_children_map. Call it after changing frame or the
    // children linked to the greenlet. The caller holds greenlet_info_map_lock.
    void update_leaf(EchionSampler& echion);

  private:
    void leave_leaf_list();

    GreenletLeaves* thread_leaves_ = nullptr;
    // The list of thread_leaves_ the greenlet is in, if any, and its position there (for O(1) removal).
    std::vector<GreenletInfo*>* leaf_list_ = nullptr;
    size_t leaf_index_ = 0;
};

// Lightweight snapshot of a greenlet's state for unwinding outside the lock.
// Frame pointers may become stale after the lock is released (e.g. if the
// greenlet finishes and the PyFrameObject is freed).  GreenletInfo::unwind()
// reads through them using copy_type(), which safely handles invalid addresses.
struct GreenletSnapshot
{
    GreenletInfo::ID greenlet_id;
    TaskName name;
    PyObject* frame; // potentially-stale address, read via copy_type in unwind
    // Parent chain: (parent_name, parent_frame) pairs in order from immediate parent up
    std::vector<std::pair<TaskName, PyObject*>> parent_chain;
};

struct GreenletSnapshots
{
    // At most max_tasks_per_sample entries (all of them if it is 0); the on-CPU leaf, if any, is first.
    std::vector<GreenletSnapshot> selected;
    // Number of leaf greenlets that could have been selected.
    size_t n_leaves = 0;
    // Number of greenlet names copied under greenlet_info_map_lock: each selected leaf's name and the names in its
    // parent chain.
    size_t copied_names = 0;
};

// Selects the leaf greenlets to unwind for the thread with the given native ID and copies their names and parent
// chains, under greenlet_info_map_lock.
GreenletSnapshots
snapshot_greenlets(EchionSampler& echion, unsigned long native_id);
