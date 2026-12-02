//! 1:1 PyO3 wrappers over `libddwaf-sys` replacing the `ctypes` FFI calls in
//! `ddtrace.appsec._ddwaf.ddwaf_types`.

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyInt};
use std::ffi::{c_char, CStr};

fn checked_u32_len(bytes: &[u8]) -> PyResult<u32> {
    u32::try_from(bytes.len()).map_err(|_| PyValueError::new_err("byte length exceeds u32::MAX"))
}

//
// Version & Allocator
//

#[pyfunction]
fn ddwaf_get_version<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
    // SAFETY: libddwaf returns a static NUL-terminated version string (or NULL when
    // dynamic-system failed to load the shared library).
    let ptr = unsafe { libddwaf_sys::ddwaf_get_version() };
    if ptr.is_null() {
        return Err(PyRuntimeError::new_err("libddwaf could not be loaded"));
    }
    let version = unsafe { CStr::from_ptr(ptr) }.to_bytes();
    if version.is_empty() {
        return Err(PyRuntimeError::new_err("libddwaf could not be loaded"));
    }
    Ok(PyBytes::new(py, version))
}

#[pyfunction]
fn ddwaf_get_default_allocator() -> usize {
    // SAFETY: returns a process-wide singleton allocator pointer.
    unsafe { libddwaf_sys::ddwaf_get_default_allocator() as usize }
}

//
// Object lifecycle & setters
//

#[pyfunction]
fn ddwaf_object_destroy(py: Python<'_>, obj: usize, alloc: usize) {
    py.detach(|| {
        // SAFETY: caller passes valid `ddwaf_object` and `ddwaf_allocator` addresses.
        unsafe {
            libddwaf_sys::ddwaf_object_destroy(
                obj as *mut libddwaf_sys::ddwaf_object,
                alloc as libddwaf_sys::ddwaf_allocator,
            );
        }
    });
}

#[pyfunction]
fn ddwaf_object_set_string(obj: usize, string: &[u8], alloc: usize) -> PyResult<usize> {
    let len = checked_u32_len(string)?;
    // SAFETY: caller passes valid `ddwaf_object` and `ddwaf_allocator` addresses; libddwaf copies `string`.
    let ret = unsafe {
        libddwaf_sys::ddwaf_object_set_string(
            obj as *mut libddwaf_sys::ddwaf_object,
            string.as_ptr().cast::<c_char>(),
            len,
            alloc as libddwaf_sys::ddwaf_allocator,
        )
    };
    Ok(ret as usize)
}

#[pyfunction]
fn ddwaf_object_set_signed(obj: usize, value: &Bound<'_, PyInt>) -> PyResult<usize> {
    // Match ctypes.c_int64: wrap >64-bit Python ints modulo 2**64 into i64.
    let signed = if let Ok(v) = value.extract::<i64>() {
        v
    } else {
        let masked: u64 = value.as_any().bitand(u64::MAX)?.extract()?;
        masked as i64
    };
    // SAFETY: caller passes a valid `ddwaf_object` address.
    let ret = unsafe {
        libddwaf_sys::ddwaf_object_set_signed(obj as *mut libddwaf_sys::ddwaf_object, signed)
    };
    Ok(ret as usize)
}

#[pyfunction]
fn ddwaf_object_set_unsigned(obj: usize, value: u64) -> usize {
    // SAFETY: caller passes a valid `ddwaf_object` address.
    unsafe {
        libddwaf_sys::ddwaf_object_set_unsigned(obj as *mut libddwaf_sys::ddwaf_object, value)
            as usize
    }
}

#[pyfunction]
fn ddwaf_object_set_bool(obj: usize, value: bool) -> usize {
    // SAFETY: caller passes a valid `ddwaf_object` address.
    unsafe {
        libddwaf_sys::ddwaf_object_set_bool(obj as *mut libddwaf_sys::ddwaf_object, value) as usize
    }
}

#[pyfunction]
fn ddwaf_object_set_float(obj: usize, value: f64) -> usize {
    // SAFETY: caller passes a valid `ddwaf_object` address.
    unsafe {
        libddwaf_sys::ddwaf_object_set_float(obj as *mut libddwaf_sys::ddwaf_object, value) as usize
    }
}

#[pyfunction]
fn ddwaf_object_set_null(obj: usize) -> usize {
    // SAFETY: caller passes a valid `ddwaf_object` address.
    unsafe { libddwaf_sys::ddwaf_object_set_null(obj as *mut libddwaf_sys::ddwaf_object) as usize }
}

#[pyfunction]
fn ddwaf_object_set_array(obj: usize, capacity: u16, alloc: usize) -> usize {
    // SAFETY: caller passes valid `ddwaf_object` and `ddwaf_allocator` addresses.
    unsafe {
        libddwaf_sys::ddwaf_object_set_array(
            obj as *mut libddwaf_sys::ddwaf_object,
            capacity,
            alloc as libddwaf_sys::ddwaf_allocator,
        ) as usize
    }
}

#[pyfunction]
fn ddwaf_object_set_map(obj: usize, capacity: u16, alloc: usize) -> usize {
    // SAFETY: caller passes valid `ddwaf_object` and `ddwaf_allocator` addresses.
    unsafe {
        libddwaf_sys::ddwaf_object_set_map(
            obj as *mut libddwaf_sys::ddwaf_object,
            capacity,
            alloc as libddwaf_sys::ddwaf_allocator,
        ) as usize
    }
}

#[pyfunction]
fn ddwaf_object_insert(array: usize, alloc: usize) -> usize {
    // SAFETY: caller passes valid array `ddwaf_object` and `ddwaf_allocator` addresses.
    unsafe {
        libddwaf_sys::ddwaf_object_insert(
            array as *mut libddwaf_sys::ddwaf_object,
            alloc as libddwaf_sys::ddwaf_allocator,
        ) as usize
    }
}

#[pyfunction]
fn ddwaf_object_insert_key(map_obj: usize, key: &[u8], alloc: usize) -> PyResult<usize> {
    let len = checked_u32_len(key)?;
    // SAFETY: caller passes valid map `ddwaf_object` and `ddwaf_allocator` addresses; libddwaf copies `key`.
    let ret = unsafe {
        libddwaf_sys::ddwaf_object_insert_key(
            map_obj as *mut libddwaf_sys::ddwaf_object,
            key.as_ptr().cast::<c_char>(),
            len,
            alloc as libddwaf_sys::ddwaf_allocator,
        )
    };
    Ok(ret as usize)
}

#[pyfunction]
fn ddwaf_object_from_json(
    py: Python<'_>,
    output: usize,
    json: &[u8],
    alloc: usize,
) -> PyResult<bool> {
    let len = checked_u32_len(json)?;
    Ok(py.detach(|| {
        // SAFETY: caller passes valid `ddwaf_object` and `ddwaf_allocator` addresses; `json` is immutable.
        unsafe {
            libddwaf_sys::ddwaf_object_from_json(
                output as *mut libddwaf_sys::ddwaf_object,
                json.as_ptr().cast::<c_char>(),
                len,
                alloc as libddwaf_sys::ddwaf_allocator,
            )
        }
    }))
}

//
// Handle, Context, Subcontext, Builder
//

#[pyfunction]
fn ddwaf_init(py: Python<'_>, ruleset_map: usize, diagnostics: usize) -> usize {
    py.detach(|| {
        // SAFETY: caller passes valid `ddwaf_object` addresses (diagnostics may be 0/NULL).
        unsafe {
            libddwaf_sys::ddwaf_init(
                ruleset_map as *const libddwaf_sys::ddwaf_object,
                diagnostics as *mut libddwaf_sys::ddwaf_object,
            ) as usize
        }
    })
}

#[pyfunction]
fn ddwaf_destroy(py: Python<'_>, handle: usize) {
    py.detach(|| {
        // SAFETY: caller passes a valid `ddwaf_handle` address.
        unsafe { libddwaf_sys::ddwaf_destroy(handle as libddwaf_sys::ddwaf_handle) };
    });
}

#[pyfunction]
fn ddwaf_known_addresses(handle: usize) -> Vec<String> {
    let mut size: u32 = 0;
    // SAFETY: caller passes a valid `ddwaf_handle` address; libddwaf returns a handle-owned array of `size` C strings.
    let ptr = unsafe {
        libddwaf_sys::ddwaf_known_addresses(handle as libddwaf_sys::ddwaf_handle, &mut size)
    };
    if ptr.is_null() || size == 0 {
        return Vec::new();
    }
    let slice = unsafe { std::slice::from_raw_parts(ptr, size as usize) };
    slice
        .iter()
        .filter(|p| !p.is_null())
        .map(|&p| unsafe { CStr::from_ptr(p) }.to_string_lossy().into_owned())
        .collect()
}

#[pyfunction]
fn ddwaf_context_init(handle: usize, output_alloc: usize) -> usize {
    // SAFETY: caller passes valid `ddwaf_handle` and `ddwaf_allocator` addresses.
    unsafe {
        libddwaf_sys::ddwaf_context_init(
            handle as libddwaf_sys::ddwaf_handle,
            output_alloc as libddwaf_sys::ddwaf_allocator,
        ) as usize
    }
}

#[pyfunction]
fn ddwaf_context_eval(
    py: Python<'_>,
    context: usize,
    data: usize,
    alloc: usize,
    result: usize,
    timeout: u64,
) -> i32 {
    py.detach(|| {
        // SAFETY: caller serializes context access and passes valid native addresses.
        unsafe {
            libddwaf_sys::ddwaf_context_eval(
                context as libddwaf_sys::ddwaf_context,
                data as *mut libddwaf_sys::ddwaf_object,
                alloc as libddwaf_sys::ddwaf_allocator,
                result as *mut libddwaf_sys::ddwaf_object,
                timeout,
            )
        }
    })
}

#[pyfunction]
fn ddwaf_context_destroy(py: Python<'_>, context: usize) {
    py.detach(|| {
        // SAFETY: caller passes a valid `ddwaf_context` address.
        unsafe { libddwaf_sys::ddwaf_context_destroy(context as libddwaf_sys::ddwaf_context) };
    });
}

#[pyfunction]
fn ddwaf_subcontext_init(context: usize) -> usize {
    // SAFETY: caller passes a valid `ddwaf_context` address.
    unsafe { libddwaf_sys::ddwaf_subcontext_init(context as libddwaf_sys::ddwaf_context) as usize }
}

#[pyfunction]
fn ddwaf_subcontext_eval(
    py: Python<'_>,
    subcontext: usize,
    data: usize,
    alloc: usize,
    result: usize,
    timeout: u64,
) -> i32 {
    py.detach(|| {
        // SAFETY: caller serializes subcontext access and passes valid native addresses.
        unsafe {
            libddwaf_sys::ddwaf_subcontext_eval(
                subcontext as libddwaf_sys::ddwaf_subcontext,
                data as *mut libddwaf_sys::ddwaf_object,
                alloc as libddwaf_sys::ddwaf_allocator,
                result as *mut libddwaf_sys::ddwaf_object,
                timeout,
            )
        }
    })
}

#[pyfunction]
fn ddwaf_subcontext_destroy(py: Python<'_>, subcontext: usize) {
    py.detach(|| {
        // SAFETY: caller passes a valid `ddwaf_subcontext` address.
        unsafe {
            libddwaf_sys::ddwaf_subcontext_destroy(subcontext as libddwaf_sys::ddwaf_subcontext)
        };
    });
}

#[pyfunction]
fn ddwaf_builder_init() -> usize {
    // SAFETY: initializes a new libddwaf builder.
    unsafe { libddwaf_sys::ddwaf_builder_init() as usize }
}

#[pyfunction]
fn ddwaf_builder_add_or_update_config(
    py: Python<'_>,
    builder: usize,
    path: &[u8],
    config: usize,
    diagnostics: usize,
) -> PyResult<bool> {
    let path_len = checked_u32_len(path)?;
    Ok(py.detach(|| {
        // SAFETY: caller serializes builder access and passes valid native addresses.
        unsafe {
            libddwaf_sys::ddwaf_builder_add_or_update_config(
                builder as libddwaf_sys::ddwaf_builder,
                path.as_ptr().cast::<c_char>(),
                path_len,
                config as *const libddwaf_sys::ddwaf_object,
                diagnostics as *mut libddwaf_sys::ddwaf_object,
            )
        }
    }))
}

#[pyfunction]
fn ddwaf_builder_remove_config(py: Python<'_>, builder: usize, path: &[u8]) -> PyResult<bool> {
    let path_len = checked_u32_len(path)?;
    Ok(py.detach(|| {
        // SAFETY: caller serializes builder access and passes a valid builder address.
        unsafe {
            libddwaf_sys::ddwaf_builder_remove_config(
                builder as libddwaf_sys::ddwaf_builder,
                path.as_ptr().cast::<c_char>(),
                path_len,
            )
        }
    }))
}

#[pyfunction]
fn ddwaf_builder_build_instance(py: Python<'_>, builder: usize) -> usize {
    py.detach(|| {
        // SAFETY: caller serializes builder access and passes a valid builder address.
        unsafe {
            libddwaf_sys::ddwaf_builder_build_instance(builder as libddwaf_sys::ddwaf_builder)
                as usize
        }
    })
}

#[pyfunction]
fn ddwaf_builder_get_config_paths(
    py: Python<'_>,
    builder: usize,
    filter_bytes: &[u8],
) -> PyResult<u32> {
    let filter_len = checked_u32_len(filter_bytes)?;
    Ok(py.detach(|| {
        // SAFETY: caller serializes builder access and passes a valid builder address.
        unsafe {
            libddwaf_sys::ddwaf_builder_get_config_paths(
                builder as libddwaf_sys::ddwaf_builder,
                std::ptr::null_mut(),
                filter_bytes.as_ptr().cast::<c_char>(),
                filter_len,
            )
        }
    }))
}

#[pyfunction]
fn ddwaf_builder_destroy(py: Python<'_>, builder: usize) {
    py.detach(|| {
        // SAFETY: caller passes a valid `ddwaf_builder` address.
        unsafe { libddwaf_sys::ddwaf_builder_destroy(builder as libddwaf_sys::ddwaf_builder) };
    });
}

#[pymodule]
pub fn ddwaf(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ddwaf_get_version, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_get_default_allocator, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_destroy, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_string, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_signed, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_unsigned, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_bool, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_float, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_null, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_array, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_set_map, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_insert, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_insert_key, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_object_from_json, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_init, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_destroy, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_known_addresses, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_context_init, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_context_eval, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_context_destroy, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_subcontext_init, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_subcontext_eval, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_subcontext_destroy, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_builder_init, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_builder_add_or_update_config, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_builder_remove_config, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_builder_build_instance, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_builder_get_config_paths, m)?)?;
    m.add_function(wrap_pyfunction!(ddwaf_builder_destroy, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sys_version_and_allocator_are_valid() {
        let ptr = unsafe { libddwaf_sys::ddwaf_get_version() };
        assert!(!ptr.is_null());
        let ver = unsafe { CStr::from_ptr(ptr) }.to_str().unwrap();
        assert!(ver.starts_with("2."), "unexpected libddwaf version: {ver}");
        assert_ne!(ddwaf_get_default_allocator(), 0);
    }
}
