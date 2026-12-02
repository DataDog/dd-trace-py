//! One execution-local binding with independent operation and product projections.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::OnceLock;

use pyo3::exceptions::PyValueError;
use pyo3::gc::{PyTraverseError, PyVisit};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyDictMethods, PyModule, PyModuleMethods};

use crate::contextvar::{
    contextvar_get, contextvar_new, safe_contextvar_reset, safe_contextvar_set,
    safe_contextvar_set_token,
};

static CURRENT: OnceLock<Py<PyAny>> = OnceLock::new();
static NEXT_SLOT: AtomicUsize = AtomicUsize::new(2);

#[pyclass(module = "ddtrace.internal.native._native")]
pub struct ExecutionState {
    operation: Option<Py<PyAny>>,
    primary: Option<Py<PyAny>>,
    bindings: Option<Py<PyDict>>,
}

impl ExecutionState {
    fn empty() -> Self {
        Self {
            operation: None,
            primary: None,
            bindings: None,
        }
    }

    fn get<'py>(&self, py: Python<'py>, slot: usize) -> PyResult<Option<Bound<'py, PyAny>>> {
        match slot {
            0 => Ok(self.operation.as_ref().map(|v| v.bind(py).clone())),
            1 => Ok(self.primary.as_ref().map(|v| v.bind(py).clone())),
            _ => match &self.bindings {
                Some(bindings) => bindings.bind(py).get_item(slot),
                None => Ok(None),
            },
        }
    }

    fn same_other_bindings(&self, py: Python<'_>, other: &Self, slot: usize) -> bool {
        fn same<T>(_py: Python<'_>, a: &Option<Py<T>>, b: &Option<Py<T>>) -> bool {
            match (a, b) {
                (Some(a), Some(b)) => a.is(b),
                (None, None) => true,
                _ => false,
            }
        }
        match slot {
            0 => {
                same(py, &self.primary, &other.primary) && same(py, &self.bindings, &other.bindings)
            }
            1 => {
                same(py, &self.operation, &other.operation)
                    && same(py, &self.bindings, &other.bindings)
            }
            _ => false,
        }
    }

    fn replacing(
        &self,
        py: Python<'_>,
        slot: usize,
        value: Option<Bound<'_, PyAny>>,
    ) -> PyResult<Self> {
        let mut state = Self {
            operation: self.operation.as_ref().map(|v| v.clone_ref(py)),
            primary: self.primary.as_ref().map(|v| v.clone_ref(py)),
            bindings: self.bindings.as_ref().map(|v| v.clone_ref(py)),
        };
        match slot {
            0 => state.operation = value.map(Bound::unbind),
            1 => state.primary = value.map(Bound::unbind),
            _ => {
                let bindings = match &self.bindings {
                    Some(bindings) => bindings.bind(py).copy()?,
                    None => PyDict::new(py),
                };
                if let Some(value) = value {
                    bindings.set_item(slot, value)?;
                } else if bindings.contains(slot)? {
                    bindings.del_item(slot)?;
                }
                state.bindings = Some(bindings.unbind());
            }
        }
        Ok(state)
    }
}

#[pymethods]
impl ExecutionState {
    #[getter]
    fn operation(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.operation.as_ref().map(|v| v.clone_ref(py))
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.operation)?;
        visit.call(&self.primary)?;
        visit.call(&self.bindings)
    }

    fn __clear__(&mut self) {
        self.operation = None;
        self.primary = None;
        self.bindings = None;
    }
}

fn variable(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    if let Some(var) = CURRENT.get() {
        return Ok(var.bind(py));
    }
    let empty = Py::new(py, ExecutionState::empty())?;
    let var = contextvar_new(py, "datadog_execution_context", empty.bind(py).as_any())?;
    let _ = CURRENT.set(var.unbind());
    Ok(CURRENT.get().unwrap().bind(py))
}

pub fn current(py: Python<'_>) -> PyResult<Bound<'_, ExecutionState>> {
    Ok(contextvar_get(py, variable(py)?)?.cast_into::<ExecutionState>()?)
}

pub fn primary(py: Python<'_>) -> PyResult<Option<Py<PyAny>>> {
    Ok(current(py)?
        .borrow()
        .primary
        .as_ref()
        .map(|v| v.clone_ref(py)))
}

pub fn activate_primary(py: Python<'_>, value: Option<&Bound<'_, PyAny>>) -> PyResult<()> {
    let value = value.cloned().unwrap_or_else(|| py.None().into_bound(py));
    let state = Py::new(py, current(py)?.borrow().replacing(py, 1, Some(value))?)?;
    safe_contextvar_set(py, variable(py)?, state.bind(py).as_any())
}

#[pyclass(module = "ddtrace.internal.native._native")]
pub struct ExecutionContextVar {
    #[pyo3(get)]
    name: String,
    default: Option<Py<PyAny>>,
    slot: usize,
}

impl ExecutionContextVar {
    pub fn primary(py: Python<'_>) -> PyResult<Py<Self>> {
        Py::new(
            py,
            Self {
                name: "datadog_contextvar".to_string(),
                default: Some(py.None()),
                slot: 1,
            },
        )
    }
}

#[pymethods]
impl ExecutionContextVar {
    #[new]
    #[pyo3(signature = (name, default=None, *, operation=false))]
    fn new(py: Python<'_>, name: String, default: Option<Py<PyAny>>, operation: bool) -> Self {
        Self {
            name,
            default: Some(default.unwrap_or_else(|| py.None())),
            slot: if operation {
                0
            } else {
                NEXT_SLOT.fetch_add(1, Ordering::Relaxed)
            },
        }
    }

    #[pyo3(signature = (*args))]
    fn get(&self, py: Python<'_>, args: &Bound<'_, pyo3::types::PyTuple>) -> PyResult<Py<PyAny>> {
        if args.len() > 1 {
            return Err(pyo3::exceptions::PyTypeError::new_err(
                "get expected at most 1 argument",
            ));
        }
        if let Some(value) = current(py)?.borrow().get(py, self.slot)? {
            return Ok(value.unbind());
        }
        Ok(if args.is_empty() {
            self.default
                .as_ref()
                .map(|value| value.clone_ref(py))
                .unwrap_or_else(|| py.None())
        } else {
            args.get_item(0)?.unbind()
        })
    }

    fn set(
        slf: Py<Self>,
        py: Python<'_>,
        value: Bound<'_, PyAny>,
    ) -> PyResult<ExecutionContextToken> {
        let slot = slf.borrow(py).slot;
        let state = current(py)?;
        let old = state.borrow().get(py, slot)?.map(Bound::unbind);
        let next = Py::new(py, state.borrow().replacing(py, slot, Some(value))?)?;
        let raw = safe_contextvar_set_token(py, variable(py)?, next.bind(py).as_any())?;
        Ok(ExecutionContextToken {
            owner: Some(slf),
            previous_state: Some(state.unbind()),
            old,
            raw: Some(raw.unbind()),
        })
    }

    fn reset(
        slf: Py<Self>,
        py: Python<'_>,
        token: &Bound<'_, ExecutionContextToken>,
    ) -> PyResult<()> {
        let token = token.borrow();
        if !token.owner.as_ref().is_some_and(|owner| owner.is(&slf)) {
            return Err(PyValueError::new_err(
                "Token was created by a different execution binding",
            ));
        }
        let slot = slf.borrow(py).slot;
        let state = current(py)?;
        if state.borrow().same_other_bindings(
            py,
            &token.previous_state.as_ref().unwrap().borrow(py),
            slot,
        ) {
            return token.restore(py);
        }
        let restored = Py::new(
            py,
            state
                .borrow()
                .replacing(py, slot, token.old.as_ref().map(|v| v.bind(py).clone()))?,
        )?;
        // Validate ownership, execution context and single use using CPython's token.
        token.restore(py)?;
        safe_contextvar_set(py, variable(py)?, restored.bind(py).as_any())
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.default)
    }

    fn __clear__(&mut self) {
        self.default = None;
    }
}

#[pyclass(module = "ddtrace.internal.native._native")]
pub struct ExecutionContextToken {
    owner: Option<Py<ExecutionContextVar>>,
    previous_state: Option<Py<ExecutionState>>,
    old: Option<Py<PyAny>>,
    raw: Option<Py<PyAny>>,
}

#[pymethods]
impl ExecutionContextToken {
    fn restore(&self, py: Python<'_>) -> PyResult<()> {
        safe_contextvar_reset(py, variable(py)?, self.raw.as_ref().unwrap().bind(py))
    }

    #[getter]
    fn var(&self, py: Python<'_>) -> Option<Py<ExecutionContextVar>> {
        self.owner.as_ref().map(|v| v.clone_ref(py))
    }

    #[getter]
    fn old_value(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        match &self.old {
            Some(value) => Ok(value.clone_ref(py)),
            None => Ok(self
                .raw
                .as_ref()
                .unwrap()
                .bind(py)
                .getattr("MISSING")?
                .unbind()),
        }
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.owner)?;
        visit.call(&self.previous_state)?;
        visit.call(&self.old)?;
        visit.call(&self.raw)
    }

    fn __clear__(&mut self) {
        self.owner = None;
        self.previous_state = None;
        self.old = None;
        self.raw = None;
    }
}

#[pyfunction]
fn current_execution_state(py: Python<'_>) -> PyResult<Bound<'_, ExecutionState>> {
    current(py)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ExecutionState>()?;
    m.add_class::<ExecutionContextVar>()?;
    m.add_class::<ExecutionContextToken>()?;
    m.add_function(wrap_pyfunction!(current_execution_state, m)?)?;
    Ok(())
}
