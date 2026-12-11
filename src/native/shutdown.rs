use pyo3::prelude::*;
use std::panic::{catch_unwind, resume_unwind, AssertUnwindSafe};

#[cfg(Py_3_13)]
fn is_finalizing() -> bool {
    unsafe { pyo3::ffi::Py_IsFinalizing() != 0 }
}

#[cfg(not(Py_3_13))]
fn is_finalizing() -> bool {
    extern "C" {
        fn _Py_IsFinalizing() -> std::os::raw::c_int;
    }
    unsafe { _Py_IsFinalizing() != 0 }
}

pub(crate) fn detach_for_shutdown<T: Send>(
    py: Python<'_>,
    shutdown: impl FnOnce() -> T + Send,
) -> T {
    // A call made by the finalizing thread must retain its thread state.
    if is_finalizing() {
        return shutdown();
    }
    py.detach(move || {
        let result = catch_unwind(AssertUnwindSafe(shutdown));
        // A daemon thread must not restore its thread state after finalization starts:
        // older CPython versions unwind through Rust, and newer versions hang.
        if is_finalizing() {
            loop {
                std::thread::park();
            }
        }
        match result {
            Ok(value) => value,
            Err(panic) => resume_unwind(panic),
        }
    })
}
