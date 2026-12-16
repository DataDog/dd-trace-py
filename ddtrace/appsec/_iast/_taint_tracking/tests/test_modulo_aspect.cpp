#include "aspects/helpers.h"

#include <aspects/aspect_modulo.h>
#include <initializer/initializer.h>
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
    py::str candidate_text("%s %s");
    py::tuple tuple = py::make_tuple("only_one");
    PyObject* args_array[2] = { candidate_text.ptr(), tuple.ptr() };

    EXPECT_EQ(api_modulo_aspect(nullptr, args_array, 2), nullptr);
    EXPECT_TRUE(PyErr_ExceptionMatches(PyExc_TypeError));
    PyErr_Clear();
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_tainted_template_with_mapping_falls_back_cleanly)
{
    ASSERT_TRUE(this->context_id.has_value());
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(this->context_id.value());

    py::str candidate_text("Hello %(name)s");
    auto range = safe_allocate_taint_range(0, 5, Source("input1", "Hello", OriginType::PARAMETER), {});
    ASSERT_EQ(set_ranges(candidate_text.ptr(), TaintRangeRefs{ range }, tx_map), SetRangesResult::Stored);

    py::dict dict;
    dict["name"] = "Alice";
    PyObject* args_array[2] = { candidate_text.ptr(), dict.ptr() };

    py::object result = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args_array, 2));
    ASSERT_TRUE(static_cast<bool>(result));
    EXPECT_EQ(PyErr_Occurred(), nullptr);
    EXPECT_EQ(this->PyObjectStrToString(result.ptr()), "Hello Alice");
}

TEST_F(AspectModuloCheck, check_api_modulo_aspect_wrong_arity_sets_value_error)
{
    py::str candidate_text("%s");
    PyObject* args_array[1] = { candidate_text.ptr() };

    EXPECT_EQ(api_modulo_aspect(nullptr, args_array, 1), nullptr);
    EXPECT_TRUE(PyErr_ExceptionMatches(PyExc_ValueError));
    PyErr_Clear();
}

TEST_F(AspectModuloCheck, check_api_convert_escaped_text_to_taint_text_fallback_preserves_refcount)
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

TEST_F(AspectModuloCheck, check_api_modulo_aspect_subclass_custom_remainder)
{
    ASSERT_TRUE(this->context_id.has_value());
    auto tx_map = safe_get_tainted_object_map_by_ctx_id(this->context_id.value());
    py::dict ns;
    ns["__builtins__"] = py::module_::import("builtins");
    py::exec("def _rmod(left): return 'static:' + str(left)\n"
             "class MarkupLike(str):\n"
             "    def __mod__(self, a): return MarkupLike(super().__mod__(a.replace('<', '&lt;')))\n"
             "class RightMod(str):\n"
             "    def __rmod__(self, left): return RightMod(f'rmod:{left}:{self}')\n"
             "class RightModOverride(RightMod):\n"
             "    def __rmod__(self, left): return RightModOverride(f'override:{left}:{self}')\n"
             "class FreshRmodMeta(type):\n"
             "    def __getattribute__(cls, name):\n"
             "        if name == '__rmod__': return lambda *a: None\n"
             "        return super().__getattribute__(name)\n"
             "class MetaChild(RightMod, metaclass=FreshRmodMeta): pass\n"
             "class PlainSub(str): pass\n"
             "class StaticL(str):\n"
             "    __rmod__ = staticmethod(_rmod)\n"
             "class StaticR(StaticL):\n"
             "    __rmod__ = staticmethod(_rmod)\n"
             "class ClassMethodL(str):\n"
             "    @classmethod\n"
             "    def __rmod__(cls, left): return f'cm:{cls.__name__}:{left}'\n"
             "class ClassMethodR(ClassMethodL): pass\n",
             ns);
    py::str param("<x>");
    auto range = safe_allocate_taint_range(0, 3, Source("q", "<x>", OriginType::PARAMETER), {});
    ASSERT_EQ(set_ranges(param.ptr(), TaintRangeRefs{ range }, tx_map), SetRangesResult::Stored);

    py::object markup_tpl = ns["MarkupLike"]("<b>%s</b>");
    PyObject* args1[2] = { markup_tpl.ptr(), param.ptr() };
    py::object res1 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args1, 2));
    ASSERT_TRUE(static_cast<bool>(res1));
    EXPECT_TRUE(py::isinstance(res1, ns["MarkupLike"]));
    EXPECT_EQ(this->PyObjectStrToString(res1.ptr()), "<b>&lt;x></b>");

    py::object plain_tpl = ns["PlainSub"]("hi %s");
    PyObject* args2[2] = { plain_tpl.ptr(), param.ptr() };
    py::object res2 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args2, 2));
    ASSERT_TRUE(static_cast<bool>(res2));
    EXPECT_EQ(get_ranges(res2.ptr(), tx_map).first.size(), 1U);

    py::object static_r = ns["StaticR"]("<x>");
    ASSERT_EQ(set_ranges(static_r.ptr(), TaintRangeRefs{ range }, tx_map), SetRangesResult::Stored);
    py::object static_l = ns["StaticL"]("hi %s");
    PyObject* args3[2] = { static_l.ptr(), static_r.ptr() };
    py::object res3 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args3, 2));
    ASSERT_TRUE(static_cast<bool>(res3));
    EXPECT_EQ(this->PyObjectStrToString(res3.ptr()), "hi <x>");
    EXPECT_EQ(get_ranges(res3.ptr(), tx_map).first.size(), 1U);

    py::object cm_r = ns["ClassMethodR"]("<x>");
    ASSERT_EQ(set_ranges(cm_r.ptr(), TaintRangeRefs{ range }, tx_map), SetRangesResult::Stored);
    py::object cm_l = ns["ClassMethodL"]("hi %s");
    PyObject* args4[2] = { cm_l.ptr(), cm_r.ptr() };
    py::object res4 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args4, 2));
    ASSERT_TRUE(static_cast<bool>(res4));
    EXPECT_EQ(this->PyObjectStrToString(res4.ptr()), "cm:ClassMethodR:hi %s");

    py::str tainted_tpl("hi %s");
    auto tpl_range = safe_allocate_taint_range(0, 5, Source("q", "hi %s", OriginType::PARAMETER), {});
    ASSERT_EQ(set_ranges(tainted_tpl.ptr(), TaintRangeRefs{ tpl_range }, tx_map), SetRangesResult::Stored);
    py::object right_mod = ns["RightMod"]("y");
    PyObject* args5[2] = { tainted_tpl.ptr(), right_mod.ptr() };
    py::object res5 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args5, 2));
    ASSERT_TRUE(static_cast<bool>(res5));
    EXPECT_TRUE(py::isinstance(res5, ns["RightMod"]));
    EXPECT_EQ(this->PyObjectStrToString(res5.ptr()), "rmod:hi %s:y");

    py::object right_l = ns["RightMod"]("hi %s");
    py::object right_override = ns["RightModOverride"]("<x>");
    ASSERT_EQ(set_ranges(right_override.ptr(), TaintRangeRefs{ range }, tx_map), SetRangesResult::Stored);
    PyObject* args6[2] = { right_l.ptr(), right_override.ptr() };
    py::object res6 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args6, 2));
    ASSERT_TRUE(static_cast<bool>(res6));
    EXPECT_TRUE(py::isinstance(res6, ns["RightModOverride"]));
    EXPECT_EQ(this->PyObjectStrToString(res6.ptr()), "override:hi %s:<x>");

    py::object meta_child = ns["MetaChild"]("<x>");
    ASSERT_EQ(set_ranges(meta_child.ptr(), TaintRangeRefs{ range }, tx_map), SetRangesResult::Stored);
    PyObject* args7[2] = { right_l.ptr(), meta_child.ptr() };
    py::object res7 = py::reinterpret_steal<py::object>(api_modulo_aspect(nullptr, args7, 2));
    ASSERT_TRUE(static_cast<bool>(res7));
    EXPECT_TRUE(py::isinstance(res7, ns["RightMod"]));
    EXPECT_EQ(this->PyObjectStrToString(res7.ptr()), "rmod:hi %s:<x>");
}
