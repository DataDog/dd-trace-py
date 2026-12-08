#pragma once

#include <cstddef>
#include <cstdint>
#include <string_view>

namespace Datadog {

// Self-time leaf-frame attribution bucket for a CPU/wall profiling sample.
// Only the innermost (index 0, leaf) frame filename is classified so wrapper
// frames higher in the call stack never inflate SDK attribution.
enum class LeafFrameCategory : uint8_t
{
    Unclassified = 0, // No frames recorded yet
    NonSdk = 1,       // Application, stdlib, third-party, or synthetic (<native>/<runtime>) frame
    SdkProfiling = 2, // ddtrace/profiling/, ddtrace/internal/datadog/profiling/, ddtrace/internal/profiling/, echion
    SdkTracing = 3,   // ddtrace/_trace/, ddtrace/trace/, ddtrace/contrib/, ddtrace/internal/writer/,
                      // ddtrace/internal/telemetry/, ddtrace/propagation/
    SdkAppSec = 4,    // ddtrace/appsec/, ddtrace/iast/
    SdkOther = 5,     // Other ddtrace/ frames
};

namespace detail {

constexpr bool
is_path_sep(char c) noexcept
{
    return c == '/' || c == '\\';
}

inline bool
starts_with(std::string_view sv, std::string_view prefix) noexcept
{
    return sv.size() >= prefix.size() && sv.compare(0, prefix.size(), prefix) == 0;
}

inline LeafFrameCategory
classify_ddtrace_subpath(std::string_view sub) noexcept
{
    if (sub.empty()) {
        return LeafFrameCategory::SdkOther;
    }

    switch (sub[0]) {
        case 'p':
            if (starts_with(sub, "profiling/")) {
                return LeafFrameCategory::SdkProfiling;
            }
            if (starts_with(sub, "propagation/")) {
                return LeafFrameCategory::SdkTracing;
            }
            break;
        case '_':
            if (starts_with(sub, "_trace/")) {
                return LeafFrameCategory::SdkTracing;
            }
            break;
        case 't':
            if (starts_with(sub, "trace/")) {
                return LeafFrameCategory::SdkTracing;
            }
            break;
        case 'c':
            if (starts_with(sub, "contrib/")) {
                return LeafFrameCategory::SdkTracing;
            }
            break;
        case 'a':
            if (starts_with(sub, "appsec/")) {
                return LeafFrameCategory::SdkAppSec;
            }
            break;
        case 'i':
            if (starts_with(sub, "iast/")) {
                return LeafFrameCategory::SdkAppSec;
            }
            if (starts_with(sub, "internal/")) {
                const std::string_view isub = sub.substr(9);
                if (!isub.empty()) {
                    switch (isub[0]) {
                        case 'd':
                            if (starts_with(isub, "datadog/profiling/")) {
                                return LeafFrameCategory::SdkProfiling;
                            }
                            break;
                        case 'p':
                            if (starts_with(isub, "profiling/")) {
                                return LeafFrameCategory::SdkProfiling;
                            }
                            break;
                        case 'w':
                            if (starts_with(isub, "writer/")) {
                                return LeafFrameCategory::SdkTracing;
                            }
                            break;
                        case 't':
                            if (starts_with(isub, "telemetry/")) {
                                return LeafFrameCategory::SdkTracing;
                            }
                            break;
                        default:
                            break;
                    }
                }
            }
            break;
        default:
            break;
    }

    return LeafFrameCategory::SdkOther;
}

} // namespace detail

// Classify a leaf frame filename into an SDK attribution category.
// Zero-allocation, single-pass string_view scan (~5-10 ns per call).
inline LeafFrameCategory
classify_leaf_filename(std::string_view filename) noexcept
{
    if (filename.empty() || filename[0] == '<') {
        return LeafFrameCategory::NonSdk;
    }

    // Fast path: look for "ddtrace/" at a path boundary.
    constexpr std::string_view ddtrace_marker = "ddtrace/";
    size_t pos = filename.find(ddtrace_marker);
    while (pos != std::string_view::npos) {
        if (pos == 0 || detail::is_path_sep(filename[pos - 1])) {
            return detail::classify_ddtrace_subpath(filename.substr(pos + ddtrace_marker.size()));
        }
        pos = filename.find(ddtrace_marker, pos + ddtrace_marker.size());
    }

    // Fallback for standalone echion frames outside ddtrace/ (e.g. echion/... or .../echion/...).
    constexpr std::string_view echion_marker = "echion";
    pos = filename.find(echion_marker);
    while (pos != std::string_view::npos) {
        const bool left_ok = (pos == 0 || detail::is_path_sep(filename[pos - 1]));
        const size_t after = pos + echion_marker.size();
        const bool right_ok = (after == filename.size() || detail::is_path_sep(filename[after]) ||
                               filename[after] == '.' || filename[after] == '_');
        if (left_ok && right_ok) {
            return LeafFrameCategory::SdkProfiling;
        }
        pos = filename.find(echion_marker, after);
    }

    return LeafFrameCategory::NonSdk;
}

} // namespace Datadog
