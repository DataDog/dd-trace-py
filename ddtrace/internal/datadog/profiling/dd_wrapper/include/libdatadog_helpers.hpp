#pragma once

#include <array>
#include <cstdint>
#include <exception>
#include <iostream>
#include <optional>
#include <string>
#include <string_view>

#include <datadog/profiling.hpp>

namespace Datadog {
namespace ddprof = datadog::profiling;

namespace strings = ddprof::strings;

// Interned string id. It converts to void* like the C API's pointer ids did, so callers can key
// caches on the handle.
struct string_id
{
    ddprof::DictionaryStringId id{};

    operator void*() const noexcept { return id.handle; }
};

using function_id = ddprof::DictionaryFunctionId;

// Intern a string into libdatadog, returning a string ID
// (or nullopt if interning failed).
// Passing the same string twice will deduplicate the string and return
// the same string ID.
std::optional<string_id>
intern_string(std::string_view s);

// There's currently no need to offer custom tags, so there's no interface for
// it.  Instead, tags are keyed and populated based on this table, then
// referenced in `add_tag()`.
// There are two columns because runtime-id has a dash, which can't be used
// within a C++ symbol name.
#define EXPORTER_TAGS(X)                                                                                               \
    X(language, "language")                                                                                            \
    X(dd_env, "env")                                                                                                   \
    X(service, "service")                                                                                              \
    X(version, "version")                                                                                              \
    X(runtime_version, "runtime_version")                                                                              \
    X(runtime, "runtime")                                                                                              \
    X(runtime_id, "runtime-id")                                                                                        \
    X(process_id, "process_id")                                                                                        \
    X(profiler_version, "profiler_version")                                                                            \
    X(library_version, "library_version")                                                                              \
    X(profile_seq, "profile_seq")                                                                                      \
    X(is_crash, "is_crash")                                                                                            \
    X(severity, "severity")

// Here there are two columns because the Datadog backend expects these labels
// to have spaces in the names.
#define EXPORTER_LABELS(X)                                                                                             \
    X(exception_type, "exception type")                                                                                \
    X(exception_message, "exception message")                                                                          \
    X(thread_id, "thread id")                                                                                          \
    X(thread_native_id, "thread native id")                                                                            \
    X(thread_name, "thread name")                                                                                      \
    X(task_id, "task id")                                                                                              \
    X(task_name, "task name")                                                                                          \
    X(origin_task_id, "origin task id")                                                                                \
    X(origin_task_name, "origin task name")                                                                            \
    X(span_id, "span id")                                                                                              \
    X(local_root_span_id, "local root span id")                                                                        \
    X(trace_type, "trace type")                                                                                        \
    X(class_name, "class name")                                                                                        \
    X(lock_name, "lock name")                                                                                          \
    X(gpu_device_name, "gpu device name")                                                                              \
    X(allocator_domain, "allocator domain")

#define X_ENUM(a, b) a,
#define X_STR(a, b) b,

enum class ExportTagKey : std::uint8_t
{
    EXPORTER_TAGS(X_ENUM) Length_
};

enum class ExportLabelKey : std::uint8_t
{
    EXPORTER_LABELS(X_ENUM) Length_
};

inline std::string_view
to_string(ExportTagKey key)
{
    constexpr auto num_keys = static_cast<size_t>(ExportTagKey::Length_);
    constexpr std::array<std::string_view, num_keys> keys = { EXPORTER_TAGS(X_STR) };
    constexpr std::string_view invalid; // just the empty string (but can be referenced)

    if (static_cast<size_t>(key) >= num_keys) {
        return invalid;
    }
    return keys[static_cast<size_t>(key)];
}

inline std::string_view
to_string(ExportLabelKey key)
{
    constexpr auto num_keys = static_cast<size_t>(ExportLabelKey::Length_);
    constexpr std::array<std::string_view, num_keys> keys = { EXPORTER_LABELS(X_STR) };
    constexpr std::string_view invalid; // just the empty string (but can be referenced)

    if (static_cast<size_t>(key) >= num_keys) {
        return invalid;
    }
    return keys[static_cast<size_t>(key)];
}

inline bool
add_tag(rust::Vec<ddprof::Tag>& tags, std::string_view key, std::string_view val, std::string& errmsg)
{
    static bool already_warned = false;
    if (key.empty() || val.empty()) {
        return false;
    }

    // rust::Vec::push_back can still throw on allocation/panic. This is a local
    // C++ guard for tag-vector construction, not libdatadog Rust Result<T>
    // propagation through CXX.
    try {
        tags.push_back(ddprof::Tag{ strings::bytes(key), strings::bytes(val) });
        return true;
    } catch (const std::exception& err) {
        if (!already_warned) {
            already_warned = true;
            errmsg = err.what();
            std::cerr << errmsg << std::endl;
        }
        return false;
    }
}

inline bool
add_tag(rust::Vec<ddprof::Tag>& tags, const ExportTagKey key, std::string_view val, std::string& errmsg)
{
    const std::string_view key_sv = to_string(key);
    if (val.empty() || key_sv.empty()) {
        return false;
    }

    return add_tag(tags, key_sv, val, errmsg);
}

namespace internal {

// Fork-safe cached interning for label keys.
// The cache is stored in the ProfilerState singleton and reset on fork.
std::optional<ddprof::DictionaryStringId>
to_interned_string(ExportLabelKey key);

} // namespace internal

// Keep macros from propagating
#undef X_STR
#undef X_ENUM
#undef EXPORTER_TAGS
#undef EXPORTER_LABELS

} // namespace Datadog
