use pyo3::Python;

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

/// Release the GIL while running a blocking native operation, unless the
/// interpreter is already finalizing.
///
/// - When `is_finalizing()` is already true on entry (for example in a
///   `__del__` finalizer during `Py_FinalizeEx`), no other Python thread can
///   acquire the GIL anyway, so we run inline without calling
///   `PyEval_SaveThread`/`PyEval_RestoreThread` and without risking parking
///   the finalizing thread itself.
/// - Otherwise we release the GIL with `py.detach`. If another thread begins
///   interpreter finalization while we are detached, re-acquiring the GIL on
///   CPython <= 3.13.7 would invoke `pthread_exit()` (`abi::__forced_unwind`),
///   which cannot unwind through Rust frames and aborts the process. Parking
///   before returning mirrors CPython 3.13.8+'s `PyThread_hang_thread` cleanly.
///   A narrow TOCTTOU window remains between the check and `PyEval_RestoreThread`.
pub(crate) fn detach_unless_finalizing<T, F>(py: Python<'_>, f: F) -> T
where
    T: Send,
    F: FnOnce() -> T + Send,
{
    if is_finalizing() {
        return f();
    }
    py.detach(move || {
        struct FinalizingParkGuard;
        impl Drop for FinalizingParkGuard {
            fn drop(&mut self) {
                if is_finalizing() {
                    loop {
                        std::thread::park();
                    }
                }
            }
        }
        let _guard = FinalizingParkGuard;
        f()
    })
}
