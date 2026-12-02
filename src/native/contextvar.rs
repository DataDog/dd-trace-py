use pyo3::ffi;
use pyo3::prelude::*;
use std::ffi::CString;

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

/// Create a new `contextvars.ContextVar` via the C API (`PyContextVar_New`)
/// with `default` as its default value. Avoids importing the `contextvars`
/// module from Rust.
pub fn contextvar_new<'py>(
    py: Python<'py>,
    name: &str,
    default: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let c_name = CString::new(name).expect("contextvar name must not contain NUL bytes");
    // SAFETY: `c_name` is a valid NUL-terminated string for the duration of the call;
    // `default.as_ptr()` is a valid borrowed reference (PyContextVar_New takes its own ref).
    unsafe { Bound::from_owned_ptr_or_err(py, PyContextVar_New(c_name.as_ptr(), default.as_ptr())) }
}

/// Read the current value of `var` via `PyContextVar_Get`.
///
/// `var` must have been created with a default (e.g. via `contextvar_new`), so this
/// never raises `LookupError` -- the default is always returned when unset.
pub fn contextvar_get<'py>(
    py: Python<'py>,
    var: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut value: *mut ffi::PyObject = std::ptr::null_mut();
    // SAFETY: `var` is a valid ContextVar object; `value` is a valid out-pointer.
    let rc = unsafe { PyContextVar_Get(var.as_ptr(), std::ptr::null_mut(), &mut value) };
    if rc < 0 {
        return Err(PyErr::take(py).unwrap_or_else(|| {
            pyo3::exceptions::PyRuntimeError::new_err("PyContextVar_Get failed")
        }));
    }
    // rc == 0 is success: `value` is a new owned reference, or NULL when the var
    // is unset and has no default. Surface NULL as Python `None` rather than
    // treating it as an error (`from_owned_ptr_or_err` would fabricate a bogus
    // exception from an empty error state).
    // SAFETY: on success `value` is either a valid new reference or NULL.
    Ok(unsafe { Bound::from_owned_ptr_or_opt(py, value) }
        .unwrap_or_else(|| py.None().into_bound(py)))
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
    m.add_function(wrap_pyfunction!(safe_contextvar_set, m)?)?;
    Ok(())
}
