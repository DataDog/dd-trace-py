#include "aspect_modulo.h"

static py::object
resolve_class_independent_attr(PyTypeObject* type, PyObject* name)
{
    // Match CPython's type_getattro only when resolution is guaranteed to be
    // class-independent and free of user-defined lookups or descriptor __get__ calls.
    PyTypeObject* metatype = Py_TYPE(type);
    if (metatype != &PyType_Type &&
        (metatype->tp_getattro != PyType_Type.tp_getattro || _PyType_Lookup(metatype, name) != nullptr)) {
        return {};
    }
    PyObject* attr = _PyType_Lookup(type, name);
    if (attr == nullptr) {
        return {};
    }
    PyTypeObject* attr_type = Py_TYPE(attr);
    if (attr_type->tp_descr_get == nullptr || attr_type == &PyFunction_Type || attr_type == &PyWrapperDescr_Type ||
        attr_type == &PyMethodDescr_Type) {
        return py::reinterpret_borrow<py::object>(attr);
    }
    if (attr_type == &PyStaticMethod_Type) {
        PyObject* unwrapped = attr_type->tp_descr_get(attr, nullptr, reinterpret_cast<PyObject*>(type));
        if (unwrapped == nullptr) {
            PyErr_Clear();
            return {};
        }
        return py::reinterpret_steal<py::object>(unwrapped);
    }
    // Conservatively reject class-dependent descriptors (such as classmethod or custom
    // descriptors) whose bound result can differ between subtype and base.
    return {};
}

static py::object
intern_dunder_name(const char* dunder_name)
{
    py::object name = py::reinterpret_steal<py::object>(PyUnicode_InternFromString(dunder_name));
    if (!name) {
        PyErr_Clear();
        return {};
    }
    return name;
}

static bool
uses_builtin_dunder(PyTypeObject* type, PyTypeObject* builtin_type, PyObject* name)
{
    PyObject* found = _PyType_Lookup(type, name);
    return found != nullptr && found == _PyType_Lookup(builtin_type, name);
}

static bool
inherits_dunder_unchanged(PyTypeObject* type, PyTypeObject* base, PyObject* name)
{
    py::object resolved = resolve_class_independent_attr(type, name);
    if (resolved.ptr() == nullptr) {
        return false;
    }
    py::object base_resolved = resolve_class_independent_attr(base, name);
    return base_resolved.ptr() != nullptr && resolved.ptr() == base_resolved.ptr();
}

static bool
uses_builtin_text_remainder(PyObject* left, PyObject* right, const PyTextType py_str_type)
{
    PyTypeObject* builtin_type = nullptr;
    switch (py_str_type) {
        case PyTextType::UNICODE:
            builtin_type = &PyUnicode_Type;
            break;
        case PyTextType::BYTES:
            builtin_type = &PyBytes_Type;
            break;
        case PyTextType::BYTEARRAY:
            builtin_type = &PyByteArray_Type;
            break;
        default:
            return false;
    }
    const binaryfunc builtin_slot = builtin_type->tp_as_number->nb_remainder;

    // nb_remainder is shared between __mod__ and __rmod__ on subclasses; only bail out when
    // the method relevant to each operand position is actually overridden.
    PyTypeObject* left_type = Py_TYPE(left);
    const binaryfunc left_slot = left_type->tp_as_number != nullptr ? left_type->tp_as_number->nb_remainder : nullptr;
    if (left_slot == nullptr) {
        return false;
    }
    if (left_slot != builtin_slot) {
        py::object mod_name = intern_dunder_name("__mod__");
        if (!mod_name || !uses_builtin_dunder(left_type, builtin_type, mod_name.ptr())) {
            return false;
        }
    }

    PyTypeObject* right_type = Py_TYPE(right);
    if (right_type != left_type && PyType_IsSubtype(right_type, left_type)) {
        const binaryfunc right_slot =
          right_type->tp_as_number != nullptr ? right_type->tp_as_number->nb_remainder : nullptr;
        if (right_slot == nullptr) {
            return false;
        }
        if (right_slot != builtin_slot) {
            py::object rmod_name = intern_dunder_name("__rmod__");
            if (!rmod_name) {
                return false;
            }
            // Mirrors CPython's method_is_overloaded: when both share the same slot, a subtype
            // inheriting left_type's __rmod__ unchanged is not dispatched reflected-first.
            if (!uses_builtin_dunder(right_type, builtin_type, rmod_name.ptr()) &&
                (right_slot != left_slot || !inherits_dunder_unchanged(right_type, left_type, rmod_name.ptr()))) {
                return false;
            }
        }
    }

    return true;
}

static PyObject*
do_modulo(PyObject* text, PyObject* insert_tuple_or_obj)
{
    // Early return: if left operand is not text-like, preserve native % behavior.
    // Do NOT coerce the right operand to a tuple; arithmetic expects the raw operand.

    // Keep borrowed parameters non-owning and retain only a tuple created here.
    py::handle params(insert_tuple_or_obj);
    py::object owned_params;
    if (!PyTuple_Check(insert_tuple_or_obj) && !PyMapping_Check(insert_tuple_or_obj)) {
        owned_params = py::reinterpret_steal<py::object>(PyTuple_Pack(1, insert_tuple_or_obj));
        if (!owned_params) {
            return nullptr;
        }
        params = owned_params;
    }

    PyObject* result = nullptr;
    if (PyUnicode_Check(text)) {
        result = PyUnicode_Format(text, params.ptr());
    } else if (PyBytes_Check(text) || PyByteArray_Check(text)) {
        // Use generic numeric remainder which maps to % operator without creating a method name
        result = PyNumber_Remainder(text, params.ptr());
    } else {
        // Fallback: try generic % operator; if unsupported, Python will raise
        result = PyNumber_Remainder(text, params.ptr());
    }

    // result is a new reference from PyUnicode_Format/PyNumber_Remainder; return as-is
    return result;
}

PyObject*
api_modulo_aspect(PyObject* self, PyObject* const* args, const Py_ssize_t nargs)
{
    if (nargs != 2) {
        py::set_error(PyExc_ValueError, MSG_ERROR_N_PARAMS);
        return nullptr;
    }
    PyObject* candidate_text = args[0];
    PyObject* candidate_tuple = args[1];

    py::object result_o = py::reinterpret_steal<py::object>(PyNumber_Remainder(candidate_text, candidate_tuple));
    if (!result_o) {
        return nullptr;
    }

    CHECK_IAST_INITIALIZED_OR_RETURN(result_o.release().ptr());

    auto log_and_clear_pyerr = []() {
        if (PyErr_Occurred()) {
            iast_taint_log_error("modulo_aspect. " + take_pyerr_as_string());
        }
    };

    TRY_CATCH_ASPECT("modulo_aspect", return result_o.release().ptr(), , {
        if (result_o.is_none()) {
            return result_o.release().ptr();
        }

        const auto py_str_type = get_pytext_type(candidate_text);
        if (py_str_type == PyTextType::OTHER) {
            // Not a text formatting case; use the already computed result
            return result_o.release().ptr();
        }

        const auto tx_map = safe_get_tainted_object_map_from_list_of_pyobjects({ candidate_text, candidate_tuple });
        if (!tx_map || tx_map->empty()) {
            return result_o.release().ptr();
        }

        if (!uses_builtin_text_remainder(candidate_text, candidate_tuple, py_str_type)) {
            // A subclass overrode % (__mod__ or __rmod__); return the native result untouched
            // instead of re-formatting with plain str/bytes/bytearray formatting.
            return result_o.release().ptr();
        }

        const auto py_candidate_text = py::reinterpret_borrow<py::object>(candidate_text);
        auto py_candidate_tuple = py::reinterpret_borrow<py::object>(candidate_tuple);

        const py::tuple parameters =
          py::isinstance<py::tuple>(py_candidate_tuple) ? py_candidate_tuple : py::make_tuple(py_candidate_tuple);

        auto [ranges_orig, candidate_text_ranges] = are_all_text_all_ranges(candidate_text, parameters, tx_map);

        if (ranges_orig.empty()) {
            return result_o.release().ptr();
        }

        auto std_candidate_text = py_candidate_text.cast<string>();
        auto fmttext = as_formatted_evidence(std_candidate_text, candidate_text_ranges, TagMappingMode::Mapper);
        py::list list_formatted_parameters;

        for (const py::handle& param_handle : parameters) {
            if (is_text(param_handle.ptr())) {
                auto [ranges, ranges_error] = get_ranges(param_handle.ptr(), tx_map);
                string n_parameter =
                  as_formatted_evidence(AnyTextObjectToString(param_handle), ranges, TagMappingMode::Mapper, nullopt);
                list_formatted_parameters.append(StringToPyObject(n_parameter, py_str_type));
            } else {
                list_formatted_parameters.append(param_handle);
            }
        }
        py::tuple formatted_parameters(list_formatted_parameters);

        py::object formatted_text_obj = StringToPyObject(fmttext, py_str_type);
        py::object applied_params =
          py::reinterpret_steal<py::object>(do_modulo(formatted_text_obj.ptr(), formatted_parameters.ptr()));
        if (!applied_params) {
            log_and_clear_pyerr();
            return result_o.release().ptr();
        }

        py::object res_pyobject = api_convert_escaped_text_to_taint_text(applied_params, ranges_orig, py_str_type);
        // Fall back to result_o if conversion returned applied_params unchanged (for example,
        // if the request context was cleared or IAST was reset while formatting ran) so raw
        // escape markers are never returned to the caller.
        if (!res_pyobject || res_pyobject.is(applied_params) || PyErr_Occurred()) {
            log_and_clear_pyerr();
            return result_o.release().ptr();
        }
        return res_pyobject.release().ptr();
    });
}
