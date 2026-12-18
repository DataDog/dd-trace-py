#include "uploader_builder.hpp"

#include "libdatadog_helpers.hpp"
#include "profiler_state.hpp"
#include "sample.hpp"

#include <new>
#include <numeric>
#include <string>
#include <string_view>
#include <unistd.h>
#include <utility>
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

void
Datadog::UploaderBuilder::reset_config()
{
    auto& state = ProfilerState::get();
    state.dd_env.clear();
    state.service.clear();
    state.version.clear();
    state.user_tags.clear();
    state.output_filename.clear();
    state.process_tags.clear();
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

    // Setup the ddog_Exporter
    ddog_Vec_Tag tags = ddog_Vec_Tag_new();

    // Add the tags.  In the average case, the user has a structural problem with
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
        ddog_Vec_Tag_drop(tags);
        return UploaderBuildError{ UploaderBuildError::Kind::Config,
                                   "Error initializing exporter, missing or bad configuration: " +
                                     join(reasons, ", ") };
    }

    // If we're here, the tags are good, so we can initialize the exporter
    ddog_prof_ProfileExporter_Result res = ddog_prof_Exporter_new(
      to_slice("dd-trace-py"),
      to_slice(state.profiler_version),
      to_slice(family),
      &tags,
      ddog_prof_Endpoint_agent(to_slice(state.url), state.max_timeout_ms, /*use_system_resolver=*/false));
    ddog_Vec_Tag_drop(tags);

    if (res.tag == DDOG_PROF_PROFILE_EXPORTER_RESULT_ERR_HANDLE_PROFILE_EXPORTER) {
        auto& err = res.err;
        std::string errmsg = Datadog::err_to_msg(&err, "Error initializing exporter");
        ddog_Error_drop(&err); // errmsg contains a copy of err.message
        return UploaderBuildError{ UploaderBuildError::Kind::Config, std::move(errmsg) };
    }

    auto* ddog_exporter = &res.ok;

    // Perform profile encoding before creating the Uploader
    // Also take the stats of the profile, leaving fresh stats for the next one
    ddog_prof_Profile_SerializeResult encoded;
    ProfilerStats taken_stats;
    {
        // Only keep the lock for the duration of the encoding operation.
        auto borrowed = state.profile_state.borrow();

        // Try to encode the Profile (which will also reset it)
        encoded = ddog_prof_Profile_serialize(&borrowed.profile(), nullptr, nullptr);
        // Lock-free counts added from here on go to the next profile.
        borrowed.stats().collect_pending();
        taken_stats = std::exchange(borrowed.stats(), ProfilerStats{});
    }

    if (encoded.tag != DDOG_PROF_PROFILE_SERIALIZE_RESULT_OK) {
        // The profile is dropped with its stats. Keep them for telemetry, which reports the
        // profiler's overhead whether or not the profile is uploaded. If allocation fails,
        // proceed without telemetry rather than crashing.
        try {
            state.last_upload_stats_json = taken_stats.internal_metadata_json(state.process_stats, std::nullopt);
        } catch (const std::bad_alloc&) {
            state.last_upload_stats_json.clear();
        }
        state.process_stats.record_serialize_failure();
        auto err = encoded.err;
        std::string errmsg = Datadog::err_to_msg(&err, "Error serializing profile");
        ddog_Error_drop(&err);
        ddog_prof_Exporter_drop(ddog_exporter);
        return UploaderBuildError{ UploaderBuildError::Kind::Serialize, std::move(errmsg) };
    }

    // If allocation fails, upload without internal metadata or telemetry; the serialize failures taken for
    // this profile are then lost. "{}" fits in the small-string buffer, so it does not allocate; an empty
    // string would fail libdatadog's JSON parse.
    std::string internal_metadata_json;
    try {
        internal_metadata_json =
          taken_stats.internal_metadata_json(state.process_stats, state.process_stats.take_serialize_failures());
    } catch (const std::bad_alloc&) {
        internal_metadata_json = "{}";
    }

    // Telemetry reports the same stats as the upload, frame truncation included (no separate take
    // handoff). If allocation fails, proceed without telemetry.
    try {
        state.last_upload_stats_json = internal_metadata_json;
    } catch (const std::bad_alloc&) {
        state.last_upload_stats_json.clear();
    }

    // We create a std::variant here instead of creating a temporary Uploader object.
    // i.e. return Datadog::Uploader{ output_filename, *ddog_exporter, encoded.ok, std::move(internal_metadata_json) }
    // because above code creates a temporary Uploader object, moves it into the
    // variant, and then the destructor of the temporary Uploader object is called
    // when the temporary Uploader object goes out of scope.
    // This was necessary to avoid double-free from calling ddog_prof_Exporter_drop()
    // in the destructor of Uploader. See comments in uploader.hpp for more details.
    return std::variant<Datadog::Uploader, UploaderBuildError>{
        std::in_place_type<Datadog::Uploader>, state.output_filename, *ddog_exporter, encoded.ok,
        std::move(internal_metadata_json),     state.process_tags
    };
}
