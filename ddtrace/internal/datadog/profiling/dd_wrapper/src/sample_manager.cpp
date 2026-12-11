#include "sample_manager.hpp"

#include "constants.hpp"
#include "profiler_state.hpp"
#include "static_sample_pool.hpp"

void
Datadog::SampleManager::set_max_nframes(unsigned int _max_nframes)
{
    auto& state = ProfilerState::get();
    if (_max_nframes > 0) {
        state.max_nframes = _max_nframes;
    }

    // If the user has requested more than we're allowed to give, reduce the limit and warn the user.
    if (state.max_nframes > g_backend_max_nframes) {
        // We don't emit an error here for now.
        state.max_nframes = g_backend_max_nframes;
    }
}

void
Datadog::SampleManager::set_timeline(bool enable)
{
    ProfilerState::get().timeline_enabled = enable;
}

bool
Datadog::SampleManager::add_type(unsigned int type)
{
    auto& state = ProfilerState::get();
    // Profile columns are fixed in one_time_init. ORing a type after that
    // leaves the new ValueIndex slots at 0, so GC writes land in the CPU-time
    // column. Refuse late additions; enable GC on the first start instead.
    if (state.is_initialized()) {
        return (state.type_mask & static_cast<SampleType>(type)) == static_cast<SampleType>(type);
    }
    // Clamp with Known, not All — All would clear an enabled GC bit.
    state.type_mask = static_cast<SampleType>((state.type_mask | type) & SampleType::Known);
    return true;
}

void
Datadog::SampleManager::set_sample_pool_capacity(size_t capacity)
{
    if (capacity > 0) {
        ProfilerState::get().sample_pool_capacity = capacity;
    }
}

Datadog::Sample*
Datadog::SampleManager::start_sample()
{
    auto sample_opt = StaticSamplePool::take_sample();
    if (sample_opt.has_value()) {
        return sample_opt.value();
    }

    // Create a new Sample if we failed to get one.
    // Note that this could be leaked if another thread calls fork() before
    // the Sample is returned to the pool.
    auto& state = ProfilerState::get();
    return new Datadog::Sample(state.type_mask, state.max_nframes); // NOLINT(cppcoreguidelines-owning-memory)
}

void
Datadog::SampleManager::drop_sample(Datadog::Sample* sample)
{
    std::optional<Sample*> result_opt = StaticSamplePool::return_sample(sample);
    // If the pool is full, the pool returns the pointer and we need to delete the sample.
    if (result_opt.has_value()) {
        delete result_opt.value(); // NOLINT(cppcoreguidelines-owning-memory)
    }
}
