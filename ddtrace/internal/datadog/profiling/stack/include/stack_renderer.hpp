#pragma once

#define PY_SSIZE_T_CLEAN
#include <Python.h>

#if PY_VERSION_HEX >= 0x030c0000
// https://github.com/python/cpython/issues/108216#issuecomment-1696565797
#undef _PyGC_FINALIZED
#endif

#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

#include "dd_wrapper/include/sample.hpp"
#include "origin_task_links.hpp"
#include "span_links.hpp"

#include "echion/frame.h"
#include "echion/timing.h"

namespace Datadog {

enum class MetricType : std::uint8_t
{
    Time,
    Memory
};

namespace internal {

struct StringIdPair
{
    string_id name;
    string_id filename;
};

struct StringIdPairHash
{
    // Hash combining using the golden ratio constant (2^64 / phi).
    // This is a standard technique similar to boost::hash_combine.
    inline size_t operator()(const StringIdPair& p) const noexcept
    {
        uintptr_t h1 = reinterpret_cast<uintptr_t>(p.name.handle);
        uintptr_t h2 = reinterpret_cast<uintptr_t>(p.filename.handle);
        return h1 ^ (h2 * 0x9e3779b97f4a7c15ULL);
    }
};

struct StringIdPairEq
{
    inline bool operator()(const StringIdPair& x, const StringIdPair& y) const noexcept
    {
        return x.name.handle == y.name.handle && x.filename.handle == y.filename.handle;
    }
};

} // namespace internal

struct ThreadState
{
    // Current thread info.  Keeping one instance of this per StackRenderer is sufficient because the renderer visits
    // threads one at a time.
    // The only time this information is revealed is when the sampler observes a thread. When the sampler goes on to
    // process tasks, it needs to place thread-level information in the Sample.
    uintptr_t id = 0;
    unsigned long native_id = 0;
    std::string name;
    microsecond_t wall_time_ns = 0;
    microsecond_t cpu_time_ns = 0;
    // Whether a sample already holds cpu_time_ns. A thread's CPU time goes to one sample per sampling cycle.
    bool cpu_time_charged = false;
    int64_t now_time_ns = 0;
    // The thread's span and origin task links, read once per thread pass before its stack is unwound.
    std::optional<Span> active_span;
    std::optional<OriginTask> origin_task;
};

class StackRenderer
{
    struct SampleDropper
    {
        void operator()(Sample* _sample) const noexcept;
    };

    using SampleHandle = std::unique_ptr<Sample, SampleDropper>;

    SampleHandle sample;
    ThreadState thread_state = {};

    // Caches for interned strings and function IDs. These are used to avoid
    // re-interning the same strings and function IDs multiple times (even though libdatadog
    // deduplicates entries, keeping track of which items have been interned is faster than
    // trying to re-intern them).
    std::unordered_map<StringTable::Key, string_id> string_id_cache;
    std::unordered_map<internal::StringIdPair, function_id, internal::StringIdPairHash, internal::StringIdPairEq>
      function_id_cache;

    void push_thread_context();
    void push_thread_links();
    void charge_cpu_time();

  public:
    StackRenderer();
    void render_thread_begin(PyThreadState* tstate,
                             std::string_view name,
                             microsecond_t wall_time_us,
                             uintptr_t thread_id,
                             unsigned long native_id);
    void render_task_begin(std::string_view task_name,
                           bool on_cpu,
                           uint64_t task_id,
                           std::optional<int64_t> walltime_ns_override = std::nullopt);
    void render_frame(Frame& frame);
    void mark_truncated(size_t count);
    [[nodiscard]] bool frame_limit_reached() const;
    void render_gc_frame();
    // Charges the thread's CPU time to the current sample.
    void render_cpu_time(microsecond_t cpu_time_us);
    // Records the thread's CPU time for render_task_begin to charge to the on-CPU task, if any.
    void defer_cpu_time(microsecond_t cpu_time_us);
    // Starts a sample that carries only the thread's CPU time, when no task sample took it. Returns whether it did.
    bool render_cpu_only_thread_begin();
    void render_native_frame(const std::string& name, const std::string& module);
    void render_stack_end();

    // Drop a partially-built sample without flushing it.
    void abort_sample();

    // Forget the StringTable key to string ID mapping when the keys' string addresses may have been reused.
    void clear_string_id_cache() { string_id_cache.clear(); }

    // Clear caches after fork to avoid using stale interned string/function IDs
    void postfork_child();
};

} // namespace Datadog
