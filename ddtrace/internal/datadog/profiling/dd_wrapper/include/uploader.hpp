#pragma once

#include "ddup_interface.hpp"
#include "libdatadog_helpers.hpp"

#include <optional>
#include <string>

namespace Datadog {

// Uploader handles uploading encoded profiles to the Datadog backend.
// Upload state (lock, cancellation token, sequence number) is stored in the ProfilerState singleton.
class Uploader
{
  private:
    std::string output_filename;
    std::optional<rust::Box<ddprof::ProfileExporter>> profile_exporter{};
    std::optional<rust::Box<ddprof::EncodedProfile>> encoded_profile{};
    std::string internal_metadata_json;
    std::string process_tags;

    bool export_to_file(const ddprof::EncodedProfile& encoded);

  public:
    UploadResult upload_unlocked(); // Version that assumes lock is already held
    static void cancel_inflight();
    static void lock();
    static void unlock();

    Uploader(std::string_view _url,
             rust::Box<ddprof::ProfileExporter> profile_exporter,
             rust::Box<ddprof::EncodedProfile> encoded,
             std::string _internal_metadata_json,
             std::string_view _process_tags);
    ~Uploader();

    // Disable copy constructor and copy assignment operator.
    Uploader(const Uploader&) = delete;
    Uploader& operator=(const Uploader&) = delete;

    Uploader(Uploader&&) noexcept = default;
    Uploader& operator=(Uploader&&) noexcept = default;
};

} // namespace Datadog
