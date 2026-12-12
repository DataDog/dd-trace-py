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

class GreenletInfo
{
  public:
    typedef std::unique_ptr<GreenletInfo> Ptr;
    typedef std::reference_wrapper<GreenletInfo> Ref;
    typedef uintptr_t ID;

    ID greenlet_id = 0;
    TaskName name;
    PyObject* frame = NULL;
    // Native ID of the thread that tracked the greenlet
    unsigned long native_id = 0;

    GreenletInfo(ID id, PyObject* frame, TaskName name)
      : greenlet_id(id)
      , name(std::move(name))
      , frame(frame)
    {
    }

    void unwind(EchionSampler& echion, PyObject*, PyThreadState*, FrameStack&);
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
