#include "aspect_modulo.h"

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

    PyObject* result_o = PyNumber_Remainder(candidate_text, candidate_tuple);
    if (result_o == nullptr) {
        return nullptr;
    }

    CHECK_IAST_INITIALIZED_OR_RETURN(result_o);

    TRY_CATCH_ASPECT("modulo_aspect", return result_o, , {
        if (result_o == Py_None) {
            return result_o;
        }

        const auto py_str_type = get_pytext_type(candidate_text);
        if (py_str_type == PyTextType::OTHER) {
            // Not a text formatting case; use the already computed result
            return result_o;
        }

        const auto tx_map = safe_get_tainted_object_map_from_list_of_pyobjects({ candidate_text, candidate_tuple });
        if (!tx_map || tx_map->empty()) {
            return result_o;
        }

        const auto py_candidate_text = py::reinterpret_borrow<py::object>(candidate_text);
        auto py_candidate_tuple = py::reinterpret_borrow<py::object>(candidate_tuple);

        const py::tuple parameters =
          py::isinstance<py::tuple>(py_candidate_tuple) ? py_candidate_tuple : py::make_tuple(py_candidate_tuple);

        auto [ranges_orig, candidate_text_ranges] = are_all_text_all_ranges(candidate_text, parameters, tx_map);

        if (ranges_orig.empty()) {
            return result_o;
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
            if (PyErr_Occurred()) {
                iast_taint_log_error("modulo_aspect. " + take_pyerr_as_string());
            }
            return result_o;
        }

        if (!is_text(applied_params.ptr())) {
            return result_o;
        }

        auto res_pyobject = api_convert_escaped_text_to_taint_text(applied_params.ptr(), ranges_orig, py_str_type);
        if (res_pyobject == nullptr) {
            if (PyErr_Occurred()) {
                iast_taint_log_error("modulo_aspect. " + take_pyerr_as_string());
            }
            return result_o;
        }
        if (res_pyobject == applied_params.ptr()) {
            if (PyErr_Occurred()) {
                iast_taint_log_error("modulo_aspect. " + take_pyerr_as_string());
            }
            Py_DECREF(res_pyobject);
            return result_o;
        }
        if (PyErr_Occurred()) {
            iast_taint_log_error("modulo_aspect. " + take_pyerr_as_string());
            Py_DECREF(res_pyobject);
            return result_o;
        }
        Py_DECREF(result_o);
        return res_pyobject;
    });
}
