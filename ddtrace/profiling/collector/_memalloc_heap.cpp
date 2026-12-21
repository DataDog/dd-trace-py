#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <array>
#include <cassert>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <limits>
#include <memory>
#include <random>
#include <vector>

#include <unistd.h>

#include "_memalloc_debug.h"
#include "_memalloc_gc_guard.hpp"
#include "_memalloc_heap.h"
#include "_memalloc_reentrant.h"
#include "_memalloc_tb.h"
#include "_pymacro.h"
#include "_sampling_gap.h"
#include "clock.hpp"

/* Use Abseil's flat_hash_map for tracking sampled allocations.
 * flat_hash_map provides excellent performance with low memory overhead,
 * using the Swiss Tables algorithm from Abseil.
 *
 * We use a conditional compilation to fall back to std::unordered_map
 * when Abseil is not available (e.g., in Debug builds).
 */
#if defined(NDEBUG) && !defined(DONT_COMPILE_ABSEIL)
#include "absl/container/flat_hash_map.h"
template<typename K, typename V>
using HeapMapType = absl::flat_hash_map<K, V>;
#else
#include <unordered_map>
template<typename K, typename V>
using HeapMapType = std::unordered_map<K, V>;
#endif // defined(NDEBUG) && !defined(DONT_COMPILE_ABSEIL)

/*
   How heap profiler sampling works:

   This is mostly derived from
 https://github.com/google/tcmalloc/blob/master/docs/sampling.md#detailed-treatment-of-weighting-weighting

   We want to explain memory used by the program. We can't track every
   allocation with reasonable overhead, so we sample. We'd like the heap to
   represent what's taking up the most memory. We'd like to see large live
   allocations, or when many small allocations in some part of the code add up
   to a lot of memory usage. So, we choose to sample based on bytes allocated.
   We basically want every byte allocated to have the same probability of being
   represented in the profile. Assume we want an average of one byte out of
   every R allocated sampled. Call R the "sampling interval". In a simplified
   world where every allocation is 1 byte, we can just do a 1/R coin toss for
   every allocation.  This can be simplified by observing that the interval
   between samples done this way follows a geometric distribution with average
   R. We can draw from a geometric distribution to pick the next sample point.
   We set a target for sampling, T, drawn from the geometric distribution with
   average R (see dd_sampling_next_gap in _sampling_gap.h). We count the number
   of bytes allocated, C. For each allocation, we increment C by the size of the
   allocation, and when C >= T, we take a sample, reset C to 0, and re-draw T.

   If we reported just the sampled allocation's sizes, we would significantly
   misrepresent the actual heap size. We're probably going to hit some small
   allocations with our sampling, and reporting their actual size would
   under-represent the size of the heap. Each sampled allocation represents
   roughly R bytes of actual allocated memory. We want to weight our samples
   accordingly, and account for the fact that large allocations are more likely
   to be sampled than small allocations.

   The math for weighting is described in more detail in the tcmalloc docs.
   Basically, any sampled allocation should get an average weight of R, our
   sampling interval. However, this would under-weight allocations larger than R
   bytes, our sampling interval. When we pick the next sampling point, it's
   probably going to be in the middle of an allocation. Bytes of the sampled
   allocation past that point are going to be skipped by our sampling method,
   since we re-draw the target _after_ the allocation. We can correct for this
   by looking at how big the allocation was, and how much it would drive the
   counter C past the target T. The formula W = R + (C - T) expresses this,
   where C is the counter including the sampled allocation. If the allocation
   was large, we are likely to have significantly exceeded T, so the weight will
   be larger. Conversely, if the allocation was small, C - T will likely be
   small, so the allocation gets less weight, and as we get closer to our
   hypothetical 1-byte allocations we'll get closer to a weight of R for each
   allocation. The current code simplifies this a bit. We can also express the
   weight as C + (R - T), and note that on average T should equal R, and just
   drop the (R - T) term and use C as the weight. We might want to use the full
   formula if more testing shows us to be too inaccurate.
 */

/* Recently reallocated blocks and their sizes, so that a realloc is charged only its growth: CPython grows some
   buffers by many small reallocs (str.translate), and charging each its full new size samples nearly every step.
   A block's first realloc is charged in full, as its malloc size is not recorded. Two blocks per set, so that two
   buffers grown in place in turn on one set don't evict each other at every step. Not thread-safe: the heap tracker
   uses it under the GIL. */
class realloc_size_cache_t
{
  public:
    /* The size a realloc of `old_ptr` to `new_size` at `new_ptr` found the block at, or 0 if unknown, remembering
       the block's new size. A block remembered with size 0 counts as unknown, which comes to the same. */
    size_t swap(void* old_ptr, void* new_ptr, size_t new_size)
    {
        set_t& new_set = set_of(new_ptr);
        set_t& old_set = old_ptr == new_ptr ? new_set : set_of(old_ptr);
        size_t old_size = old_ptr != nullptr ? old_set.take(old_ptr) : 0;
        new_set.put(new_ptr, new_size);
        return old_size;
    }

    /* Forget a freed block, so that a reused address starts afresh. */
    void forget(void* ptr) { set_of(ptr).take(ptr); }

    void clear() { sets.fill(set_t{}); }

  private:
    struct entry_t
    {
        void* ptr{ nullptr };
        size_t size{ 0 };
    };
    struct set_t
    {
        entry_t newest;
        entry_t older;

        /* Remove the entry for `ptr`, if any, and return its size; 0 if none. */
        size_t take(void* ptr)
        {
            size_t size;
            if (newest.ptr == ptr) {
                size = newest.size;
                newest = older;
            } else if (older.ptr == ptr) {
                size = older.size;
            } else {
                return 0;
            }
            older = entry_t{};
            return size;
        }

        void put(void* ptr, size_t size)
        {
            older = newest;
            newest = entry_t{ ptr, size };
        }
    };

    static constexpr unsigned SET_BITS = 7;
    std::array<set_t, size_t{ 1 } << SET_BITS> sets{};

    set_t& set_of(void* ptr)
    {
        // Fibonacci hashing spreads the aligned low bits of an address over the sets.
        uint64_t h = static_cast<uint64_t>(reinterpret_cast<uintptr_t>(ptr)) * 11400714819323198485ull;
        return sets[h >> (64 - SET_BITS)];
    }
};

class heap_tracker_t
{
  public:
    /* Constructor - does not make any C Python API calls */
    heap_tracker_t(uint32_t sample_size_val);
    ~heap_tracker_t() = default;

    // Delete copy constructor and assignment operator
    heap_tracker_t(const heap_tracker_t&) = delete;
    heap_tracker_t& operator=(const heap_tracker_t&) = delete;

    /* Remove an allocation at the given address, if we are tracking it. This
     * function accesses the heap tracker data structures. It must be called with the
     * GIL held and must not make any C Python API calls. The traceback is deleted
     * internally if found. */
    void untrack_no_cpython(void* ptr);

    /* Move the sample tracked at `from`, if any, to `to`, for a realloc that moved the block. Must be called with
     * the GIL held and must not make any C Python API calls. */
    void move_no_cpython(void* from, void* to);

    /* The size a realloc of `old_ptr` to `new_size` at `new_ptr` found the block at, or 0 if unknown. Must be
     * called with the GIL held and must not make any C Python API calls. */
    size_t realloc_old_size_no_cpython(void* old_ptr, void* new_ptr, size_t new_size);

    /* Decide whether we should sample an allocation of the given size. Accesses
     * shared state, and must be called with the GIL held and without making any C
     * Python API calls. Returns true if we should sample, and sets allocated_memory_val
     * to the current allocated_memory value. */
    bool should_sample_no_cpython(size_t size, uint64_t* allocated_memory_val, void* replaces = nullptr);

    /* Refit the live sample tracked at `ptr`, if any, to a realloc that took no sample and left the block `size`
     * bytes. `size_known` says whether the realloc knew the block's old size. Must be called with the GIL held and
     * must not make any C Python API calls. */
    void refit_live_sample_no_cpython(void* ptr, size_t size, bool size_known);

    /* Track an allocation that we decided to sample. This updates shared state and
     * must be called with the GIL held and without making any C Python API calls.
     * A sample already tracked at the same address (the one a reallocated block kept)
     * is replaced, and its traceback returned to the pool. */
    void add_sample_no_cpython(void* ptr, std::unique_ptr<traceback_t> tb);

    /* Give up on an allocation we decided to sample because building or exporting its
     * sample threw (e.g. std::bad_alloc). Counts the drop and arms the next sample, so a
     * failure doesn't make every following allocation try to sample. Same requirements
     * as add_sample_no_cpython(). */
    void abandon_failed_sample_no_cpython();

    void export_heap_no_cpython();

    /* Global instance of the heap tracker */
    static heap_tracker_t* instance;

    /* Return the heap-live-samples count for a sampled allocation of the given size: the number of
     * live allocations of that size it represents. Draws from the PRNG, so must be called with the GIL
     * held and without making any C Python API calls. */
    int64_t heap_live_count_no_cpython(size_t size);
    /* heap_live_count_no_cpython for a caller that already holds gil_guard. */
    int64_t heap_live_count_held_no_cpython(size_t size);

    /* The probability p that an allocation of the given size is sampled (see heap_live_count_no_cpython). */
    double sample_probability(size_t size) const;

    /* Traceback pool operations */
    std::unique_ptr<traceback_t> pool_get_with_alloc_data_invokes_cpython(size_t size,
                                                                          size_t weighted_size,
                                                                          uint16_t max_nframe,
                                                                          PyMemAllocatorDomain domain);
    void pool_put_no_cpython(std::unique_ptr<traceback_t> tb);

    /* Reset the heap tracker state after fork in child process */
    void postfork_child();

    /* Test helper: reseed the PRNG with seed and draw a sampling target the way the tracker does. */
    uint64_t test_next_sample_size_no_cpython(uint64_t seed);

    /* Test helper: reseed the PRNG with seed and return the sum of n heap_live_count_no_cpython(size) draws. */
    uint64_t test_heap_live_count_sum_no_cpython(size_t size, uint64_t seed, uint64_t n);

  private:
    uint64_t next_sample_size_no_cpython(uint64_t sample_size);

    /* This function is called from heap_tracker_t::postfork_child() as part of
       the fork handler to reset the sampling state. */
    void reset_sampling_state_no_cpython();

    /* Heap profiler sampling interval */
    uint64_t sample_size;

    /* Per-instance PRNG used by next_sample_size_no_cpython.
     * Declared before current_sample_size so it is initialised first in the
     * constructor member-initialiser list, allowing next_sample_size_no_cpython
     * to be called safely during current_sample_size initialisation.
     * dd_sampling_rng_t stores all state in the object (no global locks), so it
     * is fork-safe (unlike rand). postfork_child() reseeds it so forked children
     * do not replay the parent's sequence. */
    dd_sampling_rng_t rng;
    /* Next heap sample target, in bytes allocated */
    uint64_t current_sample_size;
    /* Tracked allocations - using unique_ptr for automatic memory management */
    HeapMapType<void*, std::unique_ptr<traceback_t>> allocs_m;
    /* Bytes allocated since the last sample was collected */
    uint64_t allocated_memory;

    /* Number of samples silently dropped because allocs_m hit the cap.
     * Accumulated across the lifetime of this tracker instance and surfaced
     * via ProfilerStats so the backend / user can detect data loss. */
    size_t cap_drops{ 0 };

    /* Number of samples dropped because building or exporting them threw (e.g.
     * std::bad_alloc). Surfaced via ProfilerStats like cap_drops. */
    size_t failed_drops{ 0 };

    realloc_size_cache_t realloc_sizes;

    /* Debug guard to assert that GIL-protected critical sections are maintained
     * while accessing the profiler's state */
    memalloc_gil_debug_check_t gil_guard;

    /* Traceback pool - reduces allocation overhead. Access is always under GIL. */
    static constexpr size_t POOL_CAPACITY = 128;
    std::vector<std::unique_ptr<traceback_t>> pool;

    /* Initial capacity of the allocations map */
    static constexpr size_t INITAL_ALLOC_MAP_CAPACITY = 512;
};

// Pool implementation
// _invokes_cpython suffix: calls traceback_t::reset() and constructor which invoke CPython APIs
std::unique_ptr<traceback_t>
heap_tracker_t::pool_get_with_alloc_data_invokes_cpython(size_t size,
                                                         size_t weighted_size,
                                                         uint16_t max_nframe,
                                                         PyMemAllocatorDomain domain)
{
    /* Try to get a traceback from the pool */
    if (!pool.empty()) {
        auto tb = std::move(pool.back());
        pool.pop_back();
        /* Initialize it with the new allocation data */
        tb->init_sample(size, weighted_size, max_nframe, domain);
        return tb;
    }

    /* Pool is empty, create a new traceback */
    return std::make_unique<traceback_t>(size, weighted_size, max_nframe, domain);
}

void
heap_tracker_t::pool_put_no_cpython(std::unique_ptr<traceback_t> tb)
{
    if (!tb) {
        return;
    }

    /* Clear buffers before returning to pool to prevent memory leaks */
    tb->sample.clear();

    /* Try to return the traceback to the pool */
    if (pool.size() < POOL_CAPACITY) {
        pool.push_back(std::move(tb));
    }
    /* If pool is full, tb automatically deletes the traceback when it goes out of scope */
}

uint64_t
heap_tracker_t::next_sample_size_no_cpython(uint64_t sample_size)
{
    /* Draw a sampling target from a geometric distribution with mean
       sample_size. The cap leaves headroom for allocated_memory, which can
       pass the target by one allocation's size.

       NOTE: dd_sampling_next_gap calls log, log1p and floor. They are not
       listed as async-signal-safe by POSIX, but do not use locks in practice.
       We assume they are safe to call from heap_tracker_t::postfork_child. */
    return dd_sampling_next_gap(&rng, static_cast<double>(sample_size), UINT64_MAX / 2);
}

double
heap_tracker_t::sample_probability(size_t size) const
{
    /* p = 1 - (1 - 1/R)^S. expm1 and log1p keep p accurate when S is much smaller than R; with R <= 1 every
       allocation is sampled. */
    if (sample_size <= 1) {
        return 1.0;
    }
    const double s = static_cast<double>(size > 0 ? size : 1);
    const double r = static_cast<double>(sample_size);
    return -std::expm1(s * std::log1p(-1.0 / r));
}

int64_t
heap_tracker_t::heap_live_count_no_cpython(size_t size)
{
    memalloc_gil_debug_guard_t guard(gil_guard);
    return heap_live_count_held_no_cpython(size);
}

int64_t
heap_tracker_t::heap_live_count_held_no_cpython(size_t size)
{
    /* The weight is w = 1 / p, with p = sample_probability(S) (see memalloc_heap_track_invokes_cpython). */
    if (sample_size <= 1) {
        return 1;
    }
    /* p is in (0, 1], so w >= 1. "Not greater than 1" also catches NaN. */
    const double w = 1.0 / sample_probability(size);
    if (!(w > 1.0)) {
        return 1;
    }
    /* Clamp before the cast: converting an out-of-range double to an integer is undefined. With
       R <= UINT32_MAX, w stays below about 4.3e9, so this never triggers in practice. */
    if (w >= 9223372036854775808.0) { /* 2^63 */
        return INT64_MAX;
    }
    /* Round w up with probability equal to its fractional part (to within 2^-53), so the expected
       count is w. Truncating would instead give every allocation sampled with probability above 1/2 a
       count of 1, as little as half its weight. */
    const double whole = std::floor(w);
    const int64_t count = static_cast<int64_t>(whole);
    return dd_sampling_uniform(&rng) < w - whole ? count + 1 : count;
}

/* Seed for a new heap tracker, so processes with the same sample size draw
   different sampling sequences. On Linux and macOS, the only platforms
   memalloc is built on, std::random_device reads the OS (or CPU) entropy
   source. It throws if that source is unavailable; fall back to mixing the
   time, the pid and the tracker's address. */
static uint64_t
initial_rng_seed(const void* tracker)
{
    try {
        std::random_device device;
        return (static_cast<uint64_t>(device()) << 32) ^ static_cast<uint64_t>(device());
    } catch (...) {
        return static_cast<uint64_t>(std::chrono::system_clock::now().time_since_epoch().count()) ^
               (static_cast<uint64_t>(getpid()) * 0x9E3779B97F4A7C15ULL) ^ reinterpret_cast<uintptr_t>(tracker);
    }
}

// Method implementations
heap_tracker_t::heap_tracker_t(uint32_t sample_size_val)
  : sample_size(sample_size_val)
  , rng{ initial_rng_seed(this) }
  , current_sample_size(next_sample_size_no_cpython(sample_size_val))
  , allocated_memory(0)
{
    // Pre-allocate pool capacity to avoid reallocations
    pool.reserve(POOL_CAPACITY);
    // Pre-allocate map capacity to avoid rehashing during ramp-up.
    allocs_m.reserve(INITAL_ALLOC_MAP_CAPACITY);
}

void
heap_tracker_t::untrack_no_cpython(void* ptr)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    realloc_sizes.forget(ptr);

    auto node = allocs_m.extract(ptr);
    if (!node.empty()) {
        pool_put_no_cpython(std::move(node.mapped()));
    }
}

void
heap_tracker_t::refit_live_sample_no_cpython(void* ptr, size_t size, bool size_known)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    auto it = allocs_m.find(ptr);
    if (it == allocs_m.end()) {
        return;
    }
    traceback_t& tb = *it->second;
    /* A live block is sampled with probability p(its size), and weighed 1/p, like a fresh allocation of that size.
       A grown block that was sampled stays sampled: an unsampled one became sampled with probability
       p(growth) = (p(new) - p(old)) / (1 - p(old)), as the growth was charged. A shrunk one stays sampled with
       probability p(new) / p(old). A realloc that did not know the old size charged the whole block, as if the
       block were new, so the block stays sampled only if that sampled it, as a fresh allocation would. */
    bool keep;
    if (!size_known) {
        keep = false;
    } else if (size < tb.live_size) {
        keep = dd_sampling_uniform(&rng) * sample_probability(tb.live_size) < sample_probability(size);
    } else {
        keep = true;
    }
    if (!keep) {
        auto node = allocs_m.extract(it);
        pool_put_no_cpython(std::move(node.mapped()));
        return;
    }
    const int64_t heap_count = heap_live_count_held_no_cpython(size);
    tb.live_size = size;
    tb.sample.reset_heap();
    tb.sample.push_heap(static_cast<int64_t>(size) * heap_count, heap_count);
}

void
heap_tracker_t::move_no_cpython(void* from, void* to)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    /* Rekey the extracted node rather than insert its value anew, which would allocate a node in the
       std::unordered_map fallback, and could throw out of the allocator hook. */
    auto node = allocs_m.extract(from);
    if (!node.empty()) {
        allocs_m.erase(to);
        node.key() = to;
        allocs_m.insert(std::move(node));
    }
}

size_t
heap_tracker_t::realloc_old_size_no_cpython(void* old_ptr, void* new_ptr, size_t new_size)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    return realloc_sizes.swap(old_ptr, new_ptr, new_size);
}

bool
heap_tracker_t::should_sample_no_cpython(size_t size, uint64_t* allocated_memory_val, void* replaces)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    /* A sample size of 0 means heap profiling is disabled: never sample. */
    if (sample_size == 0) {
        return false;
    }

    allocated_memory += size;
    *allocated_memory_val = allocated_memory;

    /* Check if we have enough sample or not */
    if (allocated_memory < current_sample_size) {
        return false;
    }

    /* This cap bounds memory use but creates blind spots: once allocs_m is full,
     * new allocations are not sampled. cap_drops tracks how often this happens
     * so we can observe whether the limit is ever reached in practice. */
    if (allocs_m.size() >= TRACEBACK_ARRAY_MAX_COUNT && !(replaces != nullptr && allocs_m.count(replaces) != 0)) {
        ++cap_drops;
        reset_sampling_state_no_cpython();
        return false;
    }

    return true;
}

void
heap_tracker_t::add_sample_no_cpython(void* ptr, std::unique_ptr<traceback_t> tb)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    auto [it, inserted] = allocs_m.try_emplace(ptr);
    if (!inserted) {
        pool_put_no_cpython(std::move(it->second));
    }
    it->second = std::move(tb);

    // Get ready for the next sample
    reset_sampling_state_no_cpython();
}

void
heap_tracker_t::abandon_failed_sample_no_cpython()
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    ++failed_drops;
    reset_sampling_state_no_cpython();
}

void
heap_tracker_t::export_heap_no_cpython()
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    /* Iterate over live samples and export them */
    for (const auto& [ptr, tb] : allocs_m) {
        (void)ptr; // Suppress unused variable warning
        tb->sample.export_sample();
    }

    auto borrow = Datadog::Sample::profile_borrow();
    auto& stats = borrow.stats();
    stats.set(Datadog::ProfilerStats::Gauge::heap_tracker_count, allocs_m.size());
    stats.set(Datadog::ProfilerStats::Gauge::heap_tracker_cap_drops, cap_drops);
    stats.set(Datadog::ProfilerStats::Gauge::heap_tracker_failed_drops, failed_drops);
}

void
heap_tracker_t::reset_sampling_state_no_cpython()
{
    allocated_memory = 0;
    current_sample_size = next_sample_size_no_cpython(sample_size);
}

void
heap_tracker_t::postfork_child()
{
    // As we're in the child process after fork, we want to make sure that the
    // heap tracker state is consistent before running any Python code. If not,
    // we may end up triggering memory profiler code with an inconsistent state,
    // leading to undefined behaviors and/or crashes, ref: incident-48649.
    // To avoid this, we clear the heap tracker state here.

    // Sample pool contains traceback_t objects, which reference the global
    // Profile state. Global Profile state is reset after fork in
    // Profile::postfork_child()
    pool.clear();

    // Allocations map may contain data from the parent process, and also
    // traceback_t objects may reference invalid Profile state.
    allocs_m.clear();

    cap_drops = 0;
    failed_drops = 0;
    realloc_sizes.clear();

    // Derive a new seed from the inherited state and the child's pid, so the
    // child and its siblings stop replaying the parent's sampling sequence.
    // Unlike initial_rng_seed, this makes no syscall that could fail or block.
    dd_sampling_rng_seed(&rng, dd_sampling_rng_next(&rng) ^ (static_cast<uint64_t>(getpid()) * 0x9E3779B97F4A7C15ULL));

    // Reset the sampling state to start fresh after fork.
    reset_sampling_state_no_cpython();
}

uint64_t
heap_tracker_t::test_next_sample_size_no_cpython(uint64_t seed)
{
    memalloc_gil_debug_guard_t guard(gil_guard);

    dd_sampling_rng_seed(&rng, seed);
    return next_sample_size_no_cpython(sample_size);
}

uint64_t
heap_tracker_t::test_heap_live_count_sum_no_cpython(size_t size, uint64_t seed, uint64_t n)
{
    {
        memalloc_gil_debug_guard_t guard(gil_guard);
        dd_sampling_rng_seed(&rng, seed);
    }
    uint64_t sum = 0;
    for (uint64_t i = 0; i < n; ++i) {
        sum += static_cast<uint64_t>(heap_live_count_no_cpython(size));
    }
    return sum;
}

// Static member definition
heap_tracker_t* heap_tracker_t::instance = nullptr;

/* Public API */

bool
memalloc_heap_tracker_init_no_cpython(uint32_t sample_size)
{
    // TODO(dsn): what should we do if this was already initialized?
    if (!heap_tracker_t::instance) {
        heap_tracker_t::instance = new heap_tracker_t(sample_size);
        return true;
    }
    return false;
}

bool
memalloc_heap_test_next_sample_size_no_cpython(uint64_t seed, uint64_t* sample_size)
{
    if (!heap_tracker_t::instance) {
        return false;
    }
    *sample_size = heap_tracker_t::instance->test_next_sample_size_no_cpython(seed);
    return true;
}

bool
memalloc_heap_test_live_count_sum_no_cpython(size_t size, uint64_t seed, uint64_t n, uint64_t* sum)
{
    if (!heap_tracker_t::instance) {
        return false;
    }
    *sum = heap_tracker_t::instance->test_heap_live_count_sum_no_cpython(size, seed, n);
    return true;
}

void
memalloc_heap_tracker_deinit_no_cpython(void)
{
    // Delete the instance and set to nullptr. We set to nullptr first so that
    // if the destructor releases the GIL, we can use nullptr as a sentinel.
    heap_tracker_t* old_instance = heap_tracker_t::instance;
    heap_tracker_t::instance = nullptr;
    delete old_instance;
}

void
memalloc_heap_untrack_no_cpython(void* ptr)
{
    if (heap_tracker_t::instance) {
        heap_tracker_t::instance->untrack_no_cpython(ptr);
    }
}

/* Take the sample the counter (now `allocated_memory_val`) chose: an allocation event of `alloc_size` bytes, and
 * the live block of `live_size` bytes at `ptr` it leaves. The two differ only for a realloc, whose event is the bytes
 * it added to the block. A realloc's live sample stands for the whole block, also on the first realloc of a block
 * the size cache never saw, so `is_realloc` rather than the sizes picks its weight. Kept out of line so the hooks' fast
 * path, the should_sample check, stays as small as it was. */
__attribute__((noinline)) static bool
memalloc_heap_sample_invokes_cpython(uint16_t max_nframe,
                                     void* ptr,
                                     size_t alloc_size,
                                     size_t live_size,
                                     uint64_t allocated_memory_val,
                                     PyMemAllocatorDomain domain,
                                     bool is_realloc)
{

    /* Skip tracking if we're already inside the malloc hook on this thread.
     * Reentrant tracking would corrupt the heap tracker's data structures. */
    memalloc_reentrant_guard_t guard;
    if (!guard) {
        return false;
    }

    /* PR #14550 — realloc+GC use-after-free crash.
       Prior to Python 3.12, and particularly in Python 3.11, collecting
       tracebacks while intercepting allocations is prone to crashes. We
       currently use the C Python API to collect tracebacks, which can
       do allocations. These allocations can in turn trigger garbage collection,
       allowing other code to run. In the past we've seen this lead to
       GIL release and cause corruption in the memory profiler.

       This can also lead to use-after-free crashes. For example, calling
       realloc to grow a data structure, we can trigger garbage collection which
       visits the data structure. The underlying reallocaiton will have already
       happened (we want to track the new address) but the data structure will
       still point to old memory since our wrapper hasn't returned.

       Python 3.12 doesn't trigger GC during allocation. Instead, a flag is set
       for GC to run later, at a safe point in the interpreter. But for earlier
       versions, we disable GC temporarily. This will allow a small, temporary
       increase in memory usage during sampling. But it is overall cheap (mostly
       just toggling a boolean) and the alternative is hard-to-diagnose crashes.

       RAII guard automatically re-enables GC when it goes out of scope. */
#if defined(PY310_AND_LATER) && !defined(PY312_AND_LATER)
    pygc_temp_disable_guard_t gc_guard;
#endif // defined(PY310_AND_LATER) && !defined(PY312_AND_LATER)

    /* The weight of the allocation is described above, but briefly: it's the
       count of bytes allocated since the last sample, including this one, which
       will tend to be larger for large allocations and smaller for small
       allocations, and close to the average sampling interval so that the sum
       of sample live allocations stays close to the actual heap size */

    // Check that instance is valid before creating traceback
    if (!heap_tracker_t::instance) {
        return false;
    }

    std::unique_ptr<traceback_t> tb;
    // An exception unwinding into CPython's allocator frames would call std::terminate.
    // Drop the sample instead; the allocation itself has already succeeded.
    try {
        tb = heap_tracker_t::instance->pool_get_with_alloc_data_invokes_cpython(
          alloc_size, allocated_memory_val, max_nframe, domain);

        // Stamp the birth time once. it persists across all future export_sample() calls.
        tb->birth_ns = Datadog::get_monotonic_ns();
        tb->sample.push_monotonic_ns(tb->birth_ns);

        // Export allocation sample right away to avoid holding it
        tb->sample.export_sample();
        // Reset the allocation data, keep heap data for tracking
        tb->sample.reset_alloc();
        // pool_get_with_alloc_data_invokes_cpython() creates sample with allocation data only (no heap data)
        // to avoid double-pushing allocation data, we manually push heap data here.
        // Use the weighted size (allocated_memory_val) so the heap profile accounts
        // for sampling, matching the tcmalloc/Go pprof approach: each sampled live
        // allocation represents ~R bytes of heap, not just its own raw size.
        //
        // For heap-live-samples, use the Horvitz-Thompson estimator: w = 1 / p with
        // p = 1 - (1 - 1/R)^S, where S is the allocation size and R is the sampling interval.
        // Every byte is sampled with probability 1/R, so p is the probability that
        // an allocation of S bytes is sampled. Each sampled allocation of size S
        // represents w real allocations of that size in the population. w is rounded
        // to an integer stochastically (see heap_live_count_no_cpython), so live counts
        // stay unbiased.
        int64_t heap_count = heap_tracker_t::instance->heap_live_count_no_cpython(live_size);
        /* A realloc's sample replaces the block's earlier one, and the bytes counted since the last sample are only
           its recent growth, not the block. Weigh the whole block instead, by the same estimator: S * w. */
        int64_t heap_bytes =
          is_realloc ? static_cast<int64_t>(live_size) * heap_count : static_cast<int64_t>(allocated_memory_val);
        tb->sample.push_heap(heap_bytes, heap_count);
        tb->live_size = live_size;
    } catch (...) {
        if (heap_tracker_t::instance) {
            heap_tracker_t::instance->abandon_failed_sample_no_cpython();
        }
        return false;
    }

    // Check that instance is still valid after GIL release in constructor
    if (heap_tracker_t::instance) {
        // Deliberately not caught: an exception from the insert terminates the process. In release builds
        // the map is absl's flat_hash_map, whose insert only allocates when it grows the table, and a
        // growth that throws leaves the map inconsistent, so dropping the sample and carrying on could
        // corrupt the heap tracker. Debug and DD_FAST_BUILD builds use std::unordered_map, which could
        // recover, but behave the same so they don't hide this failure.
        heap_tracker_t::instance->add_sample_no_cpython(ptr, std::move(tb));
        return true;
    }
    // If instance is gone, tb's unique_ptr automatically deletes the traceback
    return false;
}

/* Track a memory allocation in the heap profiler. */
void
memalloc_heap_track_invokes_cpython(uint16_t max_nframe, void* ptr, size_t size, PyMemAllocatorDomain domain)
{
    if (!heap_tracker_t::instance) {
        return;
    }
    uint64_t allocated_memory_val = 0;
    if (!heap_tracker_t::instance->should_sample_no_cpython(size, &allocated_memory_val)) {
        return;
    }
    memalloc_heap_sample_invokes_cpython(max_nframe, ptr, size, size, allocated_memory_val, domain, false);
}

void
memalloc_heap_retrack_invokes_cpython(uint16_t max_nframe,
                                      void* old_ptr,
                                      void* new_ptr,
                                      size_t new_size,
                                      PyMemAllocatorDomain domain)
{
    heap_tracker_t* tracker = heap_tracker_t::instance;
    if (!tracker) {
        return;
    }
    /* Live heap: the block keeps the sample it had, at its new address. */
    if (old_ptr != nullptr && old_ptr != new_ptr) {
        tracker->move_no_cpython(old_ptr, new_ptr);
    }

    /* Allocation events: the realloc allocated only what the block grew by, or the whole block if its old size is
     * unknown, and a realloc that allocated nothing is no event. A sample replaces the block's live sample; without
     * one, the live sample is refitted to the new size. */
    size_t old_size = tracker->realloc_old_size_no_cpython(old_ptr, new_ptr, new_size);
    size_t charge = old_size == 0 ? new_size : (new_size > old_size ? new_size - old_size : 0);
    uint64_t allocated_memory_val = 0;
    if (charge != 0 && tracker->should_sample_no_cpython(charge, &allocated_memory_val, new_ptr) &&
        memalloc_heap_sample_invokes_cpython(
          max_nframe, new_ptr, charge, new_size, allocated_memory_val, domain, true)) {
        return;
    }
    /* The tracker may be gone if sampling released the GIL. */
    if (heap_tracker_t::instance) {
        heap_tracker_t::instance->refit_live_sample_no_cpython(new_ptr, new_size, old_size != 0);
    }
}

void
memalloc_heap_no_cpython(void)
{
    if (heap_tracker_t::instance) {
        heap_tracker_t::instance->export_heap_no_cpython();
    }
}

void
memalloc_heap_postfork_child(void)
{
    if (heap_tracker_t::instance) {
        heap_tracker_t::instance->postfork_child();
    }
}
