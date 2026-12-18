#pragma once

#include <cstdint>

namespace Datadog {
enum SampleType : std::uint16_t
{
    Invalid = 0,
    CPU = 1 << 0,
    Wall = 1 << 1,
    Exception = 1 << 2,
    LockAcquire = 1 << 3,
    LockRelease = 1 << 4,
    Allocation = 1 << 5,
    Heap = 1 << 6,
    GPUTime = 1 << 7,
    GPUMemory = 1 << 8,
    GPUFlops = 1 << 9,
    // GC columns sit in All like GPU: always registered, usually empty until
    // the opt-in collector pushes samples. Empty-column cleanup is a later bulk.
    GC = 1 << 10,
    All = CPU | Wall | Exception | LockAcquire | LockRelease | Allocation | Heap | GPUTime | GPUMemory | GPUFlops | GC
};

// Closed set of pymalloc domains we label on allocation/heap samples.
// Stringification lives in Sample::push_allocator_domain so callers can pass
// the enum around (and so values can be interned later without changing the API).
enum class AllocatorDomain : std::uint8_t
{
    obj,
    mem,
    raw,
    unknown,
};

// Every Sample object has a corresponding `values` vector, since libdatadog expects contiguous values per sample.
// The index into that vector is determined by the configured sample types, which is encoded below.
struct ValueIndex
{
    unsigned short cpu_time;
    unsigned short cpu_count;
    unsigned short wall_time;
    unsigned short wall_count;
    unsigned short exception_count;
    unsigned short lock_acquire_time;
    unsigned short lock_acquire_count;
    unsigned short lock_release_time;
    unsigned short lock_release_count;
    unsigned short alloc_space;
    unsigned short alloc_count;
    unsigned short heap_space;
    unsigned short heap_count;
    unsigned short gpu_time;
    unsigned short gpu_count;
    unsigned short gpu_alloc_space;
    unsigned short gpu_alloc_count;
    unsigned short gpu_flops;
    unsigned short gpu_flops_samples; // Should be "count," but flops is already a count
    unsigned short gc_time;
    unsigned short gc_count;
};

} // namespace Datadog
