use pyo3::prelude::*;

fn is_main_thread() -> bool {
    extern "C" {
        fn _PyOS_IsMainThread() -> std::os::raw::c_int;
    }
    // CPython's own thread/interpreter check also follows the surviving fork thread.
    unsafe { _PyOS_IsMainThread() != 0 }
}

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
    // Only the main interpreter's main thread cannot outlive finalization.
    // A timed join does not give background callers that lifetime guarantee.
    if is_finalizing() || !is_main_thread() {
        return shutdown();
    }
    py.detach(shutdown)
}
