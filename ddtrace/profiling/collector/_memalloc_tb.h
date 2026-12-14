#pragma once

#include <Python.h>

#include <cstddef>
#include <cstdint>

// Include Sample class header to enable calling functions from Sample.cpp
#include "sample.hpp"

class traceback_t
{
  public:
    /* Sample object storing the stacktrace */
    Datadog::Sample sample;

    /* Monotonic timestamp of when this allocation was sampled.
     * Used at export time to compute object age for lifecycle analysis. */
    int64_t birth_ns = 0;

    /* The block's size and the live-heap count of its sample, so that a realloc that shrinks the block can reweigh
     * the sample. */
    size_t live_size = 0;
    int64_t heap_count = 0;

    /* Constructor - also collects frames from the current Python frame chain. */
    traceback_t(size_t size, size_t weighted_size, uint16_t max_nframe, PyMemAllocatorDomain domain);

    ~traceback_t() = default;

    /* Initialize/populate this traceback with allocation data and collect frames.
     * Assumes sample buffers are already clean (cleared when returned to pool).
     * Stack walking uses direct CPython struct reads to avoid allocator reentry
     * from refcount churn while still collecting Python frames.*/
    void init_sample(size_t size, size_t weighted_size, uint16_t max_nframe, PyMemAllocatorDomain domain);

    // Non-copyable, non-movable
    traceback_t(const traceback_t&) = delete;
    traceback_t& operator=(const traceback_t&) = delete;
    traceback_t(traceback_t&&) = delete;
    traceback_t& operator=(traceback_t&&) = delete;
};

/* The maximum number of frames we can collect for a traceback
 * Limited by the backend's maximum accepted frame count */
#define TRACEBACK_MAX_NFRAME 600

/* Hard cap on raw frame-chain traversal.
 * Keep this separate from TRACEBACK_MAX_NFRAME so skipped or malformed frames
 * cannot leave the allocator-hook walk effectively unbounded. Set above the
 * backend frame limit while still keeping allocator-hook traversal finite. */
#define TRACEBACK_MAX_WALKED_NFRAME 1024

/* The maximum number of traceback samples we can store in the heap profiler */
#define TRACEBACK_ARRAY_MAX_COUNT UINT16_MAX
