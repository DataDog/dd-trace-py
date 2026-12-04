#include "stack_renderer.hpp"

#include "origin_task_links.hpp"
#include "sampler.hpp"
#include "span_links.hpp"

#include "dd_wrapper/include/clock.hpp"
#include "dd_wrapper/include/sample_manager.hpp"

#include "echion/echion_sampler.h"
#include "echion/strings.h"
#include <unordered_map>

using namespace Datadog;

void
StackRenderer::SampleDropper::operator()(Sample* _sample) const noexcept
{
    SampleManager::drop_sample(_sample);
}

void
StackRenderer::render_thread_begin(PyThreadState* tstate,
                                   std::string_view name,
                                   int64_t wall_time_us,
                                   uintptr_t thread_id,
                                   unsigned long native_id)
{
    (void)tstate;
    static bool failed = false;
    if (failed) {
        return;
    }

    // Return an incomplete Sample before asking the pool for its replacement.
    sample.reset();
    // Keep acquisition separate from the reset above so start_sample() can reuse the slot we just returned.
    sample.reset(SampleManager::start_sample());
    if (sample == nullptr) {
        std::cerr << "Failed to create a sample.  Stack v2 sampler will be disabled." << std::endl;
        failed = true;
        return;
    }

    // See clock.hpp for platform-specific details.
    const int64_t now_ns = get_monotonic_ns();
    sample->push_monotonic_ns(now_ns);

    // Save the thread information in case we observe a task on the thread
    thread_state.id = thread_id;
    thread_state.native_id = native_id;
    thread_state.name = std::string(name);
    thread_state.now_time_ns = now_ns;
    thread_state.wall_time_ns = 1000 * wall_time_us;
    thread_state.cpu_time_ns = 0; // Walltime samples are guaranteed, but CPU times are not. Initialize to 0
                                  // since we don't know if we'll get a CPU time here.
    thread_state.cpu_time_charged = false;

    // Finalize the thread information we have
    sample->push_threadinfo(static_cast<int64_t>(thread_id), static_cast<int64_t>(native_id), name);
    sample->push_walltime(thread_state.wall_time_ns, 1);

    const std::optional<Span> active_span = SpanLinks::get_instance().get_active_span(SpanLinkKey::thread(thread_id));
    if (active_span) {
        sample->push_span_id(active_span->span_id);
        sample->push_local_root_span_id(active_span->local_root_span_id);
        sample->push_trace_type(std::string_view(active_span->span_type));
    }

    // If this thread is a ThreadPoolExecutor worker running work offloaded by an
    // asyncio task, record the originating task so the sample can be correlated
    // back to it
    const std::optional<OriginTask> origin_task = OriginTaskLinks::get_instance().get_origin_task(thread_id);
    if (origin_task) {
        sample->push_origin_task_id(origin_task->task_id);
        sample->push_origin_task_name(std::string_view(origin_task->task_name));
    }
}

void
StackRenderer::render_cpu_sample_begin(std::string_view name,
                                       microsecond_t cpu_time_us,
                                       uintptr_t thread_id,
                                       unsigned long native_id)
{
    static bool failed = false;
    if (failed) {
        return;
    }
    // Return an incomplete Sample before asking the pool for its replacement.
    sample.reset();
    // Keep acquisition separate from the reset above so start_sample() can reuse the slot we just returned.
    sample.reset(SampleManager::start_sample());
    if (sample == nullptr) {
        std::cerr << "Failed to create a sample.  Stack sampler will be disabled." << std::endl;
        failed = true;
        return;
    }

    const int64_t now_ns = get_monotonic_ns();
    sample->push_monotonic_ns(now_ns);
    sample->push_threadinfo(static_cast<int64_t>(thread_id), static_cast<int64_t>(native_id), name);
    sample->push_cputime(1000 * cpu_time_us, 1);

    thread_state.id = thread_id;
    thread_state.native_id = native_id;
    thread_state.name = std::string(name);
    thread_state.now_time_ns = now_ns;
    thread_state.wall_time_ns = 0;
    thread_state.cpu_time_ns = 1000 * cpu_time_us;
    // push_cputime above already charged this sample, so render_task_begin must not charge it again.
    thread_state.cpu_time_charged = true;

    const std::optional<Span> active_span = SpanLinks::get_instance().get_active_span(SpanLinkKey::thread(thread_id));
    if (active_span) {
        sample->push_span_id(active_span->span_id);
        sample->push_local_root_span_id(active_span->local_root_span_id);
        sample->push_trace_type(std::string_view(active_span->span_type));
    }
}

void
StackRenderer::render_task_begin(std::string_view task_name,
                                 bool on_cpu,
                                 uint64_t task_id,
                                 std::optional<int64_t> walltime_ns_override)
{
    static bool failed = false;
    if (failed) {
        return;
    }

    if (sample == nullptr) {
        // The very first task on a thread will already have a sample, since there's no way to deduce whether
        // a thread has tasks without checking, and checking before populating the sample would make the state
        // management very complicated.  The rest of the tasks will not have samples and will hit this code path.
        sample.reset(SampleManager::start_sample());
        if (sample == nullptr) {
            std::cerr << "Failed to create a sample.  Stack v2 sampler will be disabled." << std::endl;
            failed = true;
            return;
        }

        const int64_t walltime = walltime_ns_override.value_or(thread_state.wall_time_ns);
        sample->push_walltime(walltime, 1);
        push_thread_context();
    }

    if (on_cpu) {
        charge_cpu_time();
    }

    sample->push_task_name(task_name);
    sample->push_task_id(task_id);
}

bool
StackRenderer::render_cpu_only_thread_begin()
{
    if (thread_state.cpu_time_charged || thread_state.cpu_time_ns <= 0) {
        return false;
    }

    // The thread sample from render_thread_begin went to the first task, so start another one for the thread.
    sample.reset(SampleManager::start_sample());
    if (sample == nullptr) {
        return false;
    }

    // No wall time: the task samples already cover this tick's wall time.
    push_thread_context();
    charge_cpu_time();
    return true;
}

void
StackRenderer::push_thread_context()
{
    // Add thread context into the sample
    sample->push_threadinfo(
      static_cast<int64_t>(thread_state.id), static_cast<int64_t>(thread_state.native_id), thread_state.name);
    sample->push_monotonic_ns(thread_state.now_time_ns);

    // We also want to make sure the tid -> span_id mapping is present in the sample for the task
    const std::optional<Span> active_span =
      SpanLinks::get_instance().get_active_span(SpanLinkKey::thread(thread_state.id));
    if (active_span) {
        sample->push_span_id(active_span->span_id);
        sample->push_local_root_span_id(active_span->local_root_span_id);
        sample->push_trace_type(std::string_view(active_span->span_type));
    }

    const std::optional<OriginTask> origin_task = OriginTaskLinks::get_instance().get_origin_task(thread_state.id);
    if (origin_task) {
        sample->push_origin_task_id(origin_task->task_id);
        sample->push_origin_task_name(std::string_view(origin_task->task_name));
    }
}

void
StackRenderer::render_frame(Frame& frame)
{
    if (sample == nullptr) {
        std::cerr << "Received a new frame without sample storage. Some profiling data has been lost." << std::endl;
        return;
    }

    // Ordinarily we could just call frame_cache->lookup() here, but our
    // underlying frame is owned by the LRUCache, which may have cleaned it up,
    // causing the table keys to be garbage.  Since individual frames in
    // the stack may be bad, this isn't a failable condition.  Instead, populate
    // some defaults.
    static constexpr std::string_view missing_filename = "<unknown file>";
    static constexpr std::string_view missing_name = "<unknown function>";

    const auto& string_table = Sampler::get().get_echion().string_table();

    auto line = frame.line;

    string_id name_id;
    auto maybe_name_id = string_id_cache.find(frame.name);
    if (maybe_name_id == string_id_cache.end()) {
        std::string_view name_str;
        auto maybe_name_str = string_table.lookup(frame.name);
        if (maybe_name_str) {
            name_str = maybe_name_str->get();
        } else {
            name_str = missing_name;
        }

        auto maybe_interned_name_id = Datadog::intern_string(name_str);
        if (!maybe_interned_name_id) {
            ProfilerStats::incr_intern_failed_count();
            return;
        }
        name_id = *maybe_interned_name_id;
        string_id_cache.insert({ frame.name, name_id });
    } else {
        name_id = maybe_name_id->second;
    }

    string_id filename_id;
    auto maybe_filename_id = string_id_cache.find(frame.filename);
    if (maybe_filename_id == string_id_cache.end()) {
        std::string_view filename_str;
        auto maybe_filename_str = string_table.lookup(frame.filename);
        if (maybe_filename_str) {
            filename_str = maybe_filename_str->get();
        } else {
            filename_str = missing_filename;
        }

        auto maybe_interned_filename_id = Datadog::intern_string(filename_str);
        if (!maybe_interned_filename_id) {
            ProfilerStats::incr_intern_failed_count();
            return;
        }
        filename_id = *maybe_interned_filename_id;
        string_id_cache.insert({ frame.filename, filename_id });
    } else {
        filename_id = maybe_filename_id->second;
    }

    function_id function_id;
    auto maybe_function_id = function_id_cache.find({ name_id, filename_id });
    if (maybe_function_id == function_id_cache.end()) {
        auto maybe_interned_function_id = Datadog::intern_function(name_id, filename_id);
        if (!maybe_interned_function_id) {
            ProfilerStats::incr_intern_failed_count();
            return;
        }
        function_id = *maybe_interned_function_id;
        function_id_cache.insert({ { static_cast<void*>(name_id), static_cast<void*>(filename_id) }, function_id });
    } else {
        function_id = maybe_function_id->second;
    }

    sample->push_frame(function_id, 0, line);
}

void
StackRenderer::mark_truncated(size_t count)
{
    if (sample != nullptr) {
        sample->incr_dropped_frames(count);
    }
}

bool
StackRenderer::frame_limit_reached() const
{
    return sample != nullptr && sample->frame_limit_reached();
}

void
StackRenderer::render_gc_frame()
{
    if (sample == nullptr) {
        std::cerr << "Received a GC frame without sample storage. Some profiling data has been lost." << std::endl;
        return;
    }

    sample->push_frame("Garbage collection", "<runtime>", 0, 0);
}

void
StackRenderer::render_native_frame(const std::string& name, const std::string& module)
{
    if (sample == nullptr) {
        return;
    }

    std::string display_name = module.empty() ? name : module + "." + name;
    auto maybe_name_id = Datadog::intern_string(display_name);
    if (!maybe_name_id) {
        ProfilerStats::incr_intern_failed_count();
        return;
    }
    auto name_id = *maybe_name_id;

    // Native frames have no source file. Use a synthetic filename so the backend
    // attributes them to third-party ("library") code via the code-provenance
    // manifest. This sentinel must match the entry added in code_provenance.py.
    static constexpr std::string_view native_filename = "<native>";
    auto maybe_filename_id = Datadog::intern_string(native_filename);
    if (!maybe_filename_id) {
        ProfilerStats::incr_intern_failed_count();
        return;
    }
    auto filename_id = *maybe_filename_id;

    // Reuse the same function_id_cache as render_frame to avoid redundant intern_function calls
    function_id fid;
    auto cached = function_id_cache.find({ name_id, filename_id });
    if (cached == function_id_cache.end()) {
        auto maybe_fid = Datadog::intern_function(name_id, filename_id);
        if (!maybe_fid) {
            ProfilerStats::incr_intern_failed_count();
            return;
        }
        fid = *maybe_fid;
        function_id_cache.insert({ { static_cast<void*>(name_id), static_cast<void*>(filename_id) }, fid });
    } else {
        fid = cached->second;
    }

    sample->push_frame(fid, 1, 0);
}

void
StackRenderer::render_cpu_time(microsecond_t cpu_time_us)
{
    if (sample == nullptr) {
        std::cerr << "Received a CPU time without sample storage.  Some profiling data has been lost." << std::endl;
        return;
    }

    // TODO - it's absolutely false that thread-level CPU time is task time.  This needs to be normalized
    // to the task level, but for now just keep it because this is how the v1 sampler works
    thread_state.cpu_time_ns = 1000 * cpu_time_us;
    charge_cpu_time();
}

void
StackRenderer::defer_cpu_time(microsecond_t cpu_time_us)
{
    thread_state.cpu_time_ns = 1000 * cpu_time_us;
    thread_state.cpu_time_charged = false;
}

void
StackRenderer::charge_cpu_time()
{
    if (sample == nullptr || thread_state.cpu_time_charged) {
        return;
    }
    // initialized to 0, so possibly a no-op
    sample->push_cputime(thread_state.cpu_time_ns, 1);
    thread_state.cpu_time_charged = true;
}

void
StackRenderer::render_stack_end()
{
    if (sample == nullptr) {
        std::cerr << "Ending a stack without any context.  Some profiling data has been lost." << std::endl;
        return;
    }

    sample->flush_sample();
    sample.reset();
}

void
StackRenderer::abort_sample()
{
    // Return the partially-built sample to the pool without flushing it.
    sample.reset();
}

Datadog::StackRenderer::StackRenderer()
{
    function_id_cache.reserve(100'000);
    function_id_cache.max_load_factor(0.7f);
    string_id_cache.reserve(100'000);
    string_id_cache.max_load_factor(0.7f);
}

void
Datadog::StackRenderer::postfork_child()
{
    // Use placement new instead of clear because the sampling thread may
    // have been mid-rehash on either cache when fork was called.
    // Traversing the buckets to free nodes would crash if they were left
    // in an inconsistent state.
    new (&string_id_cache) std::unordered_map<StringTable::Key, string_id>();
    new (&function_id_cache)
      std::unordered_map<internal::PtrPair, function_id, internal::PtrPairHash, internal::PtrPairEq>();

    // The vanished sampling thread may have been mutating this Sample when fork captured it. Clearing or returning the
    // child copy could traverse inconsistent vectors, so intentionally abandon at most this one in-flight child copy.
    [[maybe_unused]] Sample* abandoned_sample = sample.release();
}
