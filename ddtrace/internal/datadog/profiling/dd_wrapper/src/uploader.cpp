#include "uploader.hpp"

#include "code_provenance.hpp"
#include "profiler_state.hpp"

#include <exception>
#include <fstream> // ofstream
#include <iostream>
#include <sstream> // ostringstream
#include <string>
#include <string_view>
#include <unistd.h> // getpid

using namespace Datadog;

namespace {

// The CXX exporter reports a non-2xx answer from the endpoint as a failed Status whose message starts
// with this prefix (libdd-profiling src/cxx/profile_exporter.rs). It does not expose the HTTP status
// code, so the message is the only way to tell a rejected upload from one that could not be sent.
constexpr std::string_view http_status_rejection_prefix = "Failed to export profile: HTTP ";

bool
is_http_status_rejection(const ddprof::Status& status)
{
    const std::string message(status.message());
    return std::string_view(message).starts_with(http_status_rejection_prefix);
}

} // namespace

Datadog::Uploader::Uploader(std::string_view _output_filename,
                            rust::Box<ddprof::ProfileExporter> _profile_exporter,
                            rust::Box<ddprof::EncodedProfile> _encoded_profile,
                            Datadog::ProfilerStats _stats,
                            std::string_view _process_tags)
  : output_filename{ _output_filename }
  , profile_exporter{ std::move(_profile_exporter) }
  , encoded_profile{ std::move(_encoded_profile) }
  , profiler_stats{ _stats }
  , process_tags{ _process_tags }
{
    // Increment the upload sequence number every time we build an uploader.
    // Uploaders are use-once-and-destroy.
    ProfilerState::get().upload_seq++;
}

Datadog::Uploader::~Uploader()
{
    if (profile_exporter.has_value()) {
        cancel_inflight();
    }
}

bool
Datadog::Uploader::export_to_file(const ddprof::EncodedProfile& encoded, std::string_view internal_metadata_json)
{
    // Write the profile to a file using the following format for filename:
    // <output_filename>.<process_id>.<sequence_number>
    std::ostringstream oss;
    oss << output_filename << "." << getpid() << "." << ProfilerState::get().upload_seq.load();
    const std::string base_filename = oss.str();
    const std::string pprof_filename = base_filename + ".pprof";

    std::ofstream out(pprof_filename, std::ios::binary);
    if (!out.is_open()) {
        std::cerr << "Error opening output file " << pprof_filename << std::endl;
        return false;
    }

    const auto bytes = encoded.bytes();
    out.write(reinterpret_cast<const char*>(bytes.data()), static_cast<std::streamsize>(bytes.size()));
    // Close before checking: a buffered write can fail only when close() flushes it, e.g. on a full disk.
    out.close();
    if (out.fail()) {
        std::cerr << "Error writing to output file " << pprof_filename << std::endl;
        return false;
    }

    const std::string internal_metadata_filename = base_filename + ".internal_metadata.json";
    std::ofstream out_internal_metadata(internal_metadata_filename);
    out_internal_metadata << internal_metadata_json;
    out_internal_metadata.close();
    if (out_internal_metadata.fail()) {
        std::cerr << "Error writing to internal metadata file " << internal_metadata_filename << std::endl;
        return false;
    }

    const auto& info_json = ProfilerState::get().profiler_settings_info_json;
    if (!info_json.empty()) {
        const std::string info_filename = base_filename + ".info.json";
        std::ofstream out_info(info_filename);
        out_info << info_json;
        out_info.close();
        if (out_info.fail()) {
            std::cerr << "Error writing to info file " << info_filename << std::endl;
            return false;
        }
    }

    return true;
}

UploadResult
Datadog::Uploader::upload_unlocked()
{
    if (!encoded_profile.has_value()) {
        std::cerr << "No encoded profile available for upload" << std::endl;
        return UploadResult::ExportFailed;
    }

    const auto internal_metadata_json = profiler_stats.get_internal_metadata_json();

    if (!output_filename.empty()) {
        return export_to_file(**encoded_profile, internal_metadata_json) ? UploadResult::Ok
                                                                         : UploadResult::ExportFailed;
    }

    if (!profile_exporter.has_value()) {
        std::cerr << "No profile exporter available for upload" << std::endl;
        return UploadResult::ExportFailed;
    }

    rust::Vec<ddprof::AttachmentFile> files_to_compress;
    const std::string_view code_provenance_json = CodeProvenance::get_instance().get_json_str();
    if (!code_provenance_json.empty()) {
        files_to_compress.reserve(1);
        files_to_compress.push_back(ddprof::AttachmentFile{
          strings::bytes("code-provenance.json"),
          { reinterpret_cast<const std::uint8_t*>(code_provenance_json.data()), code_provenance_json.size() },
        });
    }

    rust::Vec<ddprof::Tag> additional_tags;
    const auto& info_json = ProfilerState::get().profiler_settings_info_json;

    // Keep one local exception boundary around upload setup so unexpected C++
    // exceptions leave the Uploader in a clean state. Expected libdatadog upload
    // failures are reported by Status below; this is not handling a thrown Rust
    // Result<T> from libdatadog.
    try {
        // Before starting a new upload, we need to cancel the current one (if it exists).
        // To do that, we exchange the current cancellation token with a new one (which will be used for our own
        // upload). If the current cancellation token was not null, then we use it to cancel the ongoing upload, then
        // drop it. Other threads can use our own cancellation token to cancel our upload as soon as we have exchanged
        // it. Note: we need to make (and use) a clone of the new cancellation token for the request, in case another
        // thread cancels our upload and drops the token.
        auto new_cancel = ddprof::CancellationToken::create();
        auto cancel_for_request = new_cancel->clone();
        cancel_and_drop(ProfilerState::get().upload_cancel.exchange(into_upload_cancel(std::move(new_cancel))));

        auto encoded = std::move(*encoded_profile);
        encoded_profile.reset();

        const auto status = (*profile_exporter)
                              ->send_encoded_profile_with_cancellation(std::move(encoded),
                                                                       std::move(files_to_compress),
                                                                       std::move(additional_tags),
                                                                       strings::bytes(process_tags),
                                                                       strings::bytes(internal_metadata_json),
                                                                       strings::bytes(info_json),
                                                                       *cancel_for_request);
        if (!status.check_and_print()) {
            return is_http_status_rejection(status) ? UploadResult::ExportRejected : UploadResult::ExportFailed;
        }
        return UploadResult::Ok;
    } catch (const std::exception& err) {
        std::cerr << "Error uploading CXX profile: " << err.what() << std::endl;
        return UploadResult::ExportFailed;
    }
}

void
Datadog::Uploader::lock()
{
    ProfilerState::get().upload_lock.lock();
}

void
Datadog::Uploader::unlock()
{
    ProfilerState::get().upload_lock.unlock();
}

void
Datadog::Uploader::cancel_inflight()
{
    // Cancel the current upload if there is one.
    // We replace the cancellation token with a null token as we don't have anything
    // else to provide (here, we are not starting a new upload).
    cancel_and_drop(ProfilerState::get().upload_cancel.exchange(nullptr));
}
