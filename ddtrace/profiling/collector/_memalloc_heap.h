#pragma once

#include <Python.h>

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* The maximum heap sample size is the maximum value we can store in a heap_tracker_t.allocated_memory */
#define MAX_HEAP_SAMPLE_SIZE UINT32_MAX

[[nodiscard]] bool
memalloc_heap_tracker_init_no_cpython(uint32_t sample_size);
void
memalloc_heap_tracker_deinit_no_cpython(void);

/* Test helper: reseed the running heap tracker's PRNG with seed and store its next sampling target in
 * sample_size. Returns false if the heap tracker is not initialized. */
[[nodiscard]] bool
memalloc_heap_test_next_sample_size_no_cpython(uint64_t seed, uint64_t* sample_size);

/* Test helper: reseed the running heap tracker's PRNG with seed and store in sum the total
 * heap-live-samples count of n sampled allocations of the given size. Returns false if the heap
 * tracker is not initialized. */
[[nodiscard]] bool
memalloc_heap_test_live_count_sum_no_cpython(size_t size, uint64_t seed, uint64_t n, uint64_t* sum);

void
memalloc_heap_no_cpython(void);

void
memalloc_heap_track_invokes_cpython(uint16_t max_nframe, void* ptr, size_t size, PyMemAllocatorDomain domain);
void
memalloc_heap_untrack_no_cpython(void* ptr);
/* Track a realloc of old_ptr (possibly NULL) to new_ptr. As an allocation event, a realloc of the block last
 * reallocated counts only what it grew by. In the live heap, the block keeps its sample at new_ptr unless this
 * realloc takes a new one. */
void
memalloc_heap_retrack_invokes_cpython(uint16_t max_nframe,
                                      void* old_ptr,
                                      void* new_ptr,
                                      size_t new_size,
                                      PyMemAllocatorDomain domain);

void
memalloc_heap_postfork_child(void);
