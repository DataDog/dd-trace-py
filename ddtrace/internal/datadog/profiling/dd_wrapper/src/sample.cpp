// TODO(py-315): Python.h must be included first, before any system or project headers.
// CPython's pyconfig.h defines _POSIX_C_SOURCE and _XOPEN_SOURCE to their current
// POSIX standard values (202405L on 3.15+). If system headers (included transitively
// via libdatadog_helpers.hpp → features.h) are pulled in first, they define older
// values (200809L), and pyconfig.h's later redefinition triggers -Werror on GCC/Clang.
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <frameobject.h>

#include "sample.hpp"

#include "constants.hpp"
#include "libdatadog_helpers.hpp"
#include "profiler_state.hpp"
#include "pymacro.hpp"
#include "python_helpers.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <datadog/profiling.h>
#include <string_view>

#include "clock.hpp"

std::optional<Datadog::string_id>
Datadog::intern_string(std::string_view s)
{
    auto maybe_dict = ProfilerState::get().get_profiles_dictionary();
    if (!maybe_dict) {
        return std::nullopt;
    }

    ddog_prof_StringId2 string_id;
    auto insert_str_res = ddog_prof_ProfilesDictionary_insert_str(
      &string_id, *maybe_dict, to_slice(s), ddog_prof_Utf8Option::DDOG_PROF_UTF8_OPTION_CONVERT_LOSSY);

    if (status_is_error(insert_str_res)) {
        // Under memory pressure this fails for every frame, so only report it once.
        static std::atomic<bool> already_warned{ false };
        if (!already_warned.exchange(true, std::memory_order_relaxed)) {
            std::cerr << "Error inserting string: " << insert_str_res.err << std::endl;
        }
        return std::nullopt;
    }

    return string_id;
}

std::optional<Datadog::function_id>
Datadog::intern_function(string_id name, string_id filename)
{
    auto& state = ProfilerState::get();
    auto maybe_dict = state.get_profiles_dictionary();
    if (!maybe_dict) {
        return std::nullopt;
    }

    ddog_prof_Function2 my_function = {
        .name = name,
        .system_name = state.cached_empty_string_id, // No support for system_name in Python
        .file_name = filename,
    };

    ddog_prof_FunctionId2 function_id;
    auto insert_function_res = ddog_prof_ProfilesDictionary_insert_function(&function_id, *maybe_dict, &my_function);
    if (status_is_error(insert_function_res)) {
        static std::atomic<bool> already_warned{ false };
        if (!already_warned.exchange(true, std::memory_order_relaxed)) {
            std::cerr << "Error inserting function: " << insert_function_res.err << std::endl;
        }
        return std::nullopt;
    }

    return function_id;
}

Datadog::internal::StringArena::StringArena()
{
    chunks.emplace_back();
    chunks.back().reserve(Datadog::internal::StringArena::DEFAULT_SIZE);
}

void
Datadog::internal::StringArena::reset()
{
    // Free chunks. Keep the first one around so it's easy to reuse this without
    // needing new allocations every time. We can completely drop it to get rid
    // of everything
    // TODO - we could consider keeping more around if it's not too costly.
    // The goal is to not retain more than we need _on average_. If we have
    // mostly small samples and then a rare huge one, we can end up with
    // all samples in our pool using as much memory as the largest ones we've seen
    chunks.front().clear();
    chunks.erase(++chunks.begin(), chunks.end());
}

std::string_view
Datadog::internal::StringArena::insert(std::string_view s)
{
    auto* chunk = &chunks.back();
    if ((chunk->capacity() - chunk->size()) < s.size()) {
        chunk = &chunks.emplace_back();
        chunk->reserve(std::max(s.size(), Datadog::internal::StringArena::DEFAULT_SIZE));
    }
    auto base = chunk->size();
    chunk->insert(chunk->end(), s.begin(), s.end());
    return std::string_view(chunk->data() + base, s.size());
}

Datadog::Sample::Sample(SampleType _type_mask, unsigned int _max_nframes)
  : max_nframes{ std::min(_max_nframes, g_backend_max_nframes) }
  , type_mask{ _type_mask }
{
    // Initialize values
    values.resize(ProfilerState::get().profile_state.get_sample_type_length());
    std::fill(values.begin(), values.end(), 0);

    // Initialize other state
    locations.reserve(max_nframes + 1); // +1 for a "truncated frames" virtual frame
}

void
Datadog::Sample::push_frame_impl(std::string_view name, std::string_view filename, uint64_t address, int64_t line)
{
    auto maybe_name_id = intern_string(name);
    auto maybe_filename_id = intern_string(filename);

    // Skip the frame if interning failed (for example, the dictionary is gone).
    // Count it once even when both strings failed to intern.
    if (!maybe_name_id || !maybe_filename_id) {
        ProfilerStats::add_lock_free(ProfilerStats::Counter::intern_failed_count);
        return;
    }

    auto maybe_func_id = intern_function(*maybe_name_id, *maybe_filename_id);
    if (!maybe_func_id) {
        ProfilerStats::add_lock_free(ProfilerStats::Counter::intern_failed_count);
        return;
    }

    push_frame_impl(*maybe_func_id, address, line);
}

void
Datadog::Sample::push_frame_impl(function_id func_id, uint64_t address, int64_t line)
{
    locations.push_back({
      .mapping = nullptr, // No support for mappings in Python
      .function = func_id,
      .address = address,
      .line = line,
    });
}

void
Datadog::Sample::push_frame(std::string_view name, std::string_view filename, uint64_t address, int64_t line)
{

    if (locations.size() < max_nframes) {
        push_frame_impl(name, filename, address, line);
    } else {
        incr_dropped_frames();
    }
}

/* Helper function to convert PyUnicode object to string_view
 * Returns the string_view pointing to internal UTF-8 representation, or fallback if conversion fails
 * The pointer remains valid as long as the PyObject is alive */
static std::string_view
unicode_to_string_view(PyObject* unicode_obj, std::string_view fallback = "<unknown>")
{
    if (unicode_obj == nullptr) {
        return fallback;
    }

    Py_ssize_t len;
    const char* ptr = PyUnicode_AsUTF8AndSize(unicode_obj, &len);

    if (ptr) {
        return std::string_view(ptr, len);
    }
    // PyUnicode_AsUTF8AndSize sets an error on failure. Clear it because
    // frame sampling may continue and callers preserve/restore prior state.
    PyErr_Clear();
    return fallback;
}

void
Datadog::Sample::push_pyframes(PyFrameObject* frame)
{
    /* Walk the Python frame chain and push each frame to the sample
     * Frames are pushed in leaf-to-root order
     *
     * Note: The caller retains ownership of the initial frame. We only take ownership
     * of subsequent frames obtained from PyFrame_GetBack(). */

    // Preserve any raised C-level exception already in flight. Some frame APIs
    // may also set transient local errors while returning usable results.
    PythonErrorRestorer error_restorer;

    bool is_initial_frame = true;
    for (PyFrameObject* f = frame; f != nullptr;) {
        // Early exit optimization: once we've reached the frame limit, stop traversing
        // to avoid expensive CPython API calls (PyFrame_GetCode, PyFrame_GetLineNumber, etc.)
        // for frames that will be dropped anyway.
        if (locations.size() >= max_nframes) {
            incr_dropped_frames();
            if (!is_initial_frame) {
                Py_DECREF(f); // Clean up frame reference obtained from PyFrame_GetBack
            }
            break;
        }

        // Extract frame info
        int lineno_val = PyFrame_GetLineNumber(f);
        if (lineno_val < 0) {
            lineno_val = 0;
        }

        // Python 3.9+: PyFrame_GetCode() returns a new reference
        PyCodeObject* code = PyFrame_GetCode(f);

        std::string_view name_sv = "<unknown>";
        std::string_view filename_sv = "<unknown>";

        if (code != nullptr) {
            // Extract function name (use co_qualname for Python 3.11+ for better context)
#if defined(PY311_AND_LATER)
            PyObject* name_obj = code->co_qualname ? code->co_qualname : code->co_name;
#else
            PyObject* name_obj = code->co_name;
#endif
            name_sv = unicode_to_string_view(name_obj);
            filename_sv = unicode_to_string_view(code->co_filename);
        }

        // Push frame to Sample (leaf to root order)
        // push_frame copies the strings immediately into its StringArena
        push_frame(name_sv, filename_sv, 0, lineno_val);

        // Python 3.9+: PyFrame_GetBack() and PyFrame_GetCode() return new references.
        PyFrameObject* back = PyFrame_GetBack(f);
        Py_XDECREF(code); // Release code reference from PyFrame_GetCode

        if (back == nullptr) {
            if (PyErr_Occurred()) {
                // PyFrame_GetBack can return NULL with an error set in some edge
                // cases; clear it since we're done walking the chain.
                PyErr_Clear();
            }
            if (!is_initial_frame) {
                Py_DECREF(f);
            }
            break;
        }

        // Only DECREF frames we own (from PyFrame_GetBack), not the initial frame passed by caller
        if (!is_initial_frame) {
            Py_DECREF(f);
        }
        is_initial_frame = false;
        f = back;
    }
    // Error state is automatically restored by error_restorer destructor
}

// Increments the dropped-frame counter. During export_sample(), if dropped_frames > 0,
// a single synthetic "<N frame(s) omitted>" location is appended to the sample.
// We try that append at most once per sample (dropped_frames_indicator_attempted), and
// only count it in kept_frames when it actually landed (has_dropped_frames_indicator).
void
Datadog::Sample::incr_dropped_frames(size_t count)
{
    dropped_frames += count;
}

void
Datadog::Sample::push_frame(function_id function_id, uint64_t address, int64_t line)
{
    if (locations.size() < max_nframes) {
        push_frame_impl(function_id, address, line);
    } else {
        incr_dropped_frames();
    }
}

bool
Datadog::Sample::push_label(const ExportLabelKey key, std::string_view val)
{
    // If the value is empty, we don't add the label, but we don't return error
    // TODO is this what we want?
    if (val.empty()) {
        return true;
    }

    // Get the interned string for the key
    const auto maybe_key_id = internal::to_interned_string(key);
    // If the key is not found, we don't add the label, but we don't return error
    // TODO is this what we want?
    if (!maybe_key_id) {
        return true;
    }

    std::string_view val_str = string_storage.insert(val);
    constexpr std::string_view unit_str = "";

    // Otherwise, persist the val string and add the label
    labels.push_back({
      .key = *maybe_key_id,
      // Do not intern this because it could be a memory leak if values are high-cardinality.
      // For example, asyncio Task names are dynamic and only persist for the duration of the Task.
      .str = to_slice(val_str),
      .num = 0,
      // Do not intern this because it could be a memory leak if values are high-cardinality.
      .num_unit = to_slice(unit_str),
    });
    return true;
}

bool
Datadog::Sample::push_label(const ExportLabelKey key, int64_t val)
{
    // Get the interned string for the key.  If there is no key, then there
    // is no label.  Right now this is OK.
    // TODO make this not OK
    const auto maybe_key_id = internal::to_interned_string(key);
    if (!maybe_key_id) {
        return true;
    }

    auto empty_string = to_slice("");
    labels.push_back({
      .key = *maybe_key_id,
      .str = empty_string,
      .num = val,
      .num_unit = empty_string,
    });
    return true;
}

void
Datadog::Sample::clear()
{
    std::fill(values.begin(), values.end(), 0);
    labels.clear();
    locations.clear();
    dropped_frames = 0;
    dropped_frames_indicator_attempted = false;
    has_dropped_frames_indicator = false;
    pushed_types = 0;
    walk_ns = 0;
    endtime_ns = 0;
    string_storage.reset();
}

bool
Datadog::Sample::flush_sample()
{
    // Export the sample data (export_sample handles dropped frames)
    auto ret = export_sample();

    // Clear buffers after exporting
    clear();
    return ret;
}

std::optional<Datadog::FrameCollector>
Datadog::Sample::frame_collector() const
{
    // A memalloc sample carries allocation values on its first export; reset_alloc()
    // then clears them and later exports only carry heap values.
    if (0U != (pushed_types & SampleType::Allocation)) {
        return FrameCollector::alloc;
    }
    if (0U != (pushed_types & SampleType::Heap)) {
        return FrameCollector::heap;
    }
    return std::nullopt;
}

bool
Datadog::Sample::export_sample()
{
    const size_t kept_frames = locations.size() - (has_dropped_frames_indicator && !locations.empty() ? 1 : 0);

    // Handle dropped frames by adding them to locations if needed.
    // Attempted and appended are separate: a failed intern must not retry on a later
    // heap() export (no try/catch there), and must not pretend the marker is on the stack.
    if (dropped_frames > 0 && !dropped_frames_indicator_attempted) {
        const std::string name =
          "<" + std::to_string(dropped_frames) + " frame" + (1 == dropped_frames ? "" : "s") + " omitted>";
        const size_t before = locations.size();
        Sample::push_frame_impl(name, "", 0, 0);
        dropped_frames_indicator_attempted = true;
        has_dropped_frames_indicator = locations.size() > before;
    }

    const ddog_prof_Sample2 sample = {
        .locations = { locations.data(), locations.size() },
        .values = { values.data(), values.size() },
        .labels = { labels.data(), labels.size() },
    };

    std::optional<Profile::FrameRecord> frames;
    if (auto collector = frame_collector()) {
        frames = Profile::FrameRecord{
            .collector = *collector,
            .kept_frames = kept_frames,
            .dropped_frames = dropped_frames,
            .max_frames = max_nframes,
            .memalloc_walk_ns = *collector == FrameCollector::alloc ? walk_ns : 0,
        };
    }

    // Export to profile without clearing buffers
    return ProfilerState::get().profile_state.collect(sample, endtime_ns, frames);
}

bool
Datadog::Sample::push_cputime(int64_t cputime, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    // NB all push-type operations return bool for semantic uniformity,
    // even if they can't error.  This should promote generic code.
    if (0U != (type_mask & SampleType::CPU)) {
        values[ProfilerState::get().profile_state.val().cpu_time] += cputime * count;
        values[ProfilerState::get().profile_state.val().cpu_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push cpu" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_walltime(int64_t walltime, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::Wall)) {
        values[ProfilerState::get().profile_state.val().wall_time] += walltime * count;
        values[ProfilerState::get().profile_state.val().wall_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push wall" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_exceptioninfo(std::string_view exception_type, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::Exception)) {
        push_label(ExportLabelKey::exception_type, exception_type);
        values[ProfilerState::get().profile_state.val().exception_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push except" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_acquire(int64_t acquire_time, int64_t count) // NOLINT (bugprone-easily-swappable-parameters)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::LockAcquire)) {
        values[ProfilerState::get().profile_state.val().lock_acquire_time] += acquire_time;
        values[ProfilerState::get().profile_state.val().lock_acquire_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push acquire" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_release(int64_t lock_time, int64_t count) // NOLINT (bugprone-easily-swappable-parameters)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::LockRelease)) {
        values[ProfilerState::get().profile_state.val().lock_release_time] += lock_time;
        values[ProfilerState::get().profile_state.val().lock_release_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push release" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_alloc(int64_t size, int64_t count) // NOLINT (bugprone-easily-swappable-parameters)
{
    static bool already_warned_params = false;
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety

    if (size < 0 || count < 0) {
        if (!already_warned_params) {
            already_warned_params = true;
            std::cerr << "bad push alloc (params)" << std::endl;
        }
        return false;
    }

    if (0U != (type_mask & SampleType::Allocation)) {
        values[ProfilerState::get().profile_state.val().alloc_space] += size;
        values[ProfilerState::get().profile_state.val().alloc_count] += count;
        pushed_types |= SampleType::Allocation;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push alloc" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_heap(int64_t size, int64_t count)
{
    static bool already_warned_params = false;
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety

    if (size < 0 || count < 0) {
        if (!already_warned_params) {
            already_warned_params = true;
            std::cerr << "bad push heap (params)" << std::endl;
        }
        return false;
    }

    if (0U != (type_mask & SampleType::Heap)) {
        values[ProfilerState::get().profile_state.val().heap_space] += size;
        values[ProfilerState::get().profile_state.val().heap_count] += count;
        pushed_types |= SampleType::Heap;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push heap" << std::endl;
    }
    return false;
}

void
Datadog::Sample::reset_alloc()
{
    if (0U != (type_mask & SampleType::Allocation)) {
        const size_t alloc_space_idx = ProfilerState::get().profile_state.val().alloc_space;
        const size_t alloc_count_idx = ProfilerState::get().profile_state.val().alloc_count;
        if (alloc_space_idx < values.size() && alloc_count_idx < values.size()) {
            values[alloc_space_idx] = 0;
            values[alloc_count_idx] = 0;
        }
        pushed_types &= static_cast<std::uint16_t>(~SampleType::Allocation);
    }
}

bool
Datadog::Sample::push_gpu_gputime(int64_t time, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::GPUTime)) {
        values[ProfilerState::get().profile_state.val().gpu_time] += time * count;
        values[ProfilerState::get().profile_state.val().gpu_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push gpu" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_gpu_memory(int64_t size, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::GPUMemory)) {
        values[ProfilerState::get().profile_state.val().gpu_alloc_space] += size * count;
        values[ProfilerState::get().profile_state.val().gpu_alloc_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push gpu memory" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_gpu_flops(int64_t size, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (0U != (type_mask & SampleType::GPUFlops)) {
        values[ProfilerState::get().profile_state.val().gpu_flops] += size * count;
        values[ProfilerState::get().profile_state.val().gpu_flops_samples] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push gpu flops" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_gc_time(int64_t gc_time, int64_t count)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    // Same multiply as push_walltime: callers that already summed a window
    // must pass count=1 or the total is applied `count` times.
    if (0U != (type_mask & SampleType::GC)) {
        values[ProfilerState::get().profile_state.val().gc_time] += gc_time * count;
        values[ProfilerState::get().profile_state.val().gc_count] += count;
        return true;
    }
    if (!already_warned) {
        already_warned = true;
        std::cerr << "bad push gc" << std::endl;
    }
    return false;
}

bool
Datadog::Sample::push_exception_message(std::string_view exception_message)
{
    push_label(ExportLabelKey::exception_message, exception_message);
    return true;
}

bool
Datadog::Sample::push_lock_name(std::string_view lock_name)
{
    push_label(ExportLabelKey::lock_name, lock_name);
    return true;
}

bool
Datadog::Sample::push_threadinfo(int64_t thread_id, int64_t thread_native_id, std::string_view thread_name)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    std::string temp_string;
    if (thread_name.empty()) {
        temp_string = std::to_string(thread_id);
        thread_name = temp_string;
    }
    if (!push_label(ExportLabelKey::thread_id, thread_id) ||
        !push_label(ExportLabelKey::thread_native_id, thread_native_id) ||
        !push_label(ExportLabelKey::thread_name, thread_name)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_task_id(uint64_t task_id)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    const int64_t recoded_id =
      reinterpret_cast<int64_t&>(task_id); // NOLINT (cppcoreguidelines-pro-type-reinterpret-cast)
    if (!push_label(ExportLabelKey::task_id, recoded_id)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}
bool
Datadog::Sample::push_task_name(std::string_view task_name)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!push_label(ExportLabelKey::task_name, task_name)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_origin_task_id(uint64_t origin_task_id)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    const int64_t recoded_id =
      reinterpret_cast<int64_t&>(origin_task_id); // NOLINT (cppcoreguidelines-pro-type-reinterpret-cast)
    if (!push_label(ExportLabelKey::origin_task_id, recoded_id)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}
bool
Datadog::Sample::push_origin_task_name(std::string_view origin_task_name)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!push_label(ExportLabelKey::origin_task_name, origin_task_name)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_span_id(uint64_t span_id)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    // The pprof container expects a signed 64-bit integer for numeric labels, whereas
    // the emitted ID is unsigned (full 64-bit range).  We type-pun to int64_t here.
    const int64_t recoded_id =
      reinterpret_cast<int64_t&>(span_id); // NOLINT (cppcoreguidelines-pro-type-reinterpret-cast)
    if (!push_label(ExportLabelKey::span_id, recoded_id)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_local_root_span_id(uint64_t local_root_span_id)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    const int64_t recoded_id =
      reinterpret_cast<int64_t&>(local_root_span_id); // NOLINT (cppcoreguidelines-pro-type-reinterpret-cast)
    if (!push_label(ExportLabelKey::local_root_span_id, recoded_id)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_trace_type(std::string_view trace_type)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!push_label(ExportLabelKey::trace_type, trace_type)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_class_name(std::string_view class_name)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!push_label(ExportLabelKey::class_name, class_name)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_allocator_domain(AllocatorDomain allocator_domain)
{
    /*
     * Map the closed enum to a label value and copy it into the sample's string
     * arena, which is pre-reserved and retained across clear(), so this does
     * not allocate on the hook path.
     */
    std::string_view value;
    switch (allocator_domain) {
        case AllocatorDomain::obj:
            value = "obj";
            break;
        case AllocatorDomain::mem:
            value = "mem";
            break;
        case AllocatorDomain::raw:
            value = "raw";
            break;
        case AllocatorDomain::unknown:
        default:
            value = "unknown";
            break;
    }

    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!push_label(ExportLabelKey::allocator_domain, value)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push allocator domain" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_gpu_device_name(std::string_view device_name)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!push_label(ExportLabelKey::gpu_device_name, device_name)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "bad push" << std::endl;
        }
        return false;
    }
    return true;
}

bool
Datadog::Sample::push_gc_generation(int64_t generation)
{
    return push_label(ExportLabelKey::gc_generation, generation);
}

bool
Datadog::Sample::push_gc_event(std::string_view event)
{
    return push_label(ExportLabelKey::gc_event, event);
}

bool
Datadog::Sample::push_gc_dropped_pauses(int64_t count)
{
    return push_label(ExportLabelKey::gc_dropped_pauses, count);
}

bool
Datadog::Sample::push_gc_dropped_pause_ns(int64_t pause_ns)
{
    return push_label(ExportLabelKey::gc_dropped_pause_ns, pause_ns);
}

bool
Datadog::Sample::push_absolute_ns(int64_t _timestamp_ns)
{
    // If timeline is not enabled, then this is a no-op
    if (is_timeline_enabled()) {
        endtime_ns = _timestamp_ns;
    }

    return true;
}

bool
Datadog::Sample::push_monotonic_ns(int64_t _monotonic_ns)
{
    if (_monotonic_ns == 0) {
        return false;
    }

    // Monotonic times have their epoch at the system start, so they need an
    // adjustment to the standard epoch
    // Just set a static for now and use a lambda to compute the offset once
    const static auto offset = []() {
        // Get the current epoch time
        using namespace std::chrono;
        auto epoch_ns = duration_cast<nanoseconds>(system_clock::now().time_since_epoch()).count();

        // See clock.hpp for platform-specific details.
        // Compute the difference.  We're after 1970, so epoch_ns will be larger
        return epoch_ns - Datadog::get_monotonic_ns();
    }();

    // If timeline is not enabled, then this is a no-op
    if (is_timeline_enabled()) {
        endtime_ns = _monotonic_ns + offset;
    }

    return true;
}

bool
Datadog::Sample::is_timeline_enabled()
{
    return ProfilerState::get().timeline_enabled;
}

Datadog::ProfileBorrow
Datadog::Sample::profile_borrow()
{
    return ProfilerState::get().profile_state.borrow();
}

void
Datadog::Sample::postfork_child()
{
    ProfilerState::get().profile_state.postfork_child();
}

void
Datadog::Sample::cleanup()
{
    ProfilerState::get().profile_state.cleanup();
}
