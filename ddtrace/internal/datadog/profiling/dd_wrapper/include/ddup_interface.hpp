#pragma once

#include <cstdint>
#include <string>
#include <string_view>
#include <unordered_map>

// The failure values mean that the profile was dropped.
enum class UploadResult : std::uint8_t
{
    Ok,
    NotStarted,      // ddup_start() was not called, so there is no profile
    BuildFailed,     // the exporter could not be created, e.g. because of a bad tag
    SerializeFailed, // the profile could not be serialized
    ExportFailed,    // the profile could not be sent, e.g. on a connection error or timeout, or written to a file
    ExportRejected,  // the endpoint answered with a non-2xx HTTP status
};

// The telemetry `reason` tag for a dropped profile, or nullptr if the upload did not fail.
// The tag values are a fixed small set, deliberately not the enum names. There is no default,
// so that -Wswitch flags a new enumerator that has not been mapped.
constexpr const char*
upload_failure_reason(UploadResult result)
{
    switch (result) {
        case UploadResult::Ok:
        case UploadResult::NotStarted:
            return nullptr;
        case UploadResult::BuildFailed:
            return "build";
        case UploadResult::SerializeFailed:
            return "serialize";
        case UploadResult::ExportFailed:
            return "export";
        case UploadResult::ExportRejected:
            return "rejected";
    }
    return nullptr;
}

#ifdef __cplusplus
extern "C"
{
#endif

    void ddup_set_profiler_settings_json(std::string_view settings_json);

    bool ddup_is_initialized();
    void ddup_start();
    void ddup_cleanup();

    // Pass by value is intentional: the map may be modified concurrently by other threads,
    // so we take a copy to avoid data races while iterating.
    void ddup_profile_set_endpoints(
      // NOLINTNEXTLINE(performance-unnecessary-value-param)
      std::unordered_map<int64_t, std::string_view> span_ids_to_endpoints);

    // Pass by value is intentional: the map may be modified concurrently by other threads,
    // so we take a copy to avoid data races while iterating.
    void ddup_profile_add_endpoint_counts(
      // NOLINTNEXTLINE(performance-unnecessary-value-param)
      std::unordered_map<std::string_view, int64_t> trace_endpoints_to_counts);

    // Discards the samples and stats collected so far and restarts the profile window at the current time.
    bool ddup_reset();
    // GC monitor controls
    void ddup_start_gc_monitor(uint64_t interval_ms,
                               int survivor_threshold,
                               int top_n,
                               bool referrers_enabled,
                               int max_depth);
    void ddup_stop_gc_monitor();
#ifdef __cplusplus
} // extern "C"
#endif

struct UploadOutcome
{
    UploadResult result;
    // The ProfilerStats JSON of the profile that UploaderBuilder::build() took, or dropped on a
    // serialization failure. The stats reflect the exact completed period. Empty when the upload is
    // not initialized, when build() fails before taking the stats, or when the stats snapshot cannot
    // be allocated.
    std::string stats_json;
};

// Uploads the profile and returns how the upload went, with the stats of the completed period.
UploadOutcome
ddup_upload();
