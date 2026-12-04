use pyo3::ffi;
use pyo3::prelude::*;
use std::sync::OnceLock;

// PyContextVar_New/_Get/_Set are absent from pyo3-ffi's limited-API bindings (Py_LIMITED_API),
// which can be enabled via PYO3_USE_ABI3_FORWARD_COMPATIBILITY.
// Declare the CPython C-API entry points locally so this module builds either way.
// Context variables were introduced in Python 3.7, so these symbols exist on every supported CPython.
unsafe extern "C" {
    fn PyContextVar_New(
        name: *const std::os::raw::c_char,
        def: *mut ffi::PyObject,
    ) -> *mut ffi::PyObject;
    fn PyContextVar_Get(
        var: *mut ffi::PyObject,
        default_value: *mut ffi::PyObject,
        value: *mut *mut ffi::PyObject,
    ) -> std::os::raw::c_int;
    fn PyContextVar_Set(var: *mut ffi::PyObject, value: *mut ffi::PyObject) -> *mut ffi::PyObject;
    fn PyContextVar_Reset(
        var: *mut ffi::PyObject,
        token: *mut ffi::PyObject,
    ) -> std::os::raw::c_int;
}

static VARIABLES: [OnceLock<Py<PyAny>>; 3] = [const { OnceLock::new() }; 3];

#[pyclass(
    eq,
    hash,
    frozen,
    from_py_object,
    module = "ddtrace.internal.native._native"
)]
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
pub enum ContextVarKey {
    #[pyo3(name = "APM")]
    Apm,
    #[pyo3(name = "CI_VISIBILITY")]
    CiVisibility,
    #[pyo3(name = "LLMOBS")]
    LlmObs,
}

fn variable(py: Python<'_>, key: ContextVarKey) -> PyResult<&Bound<'_, PyAny>> {
    let (index, name) = match key {
        ContextVarKey::Apm => (0, c"datadog_contextvar"),
        ContextVarKey::CiVisibility => (1, c"datadog_civisibility_contextvar"),
        ContextVarKey::LlmObs => (2, c"datadog_llmobs_contextvar"),
    };
    let slot = &VARIABLES[index];
    if let Some(var) = slot.get() {
        return Ok(var.bind(py));
    }
    // SAFETY: the name and default remain live while CPython takes its own references.
    let var = unsafe {
        Bound::from_owned_ptr_or_err(py, PyContextVar_New(name.as_ptr(), py.None().as_ptr()))?
    };
    let _ = slot.set(var.unbind());
    Ok(slot.get().unwrap().bind(py))
}

#[pyfunction(name = "_get_execution_value")]
#[pyo3(signature = (key, default=None))]
pub fn get_execution_value(
    py: Python<'_>,
    key: ContextVarKey,
    default: Option<Py<PyAny>>,
) -> PyResult<Py<PyAny>> {
    let mut value = std::ptr::null_mut();
    let fallback = default.as_ref().map_or(std::ptr::null_mut(), Py::as_ptr);
    // SAFETY: variable has a default; a successful get returns an owned reference.
    if unsafe { PyContextVar_Get(variable(py, key)?.as_ptr(), fallback, &mut value) } < 0 {
        return Err(PyErr::fetch(py));
    }
    Ok(unsafe { Bound::<PyAny>::from_owned_ptr_or_err(py, value)? }.unbind())
}

#[pyfunction(name = "_set_execution_value")]
pub fn set_execution_value<'py>(
    py: Python<'py>,
    key: ContextVarKey,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    safe_contextvar_set_token(py, variable(py, key)?, value)
}

#[pyfunction(name = "_reset_execution_value")]
pub fn reset_execution_value(
    py: Python<'_>,
    key: ContextVarKey,
    token: &Bound<'_, PyAny>,
) -> PyResult<()> {
    safe_contextvar_reset(py, variable(py, key)?, token)
}

/// Set a `ContextVar`, protecting against a CPython crash on affected versions.
///
/// `PyContextVar_Set` is not atomic before CPython 3.12: an allocation during
/// the HAMT rebuild can trigger a cyclic GC pass that frees a node still in use,
/// crashing with SEGV_MAPERR. On affected versions we route the set through a
/// native helper that secures the context's storage during the call.
/// CPython 3.12+ is unaffected, so use the plain (and faster) set there.
///
/// This extension is built per-Python-version (no `abi3`), so the CPython
/// version is known at compile time -- gate on `Py_3_12` instead of checking
/// `py.version_info()` on every call.
pub fn safe_contextvar_set_token<'py>(
    _py: Python<'py>,
    var: &Bound<'py, PyAny>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    // Pin the storage graph while an older interpreter rebuilds its HAMT.
    #[cfg(not(Py_3_12))]
    let _snapshot =
        unsafe { Bound::<PyAny>::from_owned_ptr_or_err(_py, ffi::PyContext_CopyCurrent())? };
    // SAFETY: both objects are live borrowed references and the GIL remains held.
    unsafe { Bound::from_owned_ptr_or_err(_py, PyContextVar_Set(var.as_ptr(), value.as_ptr())) }
}

#[pyfunction]
pub fn safe_contextvar_set(
    py: Python<'_>,
    var: &Bound<'_, PyAny>,
    value: &Bound<'_, PyAny>,
) -> PyResult<()> {
    safe_contextvar_set_token(py, var, value)?;
    Ok(())
}

pub fn safe_contextvar_reset(
    _py: Python<'_>,
    var: &Bound<'_, PyAny>,
    token: &Bound<'_, PyAny>,
) -> PyResult<()> {
    // Reset also replaces storage; retain the same older-interpreter guard.
    #[cfg(not(Py_3_12))]
    let _snapshot =
        unsafe { Bound::<PyAny>::from_owned_ptr_or_err(_py, ffi::PyContext_CopyCurrent())? };
    // SAFETY: both references are live and the GIL remains held throughout reset.
    if unsafe { PyContextVar_Reset(var.as_ptr(), token.as_ptr()) } < 0 {
        return Err(PyErr::take(_py)
            .unwrap_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("Context reset failed")));
    }
    Ok(())
}

pub fn register_contextvar(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ContextVarKey>()?;
    m.add_function(wrap_pyfunction!(safe_contextvar_set, m)?)?;
    m.add_function(wrap_pyfunction!(get_execution_value, m)?)?;
    m.add_function(wrap_pyfunction!(set_execution_value, m)?)?;
    m.add_function(wrap_pyfunction!(reset_execution_value, m)?)?;
    Ok(())
}
