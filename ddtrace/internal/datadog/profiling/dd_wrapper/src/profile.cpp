#include "profile.hpp"

#include "profile_borrow.hpp"
#include "profiler_state.hpp"
#include "result.hpp"

#include <iostream>
#include <utility>

namespace {

using ProfileResult = Datadog::Result<rust::Box<Datadog::ddprof::Profile>>;

ProfileResult
make_profile(const std::vector<Datadog::ddprof::SampleType>& sample_types, const Datadog::ddprof::Period& period)
{
    const auto* dict = Datadog::ProfilerState::get().get_profiles_dictionary();
    if (dict == nullptr) {
        return Datadog::ErrorMessage{ "CXX ProfileDictionary is not initialized" };
    }

    rust::Vec<Datadog::ddprof::SampleType> cxx_sample_types;
    for (const auto sample_type : sample_types) {
        cxx_sample_types.push_back(sample_type);
    }
    auto result = Datadog::ddprof::Profile::create_with_dictionary(std::move(cxx_sample_types), period, *dict);
    if (!result->ok()) {
        return Datadog::ErrorMessage{ std::string(result->message()) };
    }

    auto profile = result->take_value();
    profile->set_error_policy(Datadog::ddprof::ErrorPolicy::PrintOncePerOperation);
    return ProfileResult{ std::in_place_type<rust::Box<Datadog::ddprof::Profile>>, std::move(profile) };
}

} // namespace

void
Datadog::Profile::cleanup()
{
    const std::lock_guard<std::mutex> lock(profile_mtx);
    cur_profile.reset();
}

bool
Datadog::Profile::reset()
{
    const std::lock_guard<std::mutex> lock(profile_mtx);
    if (!cur_profile.has_value()) {
        return false;
    }
    cur_profiler_stats.reset_state();

    // The CXX Profile has no reset(), so replace it with an empty one that starts now.
    auto profile_result = make_profile(samplers, default_period);
    if (const auto* err = Datadog::error_if_any(profile_result)) {
        static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety
        if (!already_warned) {
            already_warned = true;
            std::cerr << "Error resetting profile: " << err->message << std::endl;
        }
        return false;
    }
    cur_profile.emplace(std::move(std::get<rust::Box<ddprof::Profile>>(profile_result)));
    return true;
}

void
Datadog::Profile::setup_samplers()
{
    // TODO propagate error if no valid samplers are defined
    samplers.clear();
    auto add_sampler = [this](ddprof::SampleType sample_type) {
        const size_t idx = this->samplers.size();
        this->samplers.push_back(sample_type);
        return idx;
    };

    // Check which samplers were enabled by the user
    if (0U != (type_mask & SampleType::CPU)) {
        val_idx.cpu_time = add_sampler(ddprof::SampleType::CpuTime);
        val_idx.cpu_count = add_sampler(ddprof::SampleType::CpuSamples);
    }
    if (0U != (type_mask & SampleType::Wall)) {
        val_idx.wall_time = add_sampler(ddprof::SampleType::WallTime);
        val_idx.wall_count = add_sampler(ddprof::SampleType::WallSamples);
    }
    if (0U != (type_mask & SampleType::Exception)) {
        val_idx.exception_count = add_sampler(ddprof::SampleType::ExceptionSamples);
    }
    if (0U != (type_mask & SampleType::LockAcquire)) {
        val_idx.lock_acquire_time = add_sampler(ddprof::SampleType::LockAcquireWait);
        val_idx.lock_acquire_count = add_sampler(ddprof::SampleType::LockAcquire);
    }
    if (0U != (type_mask & SampleType::LockRelease)) {
        val_idx.lock_release_time = add_sampler(ddprof::SampleType::LockReleaseHold);
        val_idx.lock_release_count = add_sampler(ddprof::SampleType::LockRelease);
    }
    if (0U != (type_mask & SampleType::Allocation)) {
        val_idx.alloc_space = add_sampler(ddprof::SampleType::AllocSpace);
        val_idx.alloc_count = add_sampler(ddprof::SampleType::AllocSamples);
    }
    if (0U != (type_mask & SampleType::Heap)) {
        val_idx.heap_space = add_sampler(ddprof::SampleType::HeapSpace);
        val_idx.heap_count = add_sampler(ddprof::SampleType::HeapLiveSamples);
    }
    if (0U != (type_mask & SampleType::GPUTime)) {
        val_idx.gpu_time = add_sampler(ddprof::SampleType::GpuTime);
        val_idx.gpu_count = add_sampler(ddprof::SampleType::GpuSamples);
    }
    if (0U != (type_mask & SampleType::GPUMemory)) {
        // In the backend the unit is called 'gpu-space', but maybe for consistency
        // it should be gpu-alloc-space
        // gpu-alloc-samples may be unused, but it's passed along for scaling purposes
        val_idx.gpu_alloc_space = add_sampler(ddprof::SampleType::GpuSpace);
        val_idx.gpu_alloc_count = add_sampler(ddprof::SampleType::GpuAllocSamples);
    }
    if (0U != (type_mask & SampleType::GPUFlops)) {
        // Technically "FLOPS" is a unit, but we call it a 'count' because no
        // other profiler uses it as a unit.
        val_idx.gpu_flops = add_sampler(ddprof::SampleType::GpuFlops);
        val_idx.gpu_flops_samples = add_sampler(ddprof::SampleType::GpuFlopsSamples);
    }

    // Whatever the first sampler happens to be is the default "period" for the profile
    // The value of 1 is a pointless default.
    if (!samplers.empty()) {
        default_period = { .value_type = samplers[0], .value = 1 };
    }
}

size_t
Datadog::Profile::get_sample_type_length()
{
    return samplers.size();
}

std::optional<Datadog::ProfileBorrow>
Datadog::Profile::borrow()
{
    std::unique_lock<std::mutex> lk(profile_mtx);
    if (!cur_profile.has_value()) {
        return std::nullopt;
    }
    return ProfileBorrow{ std::move(lk), *cur_profile.value(), cur_profiler_stats };
}

Datadog::Borrow<Datadog::ProfilerStats>
Datadog::Profile::borrow_stats()
{
    return Borrow<ProfilerStats>{ std::unique_lock<std::mutex>(profile_mtx), cur_profiler_stats };
}

void
Datadog::Profile::one_time_init(SampleType type, unsigned int _max_nframes)
{
    std::call_once(init_once, [this, type, _max_nframes]() { one_time_init_impl(type, _max_nframes); });
}

void
Datadog::Profile::one_time_init_impl(SampleType type, unsigned int _max_nframes)
{
    static bool already_warned = false; // cppcheck-suppress threadsafety-threadsafety

    // nframes
    max_nframes = _max_nframes;

    // Set the type mask
    const unsigned int mask_as_int = type & SampleType::All;
    if (mask_as_int == 0) {
        // This can't happen in contemporary dd-trace-py, but we need better handling around this case
        if (!already_warned) {
            already_warned = true;
            std::cerr << "No valid sample types were enabled" << std::endl;
        }
        return;
    }
    type_mask = static_cast<SampleType>(mask_as_int);

    // Setup the samplers
    setup_samplers();

    // We need to initialize the profiles
    auto profile_result = make_profile(samplers, default_period);
    if (const auto* err = Datadog::error_if_any(profile_result)) {
        if (!already_warned) {
            already_warned = true;
            std::cerr << "Error initializing cur_profile: " << err->message << std::endl;
        }
        return;
    }
    cur_profile.emplace(std::move(std::get<rust::Box<ddprof::Profile>>(profile_result)));
}

const Datadog::ValueIndex&
Datadog::Profile::val()
{
    return val_idx;
}

bool
Datadog::Profile::collect(const ddprof::DictionarySample& sample,
                          int64_t endtime_ns,
                          const std::optional<FrameRecord>& frames)
{
    const std::lock_guard<std::mutex> lock(profile_mtx);
    if (!cur_profile.has_value()) {
        return false;
    }
    const auto ok = endtime_ns == 0 ? cur_profile.value()->add_dictionary_sample(sample)
                                    : cur_profile.value()->add_dictionary_sample(sample, endtime_ns);
    if (!ok) {
        return false;
    }
    if (frames) {
        cur_profiler_stats.record_frame_truncation(
          frames->collector, frames->kept_frames, frames->dropped_frames, frames->max_frames);
        if (frames->memalloc_walk_ns > 0) {
            cur_profiler_stats.add_memalloc_walk_ns(frames->memalloc_walk_ns);
        }
    }
    return true;
}

void
Datadog::Profile::prefork()
{
    // Lock the profile mutex before fork to ensure the sampling thread is not
    // mid-allocation inside add_dictionary_sample when the fork happens.
    // If the sampling thread is currently inside collect(), this will block
    // until it finishes, guaranteeing the IndexSet<StackTrace> is in a
    // fully-consistent state before the child drops the profile.
    profile_mtx.lock();
}

void
Datadog::Profile::postfork_parent()
{
    profile_mtx.unlock();
}

void
Datadog::Profile::postfork_child()
{
    // Reset the profiler stats to clear any samples collected in the parent process
    cur_profiler_stats.reset_state();
    // The parent reports its own failed serializations.
    cur_profiler_stats.clear_serialize_failed_count();

    // Drop the old profile - it references the old (now-released) dictionary
    cur_profile.reset();

    // Create a new profile with the new dictionary
    auto profile_result = make_profile(samplers, default_period);
    if (const auto* err = Datadog::error_if_any(profile_result)) {
        std::cerr << "Error re-initializing profile after fork: " << err->message << std::endl;
    } else {
        cur_profile.emplace(std::move(std::get<rust::Box<ddprof::Profile>>(profile_result)));
    }

    // Unlock profile_mtx, which was locked by prefork.
    profile_mtx.unlock();
}
