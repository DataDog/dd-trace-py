// This file is part of "echion" which is released under MIT.
//
// Copyright (c) 2023 Gabriele N. Tornetta <phoenix1987@gmail.com>.

#pragma once

#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <optional>
#include <unordered_set>
#include <utility>
#include <vector>

#include <echion/config.h>
#include <echion/frame.h>
#include <echion/task_name.h>
#if PY_VERSION_HEX >= 0x030b0000
#include "echion/stack_chunk.h"
#endif // PY_VERSION_HEX >= 0x030b0000
#include <echion/errors.h>

class EchionSampler;

enum class TruncationStatus
{
    // Detection was disabled or could not finish safely.
    Unknown,
    NotTruncated,
    Truncated,
};

struct UnwindResult
{
    size_t frames_added = 0;
    TruncationStatus truncation = TruncationStatus::Unknown;
    // Whether a reported frame belongs to a generator or coroutine. Only unwind_frame sets it.
    bool has_generator_frame = false;

    static UnwindResult Unknown() { return UnwindResult{ 0, TruncationStatus::Unknown }; }
};

// ----------------------------------------------------------------------------
// FrameStack owns the Frames so that they stay valid across cache evictions
// (asyncio unwind_tasks precomputes per-task stacks via Frame::get, which can
// evict entries still referenced from an earlier thread-stack capture).
class FrameStack : public std::vector<Frame>
{
  public:
    using Key = Frame::Key;

    void render(EchionSampler& echion, TruncationStatus truncation);
};

// Forward declaration
class EchionSampler;

// ----------------------------------------------------------------------------
// Primary entry point. The caller supplies the cycle-detection set; callers on
// the sampling thread should pass EchionSampler::seen_frames_scratch() so the
// hash table's capacity is reused across calls instead of reallocated per call.
// seen_frames is cleared on entry.
// Disabling detection always returns Unknown. With detection enabled, only a
// reportable frame beyond the limit proves Truncated; reaching the end proves
// NotTruncated. An incomplete probe (read failure, unreadable frame, cycle, or safety limit) stays Unknown.
UnwindResult
unwind_frame(EchionSampler& echion,
             PyObject* frame_addr,
             FrameStack& stack,
             std::unordered_set<PyObject*>& seen_frames,
             size_t max_frames_to_add,
             bool detect_truncation);

// Convenience variant that owns a local scratch set, for callers that have no
// reusable scratch to share (fuzz harnesses and other callers outside the
// sampling thread). Prefer the primary overload above on the sampling thread.
UnwindResult
unwind_frame(EchionSampler& echion,
             PyObject* frame_addr,
             FrameStack& stack,
             size_t max_frames_to_add,
             bool detect_truncation);

// ----------------------------------------------------------------------------
// Failure to copy the initial C frame aborts unwinding before task/greenlet discovery.
// tstate_remote_addr is the address of the remote PyThreadState.
// When non-null on Python 3.14+, current_frame and datastack_chunk are re-read from that address immediately
// before the stack-chunk copy to reduce the race window between the tstate snapshot and the unwind.
// This should only by null for tests and fuzzing.
Result<UnwindResult>
unwind_python_stack(EchionSampler& echion,
                    PyThreadState* tstate,
                    FrameStack& stack,
                    size_t max_frames,
                    PyThreadState* tstate_remote_addr = nullptr);

// ----------------------------------------------------------------------------
class StackInfo
{
  public:
    TaskName task_name;
    // Numeric task identifier emitted as the "task id" label.
    // Must match _task.task_object_address() (lock profiler) so the backend can
    // correlate stack and lock samples on the timeline.
    uint64_t task_id;
    bool on_cpu;
    FrameStack stack;
    // Truncated when frames of a Task in the stack were left out.
    TruncationStatus truncation = TruncationStatus::Unknown;

    // Per-task override wall-time to use in reservoir sampling.
    // nullopt means "use the thread-level wall time"
    std::optional<int64_t> walltime_ns = std::nullopt;

    StackInfo(TaskName task_name, bool on_cpu, uint64_t task_id)
      : task_name(std::move(task_name))
      , task_id(task_id)
      , on_cpu(on_cpu)
    {
    }
};
