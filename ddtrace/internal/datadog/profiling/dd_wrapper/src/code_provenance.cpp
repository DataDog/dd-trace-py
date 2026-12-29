#include "code_provenance.hpp"

#include <fstream>
#include <sstream>
#include <string>
#include <string_view>

namespace Datadog {

CodeProvenance&
CodeProvenance::get_instance()
{
    // Never destroy this object. At exit, uWSGI runs native atexit handlers
    // before it finalizes Python, but the final profile upload still reads
    // json_str after that point. If this static were destroyed at exit, that
    // read would touch freed memory and the upload would be corrupted.
    static CodeProvenance* const instance = new CodeProvenance();
    return *instance;
}

std::string_view
CodeProvenance::get_json_str()
{
    return json_str;
}

void
CodeProvenance::set_file_path(std::string_view file_path)
{
    std::ifstream ifs{ std::string(file_path) };
    if (!ifs.is_open()) {
        return;
    }
    std::ostringstream oss;
    oss << ifs.rdbuf();
    this->json_str = oss.str();
}

}
