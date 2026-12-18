#pragma once

// C++ wrappers over the libdatadog profiling C FFI (datadog/common.h, datadog/profiling.h).
//
// The wrappers own what libdatadog hands back, so an early return cannot leak it, and add no
// behaviour of their own. They depend only on the libdatadog C headers and the standard library.
// The namespace is datadog::profiling::ffi because datadog::profiling belongs to libdatadog's CXX
// bridge, and a translation unit may see both.

extern "C"
{
#include <datadog/common.h>
#include <datadog/profiling.h>
}

#include <string_view>

namespace datadog::profiling::ffi {

// Owns a ddog_prof_Status, the error type of the dictionary and Profile_add2 APIs, and frees its
// message when destroyed.
// A status is an error if and only if `err` is non-null. `flags` only says whether the message is
// heap-allocated; it is 0 for static messages, which include every out-of-memory error, so it must
// not be used to detect failure.
class [[nodiscard]] Status
{
  public:
    explicit Status(ddog_prof_Status raw) noexcept
      : raw_{ raw }
    {
    }
    ~Status()
    {
        // Skipping the call when OK keeps the success path free of FFI calls.
        if (raw_.err != nullptr) {
            ddog_prof_Status_drop(&raw_);
        }
    }

    Status(const Status&) = delete;
    Status& operator=(const Status&) = delete;
    Status(Status&&) = delete;
    Status& operator=(Status&&) = delete;

    bool ok() const noexcept { return raw_.err == nullptr; }

    // Empty when ok(). Valid until this Status is destroyed.
    std::string_view message() const noexcept { return ok() ? std::string_view{} : std::string_view{ raw_.err }; }

  private:
    ddog_prof_Status raw_;
};

} // namespace datadog::profiling::ffi
