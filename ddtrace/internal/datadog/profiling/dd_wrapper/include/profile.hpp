#pragma once

#include "constants.hpp"
#include "libdatadog_helpers.hpp"
#include "profiler_stats.hpp"
#include "types.hpp"

#include <mutex>
#include <optional>
#include <vector>

namespace Datadog {

class ProfileBorrow;

// Serves to collect individual samples, as well as lengthen the scope of string data
class Profile
{
    friend class ProfileBorrow;

  private:
    // Serialization for static state
    // - string table
    // - ddog_profile
    std::once_flag init_once{};
    std::mutex profile_mtx{};

    // Configuration
    SampleType type_mask{ 0 };
    unsigned int max_nframes{ g_default_max_nframes };
    ddprof::Period default_period{};

    // Sampler setup
    void setup_samplers();

    // Lookup for values
    ValueIndex val_idx{};

    // Configuration for the pprof exporter
    std::vector<ddprof::SampleType> samplers{};

    // Active libdatadog profile. Created during initialization, reset in place by
    // reset() and recreated after fork; empty when initialization fails or after cleanup.
    std::optional<rust::Box<ddprof::Profile>> cur_profile;
    Datadog::ProfilerStats cur_profiler_stats{};

    // Internal access methods - not for direct use
    void profile_borrow_internal();
    void profile_release();

    void one_time_init_impl(SampleType type, unsigned int _max_nframes);

  public:
    // State management
    void one_time_init(SampleType type, unsigned int _max_nframes);
    void cleanup();
    void prefork();
    void postfork_parent();
    void postfork_child();

    // Replaces the profile with an empty one that starts now and clears its stats.
    // Returns false if the profile is not available or cannot be recreated.
    bool reset();

    // Getters
    size_t get_sample_type_length();

    ProfileBorrow borrow();

    // constref getters
    const ValueIndex& val();

    // What a sample contributes to the frame truncation stats
    struct FrameRecord
    {
        FrameCollector collector;
        size_t kept_frames;
        size_t dropped_frames;
        unsigned int max_frames;
        uint64_t memalloc_walk_ns;
    };

    // collect
    bool collect(const ddprof::DictionarySample& sample, int64_t endtime_ns, const std::optional<FrameRecord>& frames);
};
} // namespace Datadog
