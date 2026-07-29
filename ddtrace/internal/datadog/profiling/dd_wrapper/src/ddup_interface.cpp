#include "ddup_interface.hpp"

#include "defer.hpp"
#include "gc_monitor.hpp"
#include "libdatadog_helpers.hpp"
#include "profile_borrow.hpp"
#include "profiler_state.hpp"
#include "uploader.hpp"
#include "uploader_builder.hpp"

#include <iostream>
#include <string>
#include <string_view>
#include <unordered_map>

void
ddup_set_profiler_settings_json(std::string_view settings_json) // cppcheck-suppress unusedFunction
{
    // Store the caller-supplied compact JSON object on ProfilerState
    // (process-global). It is passed verbatim to libdatadog's exporter via
    // the `info` channel on each upload, so we only sanity-check that it
    // looks like a JSON object here. Empty objects and non-object inputs are
    // dropped silently.
    auto& info_json = Datadog::ProfilerState::get().profiler_settings_info_json;
    if (settings_json.size() > 2 && settings_json.front() == '{' && settings_json.back() == '}') {
        info_json.assign(settings_json);
    } else {
        info_json.clear();
    }
}

bool
ddup_is_initialized() // cppcheck-suppress unusedFunction
{
    return Datadog::ProfilerState::get().is_initialized();
}

void
ddup_start() // cppcheck-suppress unusedFunction
{
    Datadog::ProfilerState::get().start();
}

void
ddup_cleanup()
{
    Datadog::ProfilerState::get().cleanup();
}

UploadOutcome
ddup_upload() // cppcheck-suppress unusedFunction
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    if (!ddup_is_initialized()) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "ddup_upload() called before ddup_start()" << std::endl;
        }
        return { UploadResult::NotStarted, {} };
    }

    // Acquire the upload lock before building the uploader.
    // This ensures that if a fork happens, the prefork handler will wait for us to finish
    // building and uploading before allowing the fork to proceed. This prevents memory
    // allocated during build() from being orphaned in the child process.
    Datadog::Uploader::lock();
    defer
    {
        Datadog::Uploader::unlock();
    };

    // Build the Uploader, which takes care of serializing the Profile and capturing ProfilerStats.
    // This takes a reference in a way that locks the areas where the profile might
    // be modified. It gets cleared and released as soon as serialization is complete (or has failed).
    auto uploader_or_err = Datadog::UploaderBuilder::build();

    // build() sets last_upload_stats_json when it takes the stats, or drops them on a
    // serialization failure, so it is available even when build returns that error.
    // std::string move is noexcept.
    auto& state = Datadog::ProfilerState::get();
    std::string stats_json = std::move(state.last_upload_stats_json);
    state.last_upload_stats_json.clear();

    if (const auto* build_error = std::get_if<Datadog::UploaderBuildError>(&uploader_or_err)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "Failed to create uploader: " << build_error->message << std::endl;
        }
        auto result = build_error->kind == Datadog::UploaderBuildError::Kind::Serialize ? UploadResult::SerializeFailed
                                                                                        : UploadResult::BuildFailed;
        return { result, std::move(stats_json) };
    }

    // Get the reference to the uploader
    auto& uploader = std::get<Datadog::Uploader>(uploader_or_err);

    // Upload while holding the lock (encoding has already been done in UploaderBuilder::build)
    // This also cancels inflight uploads. There are better ways to do this, but this is what
    // we have for now.
    auto result = uploader.upload_unlocked();

    return { result, std::move(stats_json) };
}

bool
ddup_reset() // cppcheck-suppress unusedFunction
{
    if (!ddup_is_initialized()) {
        return false;
    }

    // Same lock as ddup_upload, so a reset cannot interleave with an upload or a fork.
    Datadog::Uploader::lock();
    defer
    {
        Datadog::Uploader::unlock();
    };

    auto borrowed = Datadog::ProfilerState::get().profile_state.borrow();
    borrowed.stats().reset_state();

    // Drops all samples and sets the profile start time to now.
    auto res = ddog_prof_Profile_reset(&borrowed.profile());
    if (res.tag != DDOG_PROF_PROFILE_RESULT_OK) {
        static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
        auto err = res.err;
        if (!already_warned) {
            already_warned = true;
            std::cerr << Datadog::err_to_msg(&err, "Error resetting profile") << std::endl;
        }
        ddog_Error_drop(&err);
        return false;
    }
    return true;
}

void
ddup_start_gc_monitor(uint64_t interval_ms, // cppcheck-suppress unusedFunction
                      int survivor_threshold,
                      int top_n,
                      bool referrers_enabled,
                      int max_depth)
{
    Datadog::GCMonitor::get().start(interval_ms, survivor_threshold, top_n, referrers_enabled, max_depth);
}

void
ddup_stop_gc_monitor() // cppcheck-suppress unusedFunction
{
    Datadog::GCMonitor::get().stop();
}

// Pass by value is intentional: the map may be modified concurrently by other threads,
// so we take a copy to avoid data races while iterating.
void
ddup_profile_set_endpoints(
  // NOLINTNEXTLINE(performance-unnecessary-value-param)
  std::unordered_map<int64_t, std::string_view> span_ids_to_endpoints) // cppcheck-suppress unusedFunction
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    auto borrowed = Datadog::ProfilerState::get().profile_state.borrow();
    ddog_prof_Profile& profile = borrowed.profile();
    for (const auto& [span_id, trace_endpoint] : span_ids_to_endpoints) {
        ddog_CharSlice trace_endpoint_slice = Datadog::to_slice(trace_endpoint);
        auto res = ddog_prof_Profile_set_endpoint(&profile, span_id, trace_endpoint_slice);
        if (!res.ok) {
            auto err = res.err;
            if (!already_warned) {
                already_warned = true;
                const std::string errmsg = Datadog::err_to_msg(&err, "Error setting endpoint");
                std::cerr << errmsg << std::endl;
            }
            ddog_Error_drop(&err);
        }
    }
}

// Pass by value is intentional: the map may be modified concurrently by other threads,
// so we take a copy to avoid data races while iterating.
void
ddup_profile_add_endpoint_counts(
  // NOLINTNEXTLINE(performance-unnecessary-value-param)
  std::unordered_map<std::string_view, int64_t> trace_endpoints_to_counts)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
    auto borrowed = Datadog::ProfilerState::get().profile_state.borrow();
    ddog_prof_Profile& profile = borrowed.profile();
    for (const auto& [trace_endpoint, count] : trace_endpoints_to_counts) {
        ddog_CharSlice trace_endpoint_slice = Datadog::to_slice(trace_endpoint);
        auto res = ddog_prof_Profile_add_endpoint_count(&profile, trace_endpoint_slice, count);
        if (!res.ok) {
            auto err = res.err;
            if (!already_warned) {
                already_warned = true;
                const std::string errmsg = Datadog::err_to_msg(&err, "Error adding endpoint count");
                std::cerr << errmsg << std::endl;
            }
            ddog_Error_drop(&err);
        }
    }
}
