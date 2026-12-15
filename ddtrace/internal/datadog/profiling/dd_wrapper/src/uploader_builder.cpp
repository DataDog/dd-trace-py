#include "uploader_builder.hpp"

#include "libdatadog_helpers.hpp"
#include "profiler_state.hpp"
#include "sample.hpp"

#include <numeric>
#include <optional>
#include <string>
#include <string_view>
#include <unistd.h>
#include <utility>
#include <variant>
#include <vector>

void
Datadog::UploaderBuilder::set_env(std::string_view _dd_env)
{
    if (!_dd_env.empty()) {
        ProfilerState::get().dd_env = _dd_env;
    }
}

void
Datadog::UploaderBuilder::set_service(std::string_view _service)
{
    if (!_service.empty()) {
        ProfilerState::get().service = _service;
    }
}

void
Datadog::UploaderBuilder::set_version(std::string_view _version)
{
    if (!_version.empty()) {
        ProfilerState::get().version = _version;
    }
}

void
Datadog::UploaderBuilder::set_runtime(std::string_view _runtime)
{
    if (!_runtime.empty()) {
        ProfilerState::get().runtime = _runtime;
    }
}

void
Datadog::UploaderBuilder::set_runtime_id(std::string_view _runtime_id)
{
    if (!_runtime_id.empty()) {
        ProfilerState::get().runtime_id = _runtime_id;
    }
}

void
Datadog::UploaderBuilder::set_process_id()
{
    auto pid = getpid();
    ProfilerState::get().process_id = std::to_string(pid);
}

void
Datadog::UploaderBuilder::set_runtime_version(std::string_view _runtime_version)
{
    if (!_runtime_version.empty()) {
        ProfilerState::get().runtime_version = _runtime_version;
    }
}

void
Datadog::UploaderBuilder::set_profiler_version(std::string_view _profiler_version)
{
    if (!_profiler_version.empty()) {
        ProfilerState::get().profiler_version = _profiler_version;
    }
}

void
Datadog::UploaderBuilder::set_url(std::string_view _url)
{
    if (!_url.empty()) {
        ProfilerState::get().url = _url;
    }
}

void
Datadog::UploaderBuilder::set_tag(std::string_view _key, std::string_view _val)
{
    if (!_key.empty() && !_val.empty()) {
        ProfilerState::get().user_tags[std::string(_key)] = std::string(_val);
    }
}

void
Datadog::UploaderBuilder::set_process_tags(std::string_view p_tags)
{
    if (!p_tags.empty()) {
        ProfilerState::get().process_tags = p_tags;
    }
}

void
Datadog::UploaderBuilder::set_output_filename(std::string_view _output_filename)
{
    if (!_output_filename.empty()) {
        ProfilerState::get().output_filename = _output_filename;
    }
}

void
Datadog::UploaderBuilder::set_max_timeout_ms(uint64_t _max_timeout_ms)
{
    ProfilerState::get().max_timeout_ms = _max_timeout_ms;
}

std::string
join(const std::vector<std::string>& vec, const std::string& delim)
{
    return std::accumulate(vec.begin(),
                           vec.end(),
                           std::string(),
                           [&delim](const std::string& left, const std::string& right) -> std::string {
                               // If the left and right operands are empty, we don't want to add a delimiter
                               if (left.empty()) {
                                   return right;
                               }
                               if (right.empty()) {
                                   return left;
                               }
                               return left + delim + right;
                           });
}

std::variant<Datadog::Uploader, Datadog::UploaderBuildError>
Datadog::UploaderBuilder::build()
{
    auto& state = ProfilerState::get();

    rust::Vec<ddprof::Tag> tags;

    // Add the tags. In the average case, the user has a structural problem with
    // one of their tags, but it's really annoying to have to iteratively fix several
    // tags, so we'll just collect all the reasons and report them all at once.
    std::vector<std::string> reasons{};
    const std::vector<std::pair<ExportTagKey, std::string_view>> tag_data = {
        { ExportTagKey::dd_env, state.dd_env },
        { ExportTagKey::service, state.service },
        { ExportTagKey::version, state.version },
        { ExportTagKey::language, language },
        { ExportTagKey::runtime, state.runtime },
        { ExportTagKey::runtime_id, state.runtime_id },
        { ExportTagKey::runtime_version, state.runtime_version },
        { ExportTagKey::profiler_version, state.profiler_version },
        { ExportTagKey::process_id, state.process_id }
    };

    for (const auto& [tag, data] : tag_data) {
        if (!data.empty()) {
            std::string errmsg;
            if (!add_tag(tags, tag, data, errmsg)) {
                reasons.push_back(std::string(to_string(tag)) + ": " + errmsg);
            }
        }
    }

    // Add the user-defined tags, if any.
    for (const auto& tag : state.user_tags) {
        std::string errmsg;
        if (!add_tag(tags, tag.first, tag.second, errmsg)) {
            reasons.push_back(std::string(tag.first) + ": " + errmsg);
        }
    }

    if (!reasons.empty()) {
        return UploaderBuildError{ UploaderBuildError::Kind::Config,
                                   "Error initializing exporter, missing or bad configuration: " +
                                     join(reasons, ", ") };
    }

    auto exporter_result = ddprof::ProfileExporter::create_agent_exporter(strings::bytes(g_library_name),
                                                                          strings::bytes(state.profiler_version),
                                                                          strings::bytes(family),
                                                                          std::move(tags),
                                                                          strings::bytes(state.url),
                                                                          state.max_timeout_ms,
                                                                          false);
    if (!exporter_result->ok()) {
        return UploaderBuildError{ UploaderBuildError::Kind::Config,
                                   std::string("Error initializing CXX exporter: ") +
                                     std::string(exporter_result->message()) };
    }
    auto profile_exporter = exporter_result->take_value();

    // Perform profile encoding before creating the Uploader.
    // Also take the Profiler Stats and reset the one being written to.
    std::optional<rust::Box<ddprof::EncodedProfile>> encoded;
    Datadog::ProfilerStats stats;
    {
        // Only keep the lock for the duration of the encoding operation.
        auto maybe_borrowed = state.profile_state.borrow();
        if (!maybe_borrowed.has_value()) {
            return UploaderBuildError{ UploaderBuildError::Kind::Config,
                                       "Profile is not available (not initialized or cleaned up)" };
        }
        auto& borrowed = *maybe_borrowed;

        // Swap the ProfilerStats (which replaces the one being written to with an empty state).
        // We do this first as we still want to reset ProfilerStats if the serialization fails.
        std::swap(stats, borrowed.stats);
        borrowed.stats.copy_fast_copy_metadata_from(stats);
        // Lock-free counts since the last snapshot belong to this profile. If serialize fails,
        // this object is destroyed and the counts go with it.
        stats.collect_pending();

        // Save the telemetry snapshot now, at the swap boundary, so it survives a
        // serialization failure that returns before the Uploader is created.
        // Frame truncation rides in this JSON (no separate take handoff).
        // If allocation fails, proceed without telemetry rather than crashing.
        try {
            state.last_upload_stats_json = stats.get_internal_metadata_json();
        } catch (const std::bad_alloc&) {
            state.last_upload_stats_json.clear();
        }

        // Try to encode the Profile (which will also reset it)
        auto encoded_result = borrowed.profile.serialize();
        if (!encoded_result->ok()) {
            // The profile is dropped. Count it, with the earlier failures that the swapped-out stats
            // were holding, in the stats of the next profile so that its upload reports them.
            borrowed.stats.add_serialize_failed_count(stats.get_serialize_failed_count() + 1);
            return UploaderBuildError{ UploaderBuildError::Kind::Serialize,
                                       "Error serializing CXX profile: " + std::string(encoded_result->message()) };
        }
        encoded = encoded_result->take_value();
    }

    return std::variant<Datadog::Uploader, UploaderBuildError>{ std::in_place_type<Datadog::Uploader>,
                                                                state.output_filename,
                                                                std::move(profile_exporter),
                                                                std::move(*encoded),
                                                                stats,
                                                                state.process_tags };
}
