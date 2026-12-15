#include "test_utils.hpp"
#include "uploader_builder.hpp"

#include <gtest/gtest.h>

#include <dlfcn.h>

#include <chrono>
#include <cstdlib>
#include <future>
#include <thread>
#include <variant>

namespace {

bool serialize_called = false;
bool sample_added_during_serialize = false;
std::thread sampler;

}

// Calls from dd_wrapper bind to this definition instead of the one in _native, which it forwards to. Before it
// does, it adds a sample from another thread, as a sampler would while an upload serializes the previous profile.
extern "C" ddog_prof_Profile_SerializeResult
ddog_prof_Profile_serialize(ddog_prof_Profile* profile, const ddog_Timespec* start_time, const ddog_Timespec* end_time)
{
    using SerializeFn = decltype(&ddog_prof_Profile_serialize);
    static auto* real_serialize = reinterpret_cast<SerializeFn>(dlsym(RTLD_NEXT, "ddog_prof_Profile_serialize"));

    serialize_called = true;
    std::promise<void> added;
    auto added_future = added.get_future();
    sampler = std::thread([added = std::move(added)]() mutable {
        send_sample(1);
        added.set_value();
    });
    // If the profile lock is held here, the sample is only added after build() releases it.
    sample_added_during_serialize = added_future.wait_for(std::chrono::seconds(5)) == std::future_status::ready;
    return real_serialize(profile, start_time, end_time);
}

void
build_adds_sample_during_serialize()
{
    configure("my_test_service", "my_test_env", "0.0.1", "https://127.0.0.1:9126", "cpython", "3.10.6", "3.100", 256);
    send_sample(1);

    auto uploader_or_err = Datadog::UploaderBuilder::build();
    if (sampler.joinable()) {
        sampler.join();
    }

    const bool ok =
      serialize_called && sample_added_during_serialize && std::holds_alternative<Datadog::Uploader>(uploader_or_err);
    std::exit(ok ? 0 : 1);
}

TEST(UploaderBuilderDeathTest, SampleAddedWhileSerializing)
{
    EXPECT_EXIT(build_adds_sample_during_serialize(), ::testing::ExitedWithCode(0), "");
}
