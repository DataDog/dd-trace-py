#pragma once

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <iostream>
#include <sstream>
#include <string_view>
#include <unordered_map>
#include <utility>

#include "api/safe_context.h"
#include "api/safe_initializer.h"
#include "api/utils.h"
#include "constants.h"
#include "structmember.h"
#include "taint_tracking/source.h"
#include "taint_tracking/taint_range.h"
#include "utils/python_error_guard.h"
#include "utils/string_utils.h"

// Calls the specified method and applies the same ranges to the result. Used
// for wrapping simple methods that doesn't change the string size like upper(),
// lower() and similar.
template<class StrType>
StrType
api_common_replace(const py::str& string_method,
                   const StrType& candidate_text,
                   const py::args& args,
                   const py::kwargs& kwargs

);

template<class StrType>
StrType
all_as_formatted_evidence(const StrType& text, TagMappingMode tag_mapping_mode, const TaintedObjectMapTypePtr& tx_map)
{
    auto [ranges, ranges_error] = get_ranges(text.ptr(), tx_map);
    if (ranges_error) {
        return text;
    }
    return StrType(as_formatted_evidence(AnyTextObjectToString(text), ranges, tag_mapping_mode, nullopt));
}

tuple<TaintRangeRefs, TaintRangeRefs>
are_all_text_all_ranges(PyObject* candidate_text,
                        const py::tuple& parameter_list,
                        const TaintedObjectMapTypePtr& tx_map);

template<class StrType>
StrType
int_as_formatted_evidence(const StrType& text, TaintRangeRefs& text_ranges, TagMappingMode tag_mapping_mode)
{
    if (const auto tx_map = safe_get_tainted_object_map(text.ptr()); !tx_map) {
        return text;
    }
    return StrType(as_formatted_evidence(AnyTextObjectToString(text), text_ranges, tag_mapping_mode, nullopt));
}

string
as_formatted_evidence(const string& text,
                      TaintRangeRefs& text_ranges,
                      const optional<TagMappingMode>& tag_mapping_mode = TagMappingMode::Mapper,
                      const optional<const py::dict>& new_ranges = nullopt);

template<class StrType>
StrType
api_as_formatted_evidence(const StrType& text,
                          optional<const TaintRangeRefs>& text_ranges,
                          const optional<TagMappingMode>& tag_mapping_mode,
                          const optional<const py::dict>& new_ranges);

template<class StrType>
StrType
api_convert_escaped_text_to_taint_text(const StrType& taint_escaped_text, const TaintRangeRefs& ranges_orig);

py::bytearray
api_convert_escaped_text_to_taint_text_ba(const py::bytearray& taint_escaped_text, const TaintRangeRefs& ranges_orig);

template<class StrType>
std::tuple<StrType, TaintRangeRefs>
convert_escaped_text_to_taint_text(const StrType& taint_escaped_text, const TaintRangeRefs& ranges_orig);

bool
set_ranges_on_splitted(const py::object& source_str,
                       const TaintRangeRefs& source_ranges,
                       const py::list& split_result,
                       const TaintedObjectMapTypePtr& tx_map,
                       bool include_separator = false,
                       std::optional<RANGE_LENGTH> separator_length = std::nullopt);

template<class StrType>
bool
api_set_ranges_on_splitted(const StrType& source_str,
                           const TaintRangeRefs& source_ranges,
                           const py::list& split_result,
                           bool include_separator,
                           std::uint64_t context_id);

py::object
api_convert_escaped_text_to_taint_text(const py::object& taint_escaped_text,
                                       const TaintRangeRefs& ranges_orig,
                                       PyTextType py_str_type);
bool
has_pyerr();

std::string
has_pyerr_as_string();

/**
 * @brief Clear a pending Python error and return its description.
 *
 * Unlike has_pyerr_as_string(), which leaves the error set, this takes it. Use it for errors
 * raised by IAST's own propagation work, which must never reach the instrumented application.
 */
std::string
take_pyerr_as_string();

struct EVIDENCE_MARKS
{
    static constexpr const char* BLANK = "";
    static constexpr const char* START_EVIDENCE = ":+-";
    static constexpr const char* END_EVIDENCE = "-+:";
    static constexpr const char* LESS = "<";
    static constexpr const char* GREATER = ">";
};

inline bool
range_sort(const TaintRangePtr& t1, const TaintRangePtr& t2)
{
    return t1->start < t2->start;
}

inline string
get_tag(const string& content)
{
    if (content.empty()) {
        return { EVIDENCE_MARKS::BLANK };
    }

    return string(EVIDENCE_MARKS::LESS) + content + string(EVIDENCE_MARKS::GREATER);
}

inline string
get_default_content(const TaintRangePtr& taint_range)
{
    if (!taint_range->source.name.empty()) {
        return taint_range->source.name;
    }

    return {};
}

// TODO OPTIMIZATION: check if we can use instead a struct object with range_guid_map, new_ranges and default members so
// we dont have to get the keys by string
/**
 * @brief Replaces a taint range with a new range from the provided dictionary.
 *
 * This function takes a `TaintRangePtr` and an optional dictionary of new ranges.
 * If the `taint_range` is found in the dictionary, it is replaced with the corresponding new range.
 * If the `taint_range` is not found or if `new_ranges` is null, an empty string is returned.
 *
 * @param taint_range A shared pointer to the original taint range.
 * @param new_ranges An optional dictionary containing new taint ranges.
 * @return A string representation of the hash of the new taint range if replaced, otherwise an empty string.
 */
inline string
mapper_replace(const TaintRangePtr& taint_range, const optional<const py::dict>& new_ranges)
{

    if (!taint_range or !new_ranges.has_value() or py::len(*new_ranges) == 0) {
        return {};
    }

    // new_ranges.value throws a compile error: 'value' is unavailable: introduced in macOS 10.13
    const py::dict& new_ranges_value = *new_ranges;
    py::object o = py::cast(taint_range);

    if (!new_ranges_value.contains(o)) {
        return {};
    }
    // new_ranges.value throws a compile error: 'value' is unavailable: introduced in macOS 10.13
    const TaintRange new_range = py::cast<TaintRange>((*new_ranges)[o]);
    return to_string(new_range.get_hash());
}

// FIXME: maybe using an "unsigned" -1 as flag is not the best idea...
inline unsigned long int
getNum(const std::string& s)
{
    unsigned long int n = -1;
    try {
        n = std::stoul(s, nullptr, 10);
        if (errno != 0) {
            PyErr_Print();
        }
    } catch (std::exception&) {
        // throw std::invalid_argument("Value is too big");
        PyErr_Print();
    }
    return n;
}

inline py::object
process_flag_added_args(PyObject* orig_function, const int flag_added_args, PyObject* args, PyObject* kwargs)
{
    // If orig_function is not None and not the built-in str, bytes, or bytearray, slice args
    if (const auto orig_function_type = Py_TYPE(orig_function);
        orig_function != Py_None && orig_function_type != &PyUnicode_Type && orig_function_type != &PyByteArray_Type &&
        orig_function_type != &PyBytes_Type) {

        if (flag_added_args > 0) {
            const Py_ssize_t num_args = PyTuple_Size(args);
            PyObject* sliced_args_ptr = PyTuple_New(num_args - flag_added_args);
            if (sliced_args_ptr == nullptr) {
                return {};
            }
            py::tuple sliced_args = py::reinterpret_steal<py::tuple>(sliced_args_ptr);
            for (Py_ssize_t i = 0; i < num_args - flag_added_args; ++i) {
                PyObject* item = PyTuple_GetItem(args, i + flag_added_args);
                Py_INCREF(item);                              // Increase the reference count here
                PyTuple_SET_ITEM(sliced_args.ptr(), i, item); // Steal the reference
            }
            return py::reinterpret_steal<py::object>(PyObject_Call(orig_function, sliced_args.ptr(), kwargs));
        }
        // Else: call the original function with all args if no slicing is needed
        return py::reinterpret_steal<py::object>(PyObject_Call(orig_function, args, kwargs));
    }

    // If orig_function is None or one of the built-in types, return an owned view
    // of args so every path has the same ownership contract.
    return py::reinterpret_borrow<py::object>(args);
}

namespace detail {

inline bool
is_taint_tag_char(const char c) noexcept
{
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || c == '.' || c == '-';
}

inline bool
matches_at(const std::string_view text, const size_t pos, const std::string_view pattern) noexcept
{
    return pos + pattern.size() <= text.size() &&
           std::char_traits<char>::compare(text.data() + pos, pattern.data(), pattern.size()) == 0;
}

} // namespace detail

/**
 * @brief Splits a string containing taint markers into its textual components and the markers.
 *
 * This function takes a string that contains special taint markers (e.g., `:+-<...>-+:`) and splits it
 * into separate components: the plain text parts and the taint markers. The markers represent taint information
 * surrounding sections of the string, and the result is a vector where both text and markers are included as separate
 * elements.
 *
 * @param str_to_split The input string containing taint markers.
 *
 * @return A vector of strings where each element is either a part of the original text or a taint marker.
 *
 * @example
 * std::string tainted_str = "This :+-<123>-+:is a :+-<456>-+:test.";
 * std::vector<std::string> result = split_taints(tainted_str);
 * // result will be: ["This ", ":+-<123>-+:", "is a ", ":+-<456>-+:", "test."]
 */
inline vector<string>
split_taints(const string& str_to_split)
{
    constexpr std::string_view start_mark{ EVIDENCE_MARKS::START_EVIDENCE };
    constexpr std::string_view end_mark{ EVIDENCE_MARKS::END_EVIDENCE };
    constexpr char less_ch = EVIDENCE_MARKS::LESS[0];
    constexpr char greater_ch = EVIDENCE_MARKS::GREATER[0];

    const std::string_view text{ str_to_split };
    const size_t n = text.size();
    const char* data = text.data();
    vector<string> res;

    size_t last = 0;
    size_t i = 0;

    while (i < n) {
        size_t match_end = 0;

        if (data[i] == start_mark[0] && detail::matches_at(text, i, start_mark)) {
            // Start marker: :+-(<[0-9.a-z\-]+>)?
            match_end = i + start_mark.size();
            if (match_end < n && data[match_end] == less_ch) {
                size_t j = match_end + 1;
                while (j < n && detail::is_taint_tag_char(data[j])) {
                    ++j;
                }
                if (j > match_end + 1 && j < n && data[j] == greater_ch) {
                    match_end = j + 1;
                }
            }
        } else if (data[i] == less_ch) {
            // Tagged end marker: <[0-9.a-z\-]+>-+:
            size_t j = i + 1;
            while (j < n && detail::is_taint_tag_char(data[j])) {
                ++j;
            }
            if (j > i + 1 && j < n && data[j] == greater_ch && detail::matches_at(text, j + 1, end_mark)) {
                match_end = j + 1 + end_mark.size();
            }
        } else if (data[i] == end_mark[0] && detail::matches_at(text, i, end_mark)) {
            // Bare end marker: -+:
            match_end = i + end_mark.size();
        }

        if (match_end != 0) {
            res.emplace_back(data + last, i - last);
            res.emplace_back(data + i, match_end - i);
            last = match_end;
            i = match_end;
        } else {
            ++i;
        }
    }

    if (res.empty() || last < n) {
        res.emplace_back(data + last, n - last);
    }

    return res;
}

/**
 * @brief Retrieves a parameter from either the positional arguments, keyword arguments, or returns a default value.
 *
 * This function checks if a value is provided in the positional arguments (`args`) at the specified position.
 * If not found, it checks the keyword arguments (`kwargs`) for the specified key. If neither is found,
 * it returns the default value provided.
 *
 * @param position The position in the positional arguments (`args`) to check.
 * @param keyword_name The name of the keyword to search for in the keyword arguments (`kwargs`).
 * @param default_value The default value to return if the argument is not found in either `args` or `kwargs`.
 * @param args The list of positional arguments.
 * @param kwargs The dictionary of keyword arguments.
 *
 * @return The parameter found in the positional arguments, keyword arguments, or the default value if none is found.
 *
 * @example
 * py::args args = py::make_tuple(42);
 * py::kwargs kwargs;
 * py::object default_value = py::int_(0);
 * py::object result = parse_params(0, "key", default_value, args, kwargs);
 * // In this case, the result will be 42 (the positional argument).
 */
inline py::object
parse_param(size_t position,
            const char* keyword_name,
            const py::object& default_value,
            const py::args& args,
            const py::kwargs& kwargs)
{
    if (args.size() >= position + 1) {
        return args[position];
    }
    if (kwargs && kwargs.contains(keyword_name)) {
        return kwargs[keyword_name];
    }
    return default_value;
}

// Convert the kwnames of a function with METH_FASTCALL | METH_KEYWORDS to a classic kwargs dictionary
// so it can be used for other normal functions
inline py::object
kwnames_to_kwargs(PyObject* const* args, int nargs, PyObject* kwnames)
{
    py::object kwargs = py::reinterpret_steal<py::object>(PyDict_New());
    if (!kwargs) {
        return {}; // Memory allocation failed
    }

    if (kwnames == nullptr || nargs == 0 || args == nullptr) {
        return kwargs; // Return empty dictionary
    }

    Py_ssize_t nkwargs = PyTuple_Size(kwnames);

    // Iterate over the keyword arguments
    for (Py_ssize_t i = 0; i < nkwargs; ++i) {
        PyObject* key = PyTuple_GetItem(kwnames, i);
        PyObject* value = args[nargs + i];

        if (PyDict_SetItem(kwargs.ptr(), key, value) < 0) {
            return {};
        }
    }

    return kwargs;
}

void
pyexport_aspect_helpers(py::module& m);

// Yup. This is a macro. It's used to wrap the try-catch block around the aspect code to make sure no exceptions
// escape to the user code causing a SIGABRT. This is a common pattern in the IAST codebase.
// Why not a template function? Because performance. Even a simple one like this cause a huge increase in overhead
// on the fastest aspects:

/*
template<typename Func, typename... Args>
auto
exception_wrapper(Func func, const char* aspect_name, Args... args) -> std::optional<decltype(func(args...))>
{
    try {
        return func(args...);
    } catch (const std::exception& e) {
        iast_taint_log_error(std::string(aspect_name) + ": " + e.what());
    } catch (...) {
        iast_taint_log_error(std::string(aspect_name) + ": Unknown error");
    }
    return std::nullopt;
}

The user of this macro could define a parameter (like nullptr) or a "get_results()" function as a lambda, like:

    auto get_result = [&]() -> PyObject* {
        try {
            PyObject* res = do_modulo(candidate_text, candidate_tuple);
            if (res == nullptr) {
                return py_candidate_text.attr("__mod__")(py_candidate_tuple).ptr();
            }
            return res;
        } catch (py::error_already_set& e) {
            e.restore();
            return nullptr;
        }
    };

Please note that you have to handle the error_already_set exception in the lambda, as it's not caught by the macro.

Example calling:
    TRY_CATCH_ASPECT("foo_aspect", return result_o, , {  // no cleanup code here, but the comma is still needed
        // code
    });
*/

// Discards every Python exception raised in the block, KeyboardInterrupt and SystemExit included:
// the call sites return different types, so there is no uniform way to signal failure instead.
#define TRY_CATCH_ASPECT(NAME, RETURNRESULT, CLEANUP, ...)                                                             \
    try {                                                                                                              \
        __VA_ARGS__;                                                                                                   \
    } catch (py::error_already_set & e) {                                                                              \
        /* Not restored: RETURNRESULT yields a valid result, and a result plus a pending error is */                   \
        /* "SystemError: returned a result with an error set". The ctor already fetched it. */                         \
        iast_taint_log_error(NAME ". " + std::string(e.what()));                                                       \
        CLEANUP;                                                                                                       \
        RETURNRESULT;                                                                                                  \
    } catch (const std::exception& e) {                                                                                \
        const std::string error_message = NAME ". " + std::string(e.what());                                           \
        iast_taint_log_error(error_message);                                                                           \
        CLEANUP;                                                                                                       \
        RETURNRESULT;                                                                                                  \
    } catch (...) {                                                                                                    \
        const std::string error_message = "Unknown IAST propagation error in " NAME ". ";                              \
        iast_taint_log_error(error_message);                                                                           \
        CLEANUP;                                                                                                       \
        RETURNRESULT;                                                                                                  \
    }
