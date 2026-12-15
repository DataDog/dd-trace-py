#pragma once

#include "constants.hpp"
#include "libdatadog_helpers.hpp"
#include "native_call_tracker.hpp"
#include "profile.hpp"
#include "types.hpp"

#include <array>
#include <atomic>
#include <mutex>
#include <optional>
#include <string>
#include <unordered_map>

namespace Datadog {

// Releases a cancellation token so it can be stored in ProfilerState::upload_cancel.
inline ddprof::CancellationToken*
into_upload_cancel(rust::Box<ddprof::CancellationToken> token) noexcept
{
    return token.into_raw();
}

// Cancels and drops a token taken out of ProfilerState::upload_cancel. Does nothing for nullptr.
inline void
cancel_and_drop(ddprof::CancellationToken* token) noexcept
{
    if (token != nullptr) {
        const auto owned = rust::Box<ddprof::CancellationToken>::from_raw(token);
        owned->cancel();
    }
}

// ProfilerState is a singleton class that holds all Profiler "global" state.
// Consolidating it here makes lifecycle management (init, cleanup, fork handling) clearer.
// Note: this class does not start or stop threads. However, it installs fork handlers that
//   may stop threads through libdatadog helpers (abstracted away / out of our control).
//
// This class owns all shared mutable state for the profiler.
// When adding new state, consider whether it belongs here or in a specific component.
class ProfilerState
{
  public:
    using ExporterTagset = std::unordered_map<std::string, std::string>;

    // Singleton access
    static ProfilerState& get();

    // Lifecycle
    void start();
    void cleanup();
    void prefork();
    void postfork_parent();
    void postfork_child();

    // Cheap check to avoid locking when the profiler isn't running.
    // Can briefly return true during cleanup; borrow() rechecks under lock.
    bool is_initialized() const { return initialized_.load(std::memory_order_acquire); }

    // ========================================================================
    // Profiles Dictionary state
    // ========================================================================
    const ddprof::ProfileDictionary* get_profiles_dictionary();
    void release_profiles_dictionary();

    // ========================================================================
    // Uploader configuration
    // ========================================================================
    std::string dd_env;
    std::string service;
    std::string version;
    std::string runtime{ g_runtime_name };
    std::string runtime_id;
    std::string process_id;
    std::string runtime_version;
    std::string profiler_version;
    std::string url{ "http://localhost:8126" };
    ExporterTagset user_tags{};
    std::string output_filename;
    uint64_t max_timeout_ms{ g_default_max_timeout_ms };
    std::string process_tags;

    // ========================================================================
    // Sample configuration
    // ========================================================================
    unsigned int max_nframes{ g_default_max_nframes };
    SampleType type_mask{ SampleType::All };
    size_t sample_pool_capacity{ g_default_sample_pool_capacity };

    // ========================================================================
    // Profile state
    // ========================================================================
    Profile profile_state{};
    bool timeline_enabled{ false };

    // Snapshot of the profiler's user-facing configuration, stored as a
    // compact JSON object (e.g. `{"dd.profiling.enabled": true, ...}`).
    // Uploaded via the `info` channel of the libdatadog exporter, which the
    // backend auto-indexes for filtering profiles by configuration. Lives on
    // ProfilerState (not on the per-profile ProfilerStats) because it is
    // process-global static configuration; ProfilerStats is std::swap-ped on
    // every upload in UploaderBuilder::build, which would drop the value.
    std::string profiler_settings_info_json;

    // ========================================================================
    // Native call tracking state
    // ========================================================================
    NativeCallRegistry native_call_registry{};

    // ========================================================================
    // Telemetry: stats JSON captured at the swap boundary inside build().
    // Written under the upload lock by build()
    // ========================================================================
    std::string last_upload_stats_json;

    // ========================================================================
    // Upload state
    // ========================================================================
    std::mutex upload_lock{};
    // Cancellation token of the in-flight upload, or nullptr. It is a raw pointer rather than a smart pointer
    // because handing over ownership has to stay a lock-free, fork-safe atomic exchange, and
    // std::atomic<std::shared_ptr> is not lock-free in libstdc++. Only into_upload_cancel() and
    // cancel_and_drop() convert it to and from a rust::Box.
    std::atomic<ddprof::CancellationToken*> upload_cancel{ nullptr };
    std::atomic<uint64_t> upload_seq{ 0 };

    // ========================================================================
    // Interned string caches
    // ========================================================================
    static constexpr size_t kNumLabelKeys = static_cast<size_t>(ExportLabelKey::Length_);
    std::array<std::atomic<ddprof::DictionaryStringId>, kNumLabelKeys> label_cache{};

    // Internal helpers
    bool init_profiles_dictionary();
    void reset_key_caches();

  private:
    ProfilerState() = default;
    ~ProfilerState() = default;

    // Non-copyable, non-movable
    ProfilerState(const ProfilerState&) = delete;
    ProfilerState& operator=(const ProfilerState&) = delete;
    ProfilerState(ProfilerState&&) = delete;
    ProfilerState& operator=(ProfilerState&&) = delete;

    // Initialization state
    std::atomic<bool> initialized_{ false };
    std::once_flag init_flag_;

    // Profiles Dictionary: dict_owner_ owns it, dict_view_ is what other threads read.
    // The ProfileDictionary methods take &self and are thread-safe.
    std::optional<rust::Box<ddprof::ProfileDictionary>> dict_owner_;
    std::atomic<const ddprof::ProfileDictionary*> dict_view_{ nullptr };
};

} // namespace Datadog
