//! Native port of `ddtrace._trace.provider`.
//!
//! `BaseContextProvider`/`DefaultContextProvider` are the hot path for every
//! `tracer.context_provider.active()`/`.activate()` call. `_update_active` in
//! particular runs on every `active()` call while a span is active, so it
//! downcasts straight to `SpanData` and reads `duration`, `_parent`,
//! `_parent_context`, and (via `Context`) `_reactivate` as native fields
//! instead of round-tripping through Python attribute lookups.

use pyo3::{
    exceptions::{PyNotImplementedError, PyTypeError},
    types::{PyAnyMethods as _, PyDict, PyModule, PyModuleMethods as _, PyTuple, PyType},
    Bound, Py, PyAny, PyClassInitializer, PyResult, Python,
};

use crate::event_hub;
use crate::execution_context;
use crate::span::SpanData;

const ACTIVATE_EVENT: &str = "ddtrace.context_provider.activate";

/// `core.dispatch("ddtrace.context_provider.activate", (self, ctx))` -- called
/// directly instead of importing `ddtrace.internal.core`, since that module's
/// `dispatch` is itself a re-export of `event_hub::dispatch`.
///
/// `activate()` runs on every span start/finish, but the only listener
/// (profiling's stack sampler) is rarely registered, so check first to skip
/// the tuple allocation on the common no-listener path.
fn dispatch_activate(
    py: Python<'_>,
    slf: &Bound<'_, PyAny>,
    ctx: Option<&Bound<'_, PyAny>>,
) -> PyResult<()> {
    if !event_hub::has_listeners(ACTIVATE_EVENT) {
        return Ok(());
    }
    let ctx_value = match ctx {
        Some(v) => v.clone(),
        None => py.None().into_bound(py),
    };
    let args = PyTuple::new(py, [slf.clone(), ctx_value])?;
    event_hub::dispatch(py, ACTIVATE_EVENT, Some(args.into_any().unbind()), false)
}

/// `Some(v)` unless `v` is Python `None`, matching the `Optional[...]` return
/// convention used throughout this module. Consumes `v` to avoid an incref.
#[inline]
fn none_or_unbind(v: Bound<'_, PyAny>) -> Option<Py<PyAny>> {
    if v.is_none() {
        None
    } else {
        Some(v.unbind())
    }
}

/// Borrowing sibling of [`none_or_unbind`] for when the caller still needs `v`:
/// `Some(clone)` unless `v` is Python `None`.
#[inline]
fn none_or_clone<'py>(v: &Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
    if v.is_none() {
        None
    } else {
        Some(v.clone())
    }
}

/// Invoke `self.activate(ctx)` from within `active`/`_update_active`.
///
/// Fast path: when `slf` is *exactly* a `DefaultContextProvider` (the common
/// case), call the native method directly and skip the Python method-resolution
/// (`_PyType_Lookup` + `GenericGetAttr`) that `call_method1` incurs. A Python
/// subclass (CIContextProvider, LLMObsContextProvider, ...) may override
/// `activate`, so route through Python dispatch for those.
#[inline]
fn call_activate<'py>(
    slf: &Bound<'py, DefaultContextProvider>,
    py: Python<'py>,
    ctx: Option<Bound<'py, PyAny>>,
) -> PyResult<()> {
    if slf.is_exact_instance_of::<DefaultContextProvider>() {
        DefaultContextProvider::activate(slf, py, ctx)
    } else {
        slf.call_method1("activate", (ctx,)).map(|_| ())
    }
}

/// A ``ContextProvider`` is an interface that provides the blueprint
/// for a callable class, capable to retrieve the current active
/// ``Context`` instance. Context providers must inherit this class
/// and implement:
/// * the ``active`` method, that returns the current active ``Context``
/// * the ``activate`` method, that sets the current active ``Context``
// `dict` gives instances a `__dict__`, so external code (mocks, monkeypatches,
// instrumentation) can still set/replace attributes like `activate` on a live
// provider -- native pyclasses have no instance dict by default, which would
// otherwise make method attributes read-only.
#[pyo3::pyclass(subclass, dict, module = "ddtrace.internal.native._native")]
pub struct BaseContextProvider;

#[pyo3::pymethods]
impl BaseContextProvider {
    /// Takes `cls` so only a *direct* instantiation of `BaseContextProvider`
    /// is rejected -- a concrete subclass (e.g. one passed to
    /// `Tracer.configure(context_provider=...)`) must still be constructible,
    /// mirroring the old `abc.ABCMeta` behavior where only the base type
    /// itself was blocked.
    #[new]
    #[classmethod]
    fn new(cls: &Bound<'_, PyType>) -> PyResult<Self> {
        if cls.is(cls.py().get_type::<Self>()) {
            Err(PyTypeError::new_err(
                "Can't instantiate abstract class BaseContextProvider without an implementation \
                 for abstract methods '_has_active_context', 'active'",
            ))
        } else {
            Ok(Self)
        }
    }

    fn _has_active_context(&self) -> PyResult<bool> {
        Err(PyNotImplementedError::new_err(()))
    }

    #[pyo3(signature = (ctx))]
    fn activate(
        slf: &Bound<'_, Self>,
        py: Python<'_>,
        ctx: Option<Bound<'_, PyAny>>,
    ) -> PyResult<()> {
        dispatch_activate(py, slf.as_any(), ctx.as_ref())
    }

    fn active(&self) -> PyResult<Option<Py<PyAny>>> {
        Err(PyNotImplementedError::new_err(()))
    }

    /// Method available for backward-compatibility. It proxies the call to
    /// ``self.active()`` and must not do anything more.
    #[pyo3(signature = (*_args, **_kwargs))]
    fn __call__(
        slf: &Bound<'_, Self>,
        _args: &Bound<'_, PyTuple>,
        _kwargs: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<Py<PyAny>> {
        // Dispatched via `call_method0` (not a direct Rust call) so subclass
        // overrides of `active` -- e.g. CIContextProvider, TracerStackContext --
        // are honored.
        slf.call_method0("active").map(Bound::unbind)
    }
}

/// Context provider that retrieves contexts from a context variable.
///
/// It is suitable for synchronous programming and for asynchronous executors
/// that support contextvars.
#[pyo3::pyclass(extends = BaseContextProvider, subclass, module = "ddtrace.internal.native._native")]
pub struct DefaultContextProvider;

#[pyo3::pymethods]
impl DefaultContextProvider {
    #[new]
    fn new() -> PyClassInitializer<Self> {
        PyClassInitializer::from(BaseContextProvider).add_subclass(Self)
    }

    /// Returns whether there is an active context in the current execution.
    fn _has_active_context(&self, py: Python<'_>) -> PyResult<bool> {
        let item = execution_context::primary(py)?
            .unwrap_or_else(|| py.None())
            .into_bound(py);
        Ok(!item.is_none())
    }

    /// Makes the given context active in the current execution.
    #[pyo3(signature = (ctx))]
    fn activate<'py>(
        slf: &Bound<'py, Self>,
        py: Python<'py>,
        ctx: Option<Bound<'py, PyAny>>,
    ) -> PyResult<()> {
        execution_context::activate_primary(py, ctx.as_ref())?;
        // `super(DefaultContextProvider, self).activate(ctx)` -- calls
        // BaseContextProvider's dispatch directly (not via `call_method`,
        // which would just re-resolve back to this same override). `as_super()`
        // upcasts by reference, so `base` still points at the same `self`.
        let base = slf.as_super();
        BaseContextProvider::activate(base, py, ctx)
    }

    /// Returns the active span or context for the current execution.
    fn active<'py>(slf: &Bound<'py, Self>, py: Python<'py>) -> PyResult<Option<Py<PyAny>>> {
        let item = execution_context::primary(py)?
            .unwrap_or_else(|| py.None())
            .into_bound(py);
        if item.is_none() {
            return Ok(None);
        }
        match item.cast::<SpanData>() {
            Ok(span) => {
                // Fast path: an exact `DefaultContextProvider` calls the native
                // `_update_active` directly. A subclass (e.g. LLMObsContextProvider)
                // may override it, so route those through Python dispatch.
                if slf.is_exact_instance_of::<DefaultContextProvider>() {
                    Self::_update_active(slf, py, span.clone().into_any())
                } else {
                    slf.call_method1("_update_active", (span.clone(),))
                        .map(none_or_unbind)
                }
            }
            Err(_) => Ok(Some(item.unbind())),
        }
    }

    /// Updates the active trace in an executor.
    ///
    /// When a span finishes, the active span becomes its parent.
    /// If no parent exists and the context is reactivatable, that context is restored.
    fn _update_active<'py>(
        slf: &Bound<'py, Self>,
        py: Python<'py>,
        span: Bound<'py, PyAny>,
    ) -> PyResult<Option<Py<PyAny>>> {
        let original = span.clone();
        let mut current = span;
        loop {
            // PERF: read `duration`, `_parent`, and `_parent_context` straight
            // off the native SpanData fields in one borrow -- avoids three
            // Python attribute lookups per ancestor hop.
            let (parent, parent_context) = {
                let Ok(sd) = current.cast::<SpanData>() else {
                    break; // not a Span (e.g. None) -- stop walking parents
                };
                let sd = sd.borrow();
                if sd.duration.is_none() {
                    break; // unfinished span -- stop walking parents
                }
                (
                    sd._parent.as_ref().map(|p| p.bind(py).clone()),
                    sd._parent_context.as_ref().map(|c| c.bind(py).clone()),
                )
            };
            if parent.is_none() {
                if let Some(parent_context) = parent_context {
                    if parent_context.borrow().reactivate {
                        let parent_context = parent_context.into_any();
                        call_activate(slf, py, Some(parent_context.clone()))?;
                        return Ok(Some(parent_context.unbind()));
                    }
                }
            }
            // Advance to the parent; `None` ends the walk on the next iteration.
            current = parent.unwrap_or_else(|| py.None().into_bound(py));
        }
        if !current.is(&original) {
            call_activate(slf, py, none_or_clone(&current))?;
        }
        Ok(none_or_unbind(current))
    }
}

pub fn register_context_provider(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<BaseContextProvider>()?;
    m.add_class::<DefaultContextProvider>()?;
    // Exposed so `ddtrace._trace.provider` (and downstream code like the
    // gevent monkeypatch) can keep importing `_DD_CONTEXTVAR` directly.
    m.add(
        "DD_CONTEXTVAR",
        execution_context::ExecutionContextVar::primary(m.py())?,
    )?;
    Ok(())
}
