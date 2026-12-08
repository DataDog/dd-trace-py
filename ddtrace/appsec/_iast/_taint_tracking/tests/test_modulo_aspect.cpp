#include "aspects/helpers.h"

#include <aspects/aspect_modulo.h>
#include <initializer/initializer.h>
#include <pybind11/eval.h>
#include <tests/test_common.hpp>

using AspectModuloCheck = PyEnvWithContext;

TEST_F(AspectModuloCheck, check_api_modulo_aspect_string_positional)
{
    // template: "hello %s", arg: "world" -> "hello world"
    PyObject* candidate_text = this->StringToPyObjectStr("hello %s");
    PyObject* param = this->StringToPyObjectStr("world");

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = param; // non-tuple; API will pack when needed

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    std::string result_string = this->PyObjectStrToString(result);
    EXPECT_EQ(result_string, "hello world");

    Py_DecRef(candidate_text);
    Py_DecRef(param);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_float_parameter)
{
    // template: "%0.2f", arg: 3.14159 -> "3.14"
    PyObject* candidate_text = this->StringToPyObjectStr("%0.2f");
    PyObject* param = PyFloat_FromDouble(3.14159);

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = param; // non-tuple

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    std::string result_string = this->PyObjectStrToString(result);
    EXPECT_EQ(result_string, "3.14");

    Py_DecRef(candidate_text);
    Py_DecRef(param);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_float_parameter_with_tainted_template)
{
    // Create a context and taint the template prefix to simulate tainted template without percent in the tainted range
    this->context_id = taint_engine_context->start_request_context();
    ASSERT_TRUE(this->context_id.has_value());
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(this->context_id.value());

    PyObject* candidate_text = this->StringToPyObjectStr("template %0.2f");
    PyObject* param = PyFloat_FromDouble(3.14159);

    // Taint the word "template" (positions 0..8)
    auto source = Source("input1", "template", OriginType::PARAMETER);
    auto range = safe_allocate_taint_range(0, 8, source, {});
    TaintRangeRefs ranges{ range };
    ASSERT_EQ(set_ranges(candidate_text, ranges, tx_map), SetRangesResult::Stored);

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = param;

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    std::string result_string = this->PyObjectStrToString(result);
    EXPECT_EQ(result_string, "template 3.14");

    Py_DecRef(candidate_text);
    Py_DecRef(param);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_string_tuple)
{
    // template: "%s-%s", args: ("a", "b") -> "a-b"
    PyObject* candidate_text = this->StringToPyObjectStr("%s-%s");
    PyObject* a = this->StringToPyObjectStr("a");
    PyObject* b = this->StringToPyObjectStr("b");

    PyObject* tuple = PyTuple_Pack(2, a, b);
    ASSERT_TRUE(tuple != nullptr);

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = tuple; // tuple as-is

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    std::string result_string = this->PyObjectStrToString(result);
    EXPECT_EQ(result_string, "a-b");

    Py_DecRef(candidate_text);
    Py_DecRef(a);
    Py_DecRef(b);
    Py_DecRef(tuple);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_string_mapping)
{
    // template: "%(name)s", args: {"name": "Alice"} -> "Alice"
    PyObject* candidate_text = this->StringToPyObjectStr("%(name)s");
    PyObject* key = this->StringToPyObjectStr("name");
    PyObject* value = this->StringToPyObjectStr("Alice");

    PyObject* dict = PyDict_New();
    ASSERT_TRUE(dict != nullptr);
    ASSERT_EQ(PyDict_SetItem(dict, key, value), 0);

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = dict; // mapping as-is

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    std::string result_string = this->PyObjectStrToString(result);
    EXPECT_EQ(result_string, "Alice");

    Py_DecRef(candidate_text);
    Py_DecRef(key);
    Py_DecRef(value);
    Py_DecRef(dict);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_bytes_positional)
{
    // template: b"%s", arg: b"abc" -> b"abc"
    PyObject* candidate_text = this->StringToPyObjectBytes("%s");
    PyObject* param = this->StringToPyObjectBytes("abc");

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = param;

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    std::string result_string = this->PyObjectBytesToString(result);
    EXPECT_EQ(result_string, "abc");

    Py_DecRef(candidate_text);
    Py_DecRef(param);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_numeric_passthrough)
{
    // Non-text operands should be passed through untouched; 7 % 3 == 1
    PyObject* lhs = PyLong_FromLong(7);
    PyObject* rhs = PyLong_FromLong(3);

    PyObject* args_array[2];
    args_array[0] = lhs;
    args_array[1] = rhs;

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(has_pyerr());

    long value = PyLong_AsLong(result);
    EXPECT_EQ(value, 1);

    Py_DecRef(lhs);
    Py_DecRef(rhs);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_invalid_format_propagates_error)
{
    PyObject* candidate_text = this->StringToPyObjectStr("%s %s");
    PyObject* only_one = this->StringToPyObjectStr("only_one");
    PyObject* tuple = PyTuple_Pack(1, only_one);
    ASSERT_TRUE(tuple != nullptr);

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = tuple;

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    EXPECT_EQ(result, nullptr);
    EXPECT_TRUE(PyErr_ExceptionMatches(PyExc_TypeError));
    PyErr_Clear();

    Py_DecRef(candidate_text);
    Py_DecRef(only_one);
    Py_DecRef(tuple);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_tainted_template_with_mapping_falls_back_cleanly)
{
    this->context_id = taint_engine_context->start_request_context();
    ASSERT_TRUE(this->context_id.has_value());
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(this->context_id.value());

    PyObject* candidate_text = this->StringToPyObjectStr("Hello %(name)s");
    auto source = Source("input1", "Hello", OriginType::PARAMETER);
    auto range = safe_allocate_taint_range(0, 5, source, {});
    TaintRangeRefs ranges{ range };
    ASSERT_EQ(set_ranges(candidate_text, ranges, tx_map), SetRangesResult::Stored);

    PyObject* key = this->StringToPyObjectStr("name");
    PyObject* value = this->StringToPyObjectStr("Alice");
    PyObject* dict = PyDict_New();
    ASSERT_TRUE(dict != nullptr);
    ASSERT_EQ(PyDict_SetItem(dict, key, value), 0);

    PyObject* args_array[2];
    args_array[0] = candidate_text;
    args_array[1] = dict;

    PyObject* result = api_modulo_aspect(nullptr, args_array, 2);
    ASSERT_NE(result, nullptr);
    EXPECT_EQ(PyErr_Occurred(), nullptr) << "fallback after do_modulo failure must not leave a pending Python error";

    std::string result_string = this->PyObjectStrToString(result);
    EXPECT_EQ(result_string, "Hello Alice");

    Py_DecRef(candidate_text);
    Py_DecRef(key);
    Py_DecRef(value);
    Py_DecRef(dict);
    Py_DecRef(result);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_wrong_arity_sets_value_error)
{
    PyObject* candidate_text = this->StringToPyObjectStr("%s");
    PyObject* args_array[1] = { candidate_text };

    PyObject* result = api_modulo_aspect(nullptr, args_array, 1);
    EXPECT_EQ(result, nullptr);
    EXPECT_TRUE(PyErr_ExceptionMatches(PyExc_ValueError));
    PyErr_Clear();

    Py_DecRef(candidate_text);
}

TEST_F(AspectModuloCheck, check_api_convert_escaped_text_to_taint_text_uninitialized_preserves_refcount)
{
    py::str input("hello_modulo_refcount");
    const Py_ssize_t refcnt_before = Py_REFCNT(input.ptr());

    auto source = Source("input1", "hello", OriginType::PARAMETER);
    auto range = safe_allocate_taint_range(0, 5, source, {});
    TaintRangeRefs ranges{ range };

    auto saved_initializer = std::move(initializer);
    auto saved_context = std::move(taint_engine_context);
    struct RestoreGuard
    {
        std::unique_ptr<Initializer>& saved_init;
        std::unique_ptr<TaintEngineContext>& saved_ctx;
        ~RestoreGuard()
        {
            initializer = std::move(saved_init);
            taint_engine_context = std::move(saved_ctx);
        }
    } guard{ saved_initializer, saved_context };

    {
        py::object res = api_convert_escaped_text_to_taint_text(input, ranges, PyTextType::UNICODE);
        EXPECT_TRUE(res.is(input));
        EXPECT_EQ(Py_REFCNT(input.ptr()), refcnt_before + 1);
    }
    EXPECT_EQ(Py_REFCNT(input.ptr()), refcnt_before);
}

TEST_F(AspectModuloCheck, check_api_convert_escaped_text_to_taint_text_empty_ranges_preserves_refcount)
{
    py::str input("hello_modulo_refcount");
    const Py_ssize_t refcnt_before = Py_REFCNT(input.ptr());

    {
        py::object res = api_convert_escaped_text_to_taint_text(input, TaintRangeRefs{}, PyTextType::UNICODE);
        EXPECT_TRUE(res.is(input));
        EXPECT_EQ(Py_REFCNT(input.ptr()), refcnt_before + 1);
    }
    EXPECT_EQ(Py_REFCNT(input.ptr()), refcnt_before);
}

TEST_F(AspectModuloCheck, check_api_convert_escaped_text_to_taint_text_missing_map_preserves_refcount)
{
    py::str input("hello_modulo_refcount");
    const Py_ssize_t refcnt_before = Py_REFCNT(input.ptr());

    ASSERT_TRUE(this->context_id.has_value());
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(this->context_id.value());
    auto source = Source("input1", "hello", OriginType::PARAMETER);
    auto range = safe_allocate_taint_range(0, 5, source, {});
    TaintRangeRefs ranges{ range };
    ASSERT_EQ(set_ranges(input.ptr(), ranges, tx_map), SetRangesResult::Stored);

    // Finish the request context so get_tainted_object_map_from_ranges returns null (inner-template fallback).
    taint_engine_context->finish_request_context(this->context_id.value());
    this->context_id.reset();

    {
        py::object res = api_convert_escaped_text_to_taint_text(input, ranges, PyTextType::UNICODE);
        EXPECT_TRUE(res.is(input));
        EXPECT_EQ(Py_REFCNT(input.ptr()), refcnt_before + 1);
    }
    EXPECT_EQ(Py_REFCNT(input.ptr()), refcnt_before);
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_fallback_when_uninitialized_mid_format)
{
    ASSERT_TRUE(this->context_id.has_value());
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(this->context_id.value());

    py::str candidate_text("Hello %s");
    auto source = Source("input1", "Hello", OriginType::PARAMETER);
    auto range = safe_allocate_taint_range(0, 5, source, {});
    TaintRangeRefs ranges{ range };
    ASSERT_EQ(set_ranges(candidate_text.ptr(), ranges, tx_map), SetRangesResult::Stored);

    std::unique_ptr<Initializer> saved_initializer;
    std::unique_ptr<TaintEngineContext> saved_context;
    struct RestoreGuard
    {
        std::unique_ptr<Initializer>& saved_init;
        std::unique_ptr<TaintEngineContext>& saved_ctx;
        ~RestoreGuard()
        {
            if (saved_init) {
                initializer = std::move(saved_init);
            }
            if (saved_ctx) {
                taint_engine_context = std::move(saved_ctx);
            }
        }
    } guard{ saved_initializer, saved_context };

    int calls = 0;
    py::dict ns;
    ns["on_second_str"] = py::cpp_function([&]() {
        if (++calls == 2) {
            saved_initializer = std::move(initializer);
            saved_context = std::move(taint_engine_context);
        }
    });
    py::exec(R"(
class ResetOnSecondStr:
    def __str__(self):
        on_second_str()
        return "world"
obj = ResetOnSecondStr()
)",
             ns);
    py::object param = ns["obj"];

    PyObject* args_array[2] = { candidate_text.ptr(), param.ptr() };
    py::object result = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args_array, 2));
    ASSERT_TRUE(static_cast<bool>(result));
    EXPECT_EQ(PyErr_Occurred(), nullptr);
    EXPECT_EQ(calls, 2);
    EXPECT_EQ(this->PyObjectStrToString(result.ptr()), "Hello world");
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_fallback_when_context_finished_mid_format)
{
    ASSERT_TRUE(this->context_id.has_value());
    const auto ctx_id = this->context_id.value();
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(ctx_id);

    py::str candidate_text("Hello %s");
    auto source = Source("input1", "Hello", OriginType::PARAMETER);
    auto range = safe_allocate_taint_range(0, 5, source, {});
    TaintRangeRefs ranges{ range };
    ASSERT_EQ(set_ranges(candidate_text.ptr(), ranges, tx_map), SetRangesResult::Stored);

    int calls = 0;
    py::dict ns;
    ns["on_second_str"] = py::cpp_function([&]() {
        if (++calls == 2) {
            taint_engine_context->finish_request_context(ctx_id);
            this->context_id.reset();
        }
    });
    py::exec(R"(
class FinishCtxOnSecondStr:
    def __str__(self):
        on_second_str()
        return "world"
obj = FinishCtxOnSecondStr()
)",
             ns);
    py::object param = ns["obj"];

    PyObject* args_array[2] = { candidate_text.ptr(), param.ptr() };
    py::object result = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args_array, 2));
    ASSERT_TRUE(static_cast<bool>(result));
    EXPECT_EQ(PyErr_Occurred(), nullptr);
    EXPECT_EQ(calls, 2);
    EXPECT_EQ(this->PyObjectStrToString(result.ptr()), "Hello world");
}
