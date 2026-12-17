//! Helpers for the boundary between Python and native code.

use pyo3::exceptions::PyRuntimeError;
use pyo3::{PyErr, Python};

/// A panic caught at the boundary, as a RuntimeError.
pub(crate) fn panic_error(payload: Box<dyn std::any::Any + Send>, what: &str) -> PyErr {
    let reason = payload
        .downcast_ref::<&str>()
        .map(|s| s.to_string())
        .or_else(|| payload.downcast_ref::<String>().cloned())
        .unwrap_or_default();
    PyRuntimeError::new_err(format!("{what} failed: {reason}"))
}

/// Whether the interpreter is finalizing. Reads an atomic flag, so it is safe
/// to call without the GIL.
#[cfg(Py_3_13)]
pub(crate) fn is_finalizing() -> bool {
    // SAFETY: no arguments, no GIL needed.
    unsafe { pyo3::ffi::Py_IsFinalizing() != 0 }
}

#[cfg(not(Py_3_13))]
pub(crate) fn is_finalizing() -> bool {
    extern "C" {
        // Exported by CPython up to 3.12; Py_IsFinalizing replaced it in 3.13.
        fn _Py_IsFinalizing() -> std::os::raw::c_int;
    }
    // SAFETY: no arguments, no GIL needed.
    unsafe { _Py_IsFinalizing() != 0 }
}

/// Run `f` without the GIL. A thread that finishes once finalization has
/// started never takes it back: re-acquiring it would kill the thread with
/// pthread_exit (CPython <= 3.13.7), which cannot unwind through Rust frames,
/// or hang it (later versions).
pub(crate) fn detach_unless_finalizing<T, F>(py: Python<'_>, f: F) -> T
where
    F: Send + FnOnce() -> T,
    T: Send,
{
    if is_finalizing() {
        return f();
    }
    py.detach(move || {
        let result = f();
        if is_finalizing() {
            loop {
                std::thread::park();
            }
        }
        result
    })
}
