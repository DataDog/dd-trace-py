#include "code_provenance.hpp"
#include <gtest/gtest.h>

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <string>
#include <string_view>
#include <unistd.h>

namespace {

// Long enough to exceed small-string optimization (SSO) so std::string
// heap-allocates and a destroyed singleton would free the underlying buffer.
constexpr std::string_view kExpectedJson =
    R"({"v1":{"libraries":[{"kind":"package","name":"example-package","version":"1.0.0","paths":["/usr/local/lib/python3.14/site-packages/example"]}]}})";

void
verify_code_provenance_at_exit()
{
    std::string_view actual = Datadog::CodeProvenance::get_instance().get_json_str();
    if (actual != kExpectedJson) {
        std::_Exit(1);
    }
}

void
code_provenance_survives_atexit()
{
    // Register our exit handler BEFORE CodeProvenance::get_instance() is first
    // called. This mirrors uWSGI, which registers its plugin atexit handler
    // before Python code initializes CodeProvenance post-fork.
    // Because atexit handlers run in LIFO order, a destructible function-local
    // static would be destroyed before verify_code_provenance_at_exit runs.
    if (std::atexit(verify_code_provenance_at_exit) != 0) {
        std::_Exit(2);
    }

    std::filesystem::path tmp_path =
        std::filesystem::temp_directory_path() /
        ("dd_code_provenance_test_" + std::to_string(getpid()) + ".json");
    {
        std::ofstream ofs(tmp_path);
        ofs << kExpectedJson;
    }

    Datadog::CodeProvenance::get_instance().set_file_path(tmp_path.string());
    std::error_code ec;
    std::filesystem::remove(tmp_path, ec);

    if (Datadog::CodeProvenance::get_instance().get_json_str() != kExpectedJson) {
        std::_Exit(3);
    }

    std::exit(0);
}

} // namespace

TEST(CodeProvenanceDeathTest, SurvivesEarlierAtexitHandler)
{
    EXPECT_EXIT(code_provenance_survives_atexit(), ::testing::ExitedWithCode(0), "");
}

int
main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    (void)(::testing::GTEST_FLAG(death_test_style) = "threadsafe");
    return RUN_ALL_TESTS();
}
