//! Python binding for libdatadog's bounded trace buffer.
//!
//! The buffer is the data plane of an opt-in trace writer: Python hands it finished spans, and a
//! libdatadog worker thread serializes and sends them. One Python class per wire format owns the
//! configuration and the lifecycle, including the rebuild after a fork.

use std::collections::BTreeMap;
use std::fmt::Debug;
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

use libdd_capabilities_impl::NativeCapabilities;
use libdd_data_pipeline::trace_buffer::{
    BufferChunk, Export, ResponseHandler, TraceBuffer, TraceBufferConfig, TraceBufferError,
};
use libdd_data_pipeline::trace_exporter::{
    agent_response::AgentResponse,
    error::{InternalErrorKind, TraceExporterError},
    TraceExporter,
};
use libdd_shared_runtime::{
    BlockOnTimeoutError, BlockingRuntime as _, ForkSafeRuntime, SharedRuntime as _, WorkerHandle,
};
use libdd_trace_utils::span::span_pool::PooledChunks;
use libdd_trace_utils::span::v04::Span;
use libdd_trace_utils::span::v1::span_pool::PooledTraceChunks;
use libdd_trace_utils::span::v1::TraceChunk as V1TraceChunk;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

use super::TraceExporterBuilderPy;
use crate::py_string::{PyBackedString, PyTraceData};
use crate::shared_runtime::SharedRuntimePy;
use crate::span::wire::build_wire_span;
use crate::span::wire_v1::build_wire_chunk_v1;
use crate::span::SpanData;

/// The v0.4 wire span: the GIL-free snapshot of one finished span. Every string in it is a Python
/// object the span keeps alive, so the worker thread reads the whole span without the GIL.
type PySpan = Span<PyTraceData>;
/// The chunk the v0.4 buffer batches: one finished trace, as the trace's list of wire spans.
type PyChunk = Vec<PySpan>;
/// The chunk the v1 buffer batches: one finished trace, with the trace id, the origin and the
/// sampling decision at its own level.
type PyChunkV1 = V1TraceChunk<PyTraceData>;

type Exporter = TraceExporter<NativeCapabilities, ForkSafeRuntime>;

fn buffer_err_to_pyerr(err: TraceBufferError) -> PyErr {
    PyRuntimeError::new_err(format!("{err:?}"))
}

/// Sends chunks of Python-backed spans through a [`TraceExporter`].
///
/// libdatadog's `DefaultExport` only accepts `SpanBytes`, so the Python wire span needs its own
/// [`Export`] implementation.
///
/// The reference is weak, so that [`TraceBufferPy::shutdown`] can unwrap the exporter and shut it
/// down. `TraceExporter::shutdown` consumes the exporter and `Export` has no shutdown hook. When a
/// worker stop times out, the worker task continues on the runtime, detached. A strong reference
/// here would then keep the exporter until the runtime shuts down.
///
/// An export holds a strong reference until it ends. When the shutdown stops waiting for an export,
/// that export holds the last reference. It then drops the exporter and does not shut it down. The
/// workers of the exporter stay registered, so that the runtime still pauses them before a fork and
/// stops them at its own shutdown. The export runs on a runtime thread, and a worker stop from that
/// thread can deadlock with the pause before a fork.
#[derive(Debug)]
struct SpanExport {
    exporter: Weak<Exporter>,
    /// Set by [`TraceBufferPy::discard`]. The worker exports whatever is still queued when it
    /// stops, and an export that sees this flag drops its chunks instead of sending them.
    discarding: Arc<AtomicBool>,
}

impl Export<PyChunk> for SpanExport {
    fn export_trace_chunks(
        &mut self,
        trace_chunks: Vec<PyChunk>,
        force_flush: bool,
    ) -> Pin<Box<dyn Future<Output = Result<AgentResponse, TraceExporterError>> + Send + '_>> {
        if self.discarding.load(Ordering::Acquire) {
            return Box::pin(async { Ok(AgentResponse::Unchanged) });
        }
        // Upgrade before the future, so the exporter cannot be reclaimed part way through a send.
        let exporter = self.exporter.upgrade();
        Box::pin(async move {
            let Some(exporter) = exporter else {
                return Err(TraceExporterError::Internal(
                    InternalErrorKind::InvalidWorkerState(
                        "the trace exporter is already shut down".to_string(),
                    ),
                ));
            };
            // A forced flush can arrive with no chunks. Sending an empty payload would reach the
            // agent, so skip the send and only drain the buffered client-side stats.
            let result = if trace_chunks.is_empty() {
                Ok(AgentResponse::Unchanged)
            } else {
                exporter
                    .send_trace_chunks_async(PooledChunks::unpooled(trace_chunks))
                    .await
            };
            if force_flush {
                exporter.flush_client_side_stats_async().await;
            }
            result
        })
    }
}

/// Sends Python-backed v1 trace chunks through a [`TraceExporter`].
///
/// The reference and the discarding flag follow [`SpanExport`]; only the send call differs.
#[derive(Debug)]
struct SpanExportV1 {
    exporter: Weak<Exporter>,
    discarding: Arc<AtomicBool>,
}

impl Export<PyChunkV1> for SpanExportV1 {
    fn export_trace_chunks(
        &mut self,
        trace_chunks: Vec<PyChunkV1>,
        force_flush: bool,
    ) -> Pin<Box<dyn Future<Output = Result<AgentResponse, TraceExporterError>> + Send + '_>> {
        if self.discarding.load(Ordering::Acquire) {
            return Box::pin(async { Ok(AgentResponse::Unchanged) });
        }
        // Upgrade before the future, so the exporter cannot be reclaimed part way through a send.
        let exporter = self.exporter.upgrade();
        Box::pin(async move {
            let Some(exporter) = exporter else {
                return Err(TraceExporterError::Internal(
                    InternalErrorKind::InvalidWorkerState(
                        "the trace exporter is already shut down".to_string(),
                    ),
                ));
            };
            // A forced flush can arrive with no chunks. Sending an empty payload would reach the
            // agent, so skip the send and only drain the buffered client-side stats.
            let result = if trace_chunks.is_empty() {
                Ok(AgentResponse::Unchanged)
            } else {
                exporter
                    .send_trace_chunks_async_v1(PooledTraceChunks::unpooled(trace_chunks))
                    .await
            };
            if force_flush {
                exporter.flush_client_side_stats_async().await;
            }
            result
        })
    }
}

/// The state and the lifecycle a trace buffer pyclass shares: the bounded queue, its worker,
/// the exporter the worker sends through, and the flags around them. A pyclass differs only in
/// its chunk type `C` and the export hook, so it keeps this core and delegates to it.
struct BufferCore<C> {
    buffer: TraceBuffer<C>,
    /// Drives the worker. `shutdown` needs it to block on the worker's async stop.
    runtime: Arc<ForkSafeRuntime>,
    /// Taken by `shutdown`. While it is `Some` the worker stays registered on the runtime, so a
    /// caller that drops this object without calling `shutdown` keeps the worker alive until the
    /// runtime itself shuts down.
    ///
    /// A `Mutex` rather than a plain field, because the pyclass is frozen. Taking `&mut self` here
    /// instead would make PyO3 hold a mutable borrow for the whole of `shutdown`, including its
    /// detached network wait, and every concurrent `write()` would then raise `RuntimeError` from the
    /// argument layer, where `write` cannot absorb it.
    worker: Mutex<Option<WorkerHandle>>,
    /// The exporter the buffer sends through. While no export is in flight, this is the only strong
    /// reference to it.
    ///
    /// `shutdown` needs it because the exporter owns up to four workers of its own — agent-info,
    /// telemetry, dogstatsd and the OTLP stats exporter — and `TraceExporter::shutdown` is the only
    /// thing that reclaims them before the runtime shuts down. That call consumes the exporter, hence
    /// the `Arc` this method can unwrap and the `Weak` inside [`SpanExport`].
    ///
    /// A `Mutex` for the same reason as `worker`: the pyclass is frozen.
    exporter: Mutex<Option<Arc<Exporter>>>,
    /// Written by the response handler on a worker thread, drained by `take_agent_response`.
    agent_response: Arc<Mutex<Option<String>>>,
    /// Shared with [`SpanExport`]. See [`TraceBufferPy::discard`].
    discarding: Arc<AtomicBool>,
}

impl<C: BufferChunk + Debug + Send + 'static> BufferCore<C> {
    /// Build the worker and its queue around `exporter`, with the format-specific `new_export`
    /// hook built from the weak reference and the discarding flag.
    fn spawn(
        runtime: Arc<ForkSafeRuntime>,
        exporter: Exporter,
        config: TraceBufferConfig,
        new_export: impl FnOnce(Weak<Exporter>, Arc<AtomicBool>) -> Box<dyn Export<C> + Send + Sync>,
    ) -> PyResult<Self> {
        let agent_response = Arc::new(Mutex::new(None));
        let slot = Arc::clone(&agent_response);
        // The handler runs on a worker thread and must touch nothing owned by Python.
        // `SharedRuntime.shutdown` blocks on the workers with the GIL held, so a handler that
        // attached to Python would wait for a GIL that the shutting-down thread only releases once
        // the workers stop. It parks the response body in a plain mutex instead, and Python drains
        // it later.
        let handler: ResponseHandler = Box::new(move |result| match result {
            Ok(AgentResponse::Changed { body }) => {
                if let Ok(mut slot) = slot.lock() {
                    *slot = Some(body);
                }
            }
            Ok(AgentResponse::Unchanged) => {}
            Err(err) => tracing::error!("native trace buffer export failed: {err}"),
        });

        let exporter = Arc::new(exporter);
        let discarding = Arc::new(AtomicBool::new(false));
        let export = new_export(Arc::downgrade(&exporter), Arc::clone(&discarding));
        let (buffer, worker) = TraceBuffer::new(config, handler, export);
        // restart_on_fork is false because libdatadog's restart path calls `worker.reset()`, which
        // takes the buffer state mutex with nothing holding off the threads that may own it. The
        // child therefore drops the worker without a shutdown, and every span still buffered at the
        // moment of the fork is lost. The Python layer rebuilds the buffer after a fork, so the
        // child never sends from inherited state.
        let worker = runtime
            .spawn_worker(worker, false)
            .map_err(|err| PyRuntimeError::new_err(format!("{err}")))?;

        Ok(Self {
            buffer,
            runtime,
            worker: Mutex::new(Some(worker)),
            exporter: Mutex::new(Some(exporter)),
            agent_response,
            discarding,
        })
    }

    /// Queue one chunk.
    ///
    /// In synchronous mode `send_chunk` blocks until the worker has exported the batch, which is
    /// the point: a serverless host can freeze the process the moment a request ends, so the
    /// request must not finish before the trace is on the wire. Release the GIL for that wait,
    /// otherwise one blocking write stalls every other thread in the interpreter.
    fn write_chunk(&self, py: Python<'_>, chunk: C, skipped: usize) -> Option<String> {
        if let Err(err) = py.detach(|| self.buffer.send_chunk(chunk)) {
            return Some(format!("{err:?}"));
        }
        if skipped > 0 {
            return Some(format!(
                "{skipped} spans were not readable and were dropped"
            ));
        }
        None
    }

    /// Ask the worker to export what is buffered. Returns before the export completes.
    fn force_flush(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.buffer.force_flush())
            .map_err(buffer_err_to_pyerr)
    }

    /// Flush what is buffered and block until the worker exports it, or until `timeout_ns`
    /// elapses. `timeout_ns` of 0 only triggers the flush.
    fn flush(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        py.detach(|| {
            if timeout_ns == 0 {
                self.buffer.force_flush()
            } else {
                self.buffer
                    .flush_and_wait(Some(Duration::from_nanos(timeout_ns)))
            }
        })
        .map_err(buffer_err_to_pyerr)
    }

    /// Flush what is buffered, stop the worker, and shut the exporter down, within `timeout_ns`.
    fn shutdown(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        let taken = self.worker.lock().unwrap_or_else(|e| e.into_inner()).take();
        let Some(worker) = taken else {
            return Ok(());
        };
        let exporter = self
            .exporter
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take();
        let runtime = Arc::clone(&self.runtime);
        let total = Duration::from_nanos(timeout_ns);
        // Reserve a slice for the exporter's own shutdown up front, so a slow flush or a slow
        // worker stop cannot starve it. Only this call reclaims the four workers of the exporter
        // before the runtime shuts down, and an abandoned wait there can leave them running until
        // then.
        let exporter_reserve = (total / 5)
            .clamp(Duration::from_millis(500), Duration::from_secs(2))
            .min(total);
        let remaining = total.saturating_sub(exporter_reserve);
        let flush_budget = remaining / 2;

        // The GIL is released for the whole sequence: it ends in a network send on the worker.
        py.detach(move || {
            let start = Instant::now();
            // Best effort: `flush_and_wait` reports `TimedOut` for a flush that a moment later
            // still succeeds, and stopping the worker below waits out the same in-flight export
            // regardless, so a timeout here does not mean the shutdown itself failed.
            let _ = self.buffer.flush_and_wait(Some(flush_budget));

            let stop_budget = remaining.saturating_sub(start.elapsed());
            let stopped = match runtime.block_on_with_timeout(worker.stop(), stop_budget) {
                // The runtime itself could not drive the future, not the worker.
                Err(BlockOnTimeoutError::Io(io_err)) => {
                    Err(PyRuntimeError::new_err(format!("{io_err}")))
                }
                // `worker.stop()` did not finish in time. It never reached `Worker::shutdown`, so
                // the buffer may still accept chunks that no drain will ever export: close it now.
                // The flush above already sent what was buffered before this call started.
                Err(BlockOnTimeoutError::TimedOut(_)) => {
                    let _ = self.buffer.flush_and_close(Some(Duration::ZERO));
                    Ok(())
                }
                Ok(result) => result.map_err(|err| PyRuntimeError::new_err(format!("{err}"))),
            };

            // However long the steps above took, the exporter still gets its reserved slice, not
            // whatever is left over.
            let exporter_budget = total.saturating_sub(start.elapsed()).max(exporter_reserve);
            // Best effort, like the flush and worker-stop steps above: a slow or unresponsive agent
            // here must not fail the whole `shutdown()` call.
            if let Err(err) = Self::shutdown_exporter(exporter, exporter_budget) {
                tracing::warn!("native trace buffer exporter shutdown failed: {err}");
            }

            stopped
        })
    }

    /// Stop the worker and drop whatever the buffer still queues, without exporting it.
    fn discard(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.discarding.store(true, Ordering::Release);
        let taken = self.worker.lock().unwrap_or_else(|e| e.into_inner()).take();
        let Some(worker) = taken else {
            return Ok(());
        };
        let exporter = self
            .exporter
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take();
        let runtime = Arc::clone(&self.runtime);
        let budget = Duration::from_nanos(timeout_ns);

        let stopped = py.detach(move || {
            let stopped = match runtime.block_on_with_timeout(worker.stop(), budget) {
                Err(BlockOnTimeoutError::Io(io_err)) => {
                    Err(PyRuntimeError::new_err(format!("{io_err}")))
                }
                // `flush_and_close` would export the queue, so a worker that is slow to stop is
                // left to the caller, which has already stopped writing to this buffer.
                Err(BlockOnTimeoutError::TimedOut(_)) => Ok(()),
                Ok(result) => result.map_err(|err| PyRuntimeError::new_err(format!("{err}"))),
            };
            drop(exporter);
            stopped
        });
        stopped
    }

    /// Replace the custom resource attributes of subsequent OTLP trace exports.
    fn set_otlp_resource_attributes(&self, attributes: BTreeMap<String, String>) {
        let exporter = self.exporter.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(exporter) = exporter.as_ref() {
            exporter.set_otlp_resource_attributes(attributes);
        }
    }

    /// Report the exporter's `trace_api.*` health metrics through an externally-owned telemetry
    /// worker.
    fn set_telemetry_handle(
        &self,
        worker: Option<PyRef<'_, crate::telemetry::TelemetryWorkerPy>>,
    ) -> PyResult<()> {
        let telemetry_handle = worker.map(|worker| worker.clone_handle()).transpose()?;
        let exporter = self.exporter.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(exporter) = exporter.as_ref() {
            exporter.set_telemetry_handle(telemetry_handle);
        }
        Ok(())
    }

    /// Take the body of the most recent changed agent response, leaving the slot empty.
    fn take_agent_response(&self) -> Option<String> {
        let mut slot = self.agent_response.lock().ok()?;
        slot.take()
    }

    /// Shut the exporter down, reclaiming the workers it owns.
    ///
    /// An export in flight holds a strong reference until it ends, so this waits up to half of
    /// `timeout` for that reference to go. If the export runs longer, this releases the reference and
    /// returns. The workers of the exporter then stay registered until the runtime shuts down. See
    /// [`SpanExport`].
    fn shutdown_exporter(exporter: Option<Arc<Exporter>>, timeout: Duration) -> PyResult<()> {
        let Some(mut shared) = exporter else {
            return Ok(());
        };
        let start = Instant::now();
        let exporter = loop {
            match Arc::try_unwrap(shared) {
                Ok(exporter) => break exporter,
                Err(still_shared) if start.elapsed() < timeout / 2 => {
                    shared = still_shared;
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(_) => {
                    tracing::warn!(
                        "native trace buffer exporter is still in use, so its workers stay \
                         registered until the runtime shuts down"
                    );
                    return Ok(());
                }
            }
        };
        exporter
            .shutdown(Some(timeout.saturating_sub(start.elapsed())))
            .map_err(|err| PyRuntimeError::new_err(format!("{err}")))
    }
}

/// Consume `builder` and pair its exporter with the buffer config.
///
/// `builder` carries the exporter configuration only. The buffer owns the flush cadence, the byte
/// bounds and the drop policy, so `TraceBufferConfig` carries those instead. Pass None for any of
/// them to keep libdatadog's default.
#[allow(clippy::too_many_arguments)]
fn build_exporter_and_config(
    mut builder: PyRefMut<'_, TraceExporterBuilderPy>,
    shared_runtime: &PyRef<'_, SharedRuntimePy>,
    max_buffered_bytes: Option<usize>,
    flush_threshold_bytes: Option<usize>,
    max_flush_interval_ns: Option<u64>,
    synchronous_export: bool,
    synchronous_export_timeout_ns: Option<u64>,
) -> PyResult<(Arc<ForkSafeRuntime>, Exporter, TraceBufferConfig)> {
    let runtime = shared_runtime.as_arc()?.clone();
    let inner = builder
        .builder
        .take()
        .ok_or_else(|| PyValueError::new_err("Builder has already been consumed"))?;
    let exporter = {
        let mut inner = inner;
        inner.set_shared_runtime(runtime.clone());
        // The exporter's own workers must not restart in a forked child. dd-trace-py rebuilds
        // this buffer, and the exporter with it, from the post-fork hook, so a restart here would
        // duplicate workers and run libdatadog's reset path for nothing. See APMSP-3846.
        inner.set_restart_after_fork(false);
        inner
            .build::<NativeCapabilities>()
            .map_err(|err| PyValueError::new_err(format!("Builder {err}")))?
    };

    let mut config = TraceBufferConfig::new();
    if let Some(max) = max_buffered_bytes {
        config = config.max_buffered_bytes(max);
    }
    if let Some(threshold) = flush_threshold_bytes {
        config = config.flush_threshold_bytes(threshold);
    }
    if let Some(interval) = max_flush_interval_ns {
        config = config.max_flush_interval(Duration::from_nanos(interval));
    }
    // Synchronous export makes `send_chunk` block until the worker has exported the batch. A
    // caller that can be frozen or killed right after a span finishes needs it, because nothing
    // else guarantees delivery: serverless hosts stop the process between requests.
    if synchronous_export {
        config = config
            .synchronous_export(true)
            .synchronous_export_timeout(synchronous_export_timeout_ns.map(Duration::from_nanos));
    }
    Ok((runtime, exporter, config))
}

/// Collect the finished spans of the Python iterable, leniently.
///
/// `spans` is any iterable: `SpanAggregator.on_span_finish` forwards whatever a user's
/// `TraceProcessor.process_trace` returned. A non-`SpanData` item and a span some other frame
/// still borrows are skipped and counted, and an iterable that raises part way through stops the
/// collection with what is already read, so the rest of the trace is not lost with the whole
/// chunk. A non-iterable is an error.
fn collect_finished_spans<'py>(
    spans: &Bound<'py, PyAny>,
) -> Result<(Vec<PyRef<'py, SpanData>>, usize), String> {
    let Ok(items) = spans.try_iter() else {
        return Err("spans is not iterable".to_string());
    };
    // `len` fails on a generator, and the trace then grows by reallocation.
    let mut out: Vec<PyRef<'_, SpanData>> = Vec::with_capacity(spans.len().unwrap_or(0));
    let mut skipped: usize = 0;
    for item in items {
        let Ok(item) = item else {
            skipped += 1;
            break;
        };
        let Ok(span) = item.cast::<SpanData>() else {
            skipped += 1;
            continue;
        };
        // A span that some other frame still borrows mutably would make `borrow` panic, and a
        // panic reaches Python as a PanicException that `except Exception` does not catch.
        let Ok(span) = span.try_borrow() else {
            skipped += 1;
            continue;
        };
        out.push(span);
    }
    Ok((out, skipped))
}

/// Extract the trace-level origin, leniently.
///
/// `Context.dd_origin` does not validate what it stores, so it can hold any object, and a typed
/// parameter would make PyO3 raise from the argument layer before the write body runs. Drop a
/// non-string origin instead.
fn extract_origin(dd_origin: Option<&Bound<'_, PyAny>>) -> Option<PyBackedString> {
    dd_origin
        .filter(|o| !o.is_none())
        .and_then(|o| o.extract::<PyBackedString>().ok())
}

/// A bounded queue of v0.4 wire-span chunks drained by a libdatadog worker.
#[pyclass(name = "TraceBuffer", frozen, module = "ddtrace.internal._native")]
pub struct TraceBufferPy {
    core: BufferCore<PyChunk>,
}

#[pymethods]
impl TraceBufferPy {
    /// Consume `builder` and start a v0.4 buffer with its own worker.
    ///
    /// The builder cannot be reused, the same as after `build`.
    ///
    /// The v1 buffer is [`TraceBufferV1Py`]; everything else about this one matches it.
    #[new]
    #[pyo3(signature = (
        builder,
        shared_runtime,
        max_buffered_bytes = None,
        flush_threshold_bytes = None,
        max_flush_interval_ns = None,
        synchronous_export = false,
        synchronous_export_timeout_ns = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        builder: PyRefMut<'_, TraceExporterBuilderPy>,
        shared_runtime: PyRef<'_, SharedRuntimePy>,
        max_buffered_bytes: Option<usize>,
        flush_threshold_bytes: Option<usize>,
        max_flush_interval_ns: Option<u64>,
        synchronous_export: bool,
        synchronous_export_timeout_ns: Option<u64>,
    ) -> PyResult<Self> {
        let (runtime, exporter, config) = build_exporter_and_config(
            builder,
            &shared_runtime,
            max_buffered_bytes,
            flush_threshold_bytes,
            max_flush_interval_ns,
            synchronous_export,
            synchronous_export_timeout_ns,
        )?;
        let core = BufferCore::spawn(runtime, exporter, config, |exporter, discarding| {
            Box::new(SpanExport {
                exporter,
                discarding,
            })
        })?;
        Ok(Self { core })
    }

    /// Project `spans` into v0.4 wire spans and enqueue them as one trace chunk.
    ///
    /// Returns None when the buffer accepted every span, and otherwise a reason. This method never
    /// raises: `Span.finish()` calls it on an application thread inside a `with tracer.trace(...)`
    /// block, where an exception would escape into user code.
    ///
    /// `dd_origin` is the trace-level origin, injected as `_dd.origin` into every span's meta.
    ///
    /// `spans` is any iterable. A typed parameter would make PyO3 raise from the argument layer, and
    /// the caller has no list to promise: `SpanAggregator.on_span_finish` forwards whatever a user's
    /// `TraceProcessor.process_trace` returned.
    #[pyo3(signature = (spans, dd_origin = None))]
    fn write(
        &self,
        py: Python<'_>,
        spans: &Bound<'_, PyAny>,
        dd_origin: Option<&Bound<'_, PyAny>>,
    ) -> Option<String> {
        let dd_origin = extract_origin(dd_origin);
        let (spans, skipped) = match collect_finished_spans(spans) {
            Ok(collected) => collected,
            Err(reason) => return Some(reason),
        };
        let chunk: PyChunk = spans
            .iter()
            .map(|span| build_wire_span(py, span, dd_origin.as_ref()))
            .collect();
        self.core.write_chunk(py, chunk, skipped)
    }

    /// Ask the worker to export what is buffered. Returns before the export completes.
    fn force_flush(&self, py: Python<'_>) -> PyResult<()> {
        self.core.force_flush(py)
    }

    /// Flush what is buffered and block until the worker exports it, or until `timeout_ns`
    /// elapses.
    ///
    /// `timeout_ns` of 0 only triggers the flush, the same as `force_flush`: libdatadog's own
    /// zero-timeout wait would report `TimedOut` for a flush that a moment later still succeeds,
    /// which a caller could mistake for lost data.
    ///
    /// This leaves the buffer usable: a later call can flush again.
    ///
    /// # Errors
    /// * `TimedOut` -- the export did not finish in time. The data is still queued, and the
    ///   worker keeps trying to export it.
    /// * `AlreadyClosed` -- the buffer no longer accepts chunks, or a concurrent close ended
    ///   the wait. The shutdown drain can still export the data that was buffered.
    fn flush(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.core.flush(py, timeout_ns)
    }

    /// Flush what is buffered, stop the worker, and shut the exporter down, within `timeout_ns`.
    ///
    /// The budget splits across three network-bound steps: flushing the current batch, stopping
    /// the worker (which waits out an export already in flight), and shutting the exporter's own
    /// workers down. A step that runs over gives up only its own wait, not the caller's whole
    /// budget, so this returns close to `timeout_ns` even against an agent that never answers.
    ///
    /// A second call is a no-op. It returns at once, even while the first call still flushes. A caller
    /// that races another shutdown, for example atexit against recreate, can therefore see the
    /// shutdown as done before the final export ends.
    fn shutdown(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.core.shutdown(py, timeout_ns)
    }

    /// Stop the worker and drop whatever the buffer still queues, without exporting it.
    ///
    /// The worker drains and exports its queue when it stops, and `TraceExporter::shutdown` sends
    /// the client-side stats a final time, so neither may run when the queued data must never reach
    /// the intake. The export hook drops its chunks once `discarding` is set, and the exporter is
    /// dropped without that call, which leaves its workers registered on the runtime until the
    /// runtime shuts down.
    ///
    /// A batch the worker already took, and an export in flight, still complete: stopping the worker
    /// waits for them.
    fn discard(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.core.discard(py, timeout_ns)
    }

    /// Replace the custom resource attributes of subsequent OTLP trace exports.
    ///
    /// Does nothing after `shutdown` or `discard`: the exporter no longer exists then.
    fn set_otlp_resource_attributes(&self, attributes: BTreeMap<String, String>) {
        self.core.set_otlp_resource_attributes(attributes)
    }

    /// Report the exporter's `trace_api.*` health metrics through an externally-owned telemetry
    /// worker.
    ///
    /// The telemetry writer can announce a worker change after `shutdown`. The exporter no longer
    /// exists then, so this method does nothing.
    #[pyo3(signature = (worker=None))]
    fn set_telemetry_handle(
        &self,
        worker: Option<PyRef<'_, crate::telemetry::TelemetryWorkerPy>>,
    ) -> PyResult<()> {
        self.core.set_telemetry_handle(worker)
    }

    /// Take the body of the most recent changed agent response, leaving the slot empty.
    fn take_agent_response(&self) -> Option<String> {
        self.core.take_agent_response()
    }
}

/// The v1 twin of [`TraceBufferPy`]: `write()` projects each finished trace into one v1 wire
/// chunk, and the worker exports the buffered chunks in that format. The lifecycle, the byte
/// bounds and the drop policy match the v0.4 buffer.
#[pyclass(name = "TraceBufferV1", frozen, module = "ddtrace.internal._native")]
pub struct TraceBufferV1Py {
    core: BufferCore<PyChunkV1>,
}

#[pymethods]
impl TraceBufferV1Py {
    /// Consume `builder` and start a v1 buffer with its own worker.
    ///
    /// The builder must carry the v1 output format, which the Python writer sets. The builder
    /// cannot be reused, the same as after `build`.
    #[new]
    #[pyo3(signature = (
        builder,
        shared_runtime,
        max_buffered_bytes = None,
        flush_threshold_bytes = None,
        max_flush_interval_ns = None,
        synchronous_export = false,
        synchronous_export_timeout_ns = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        builder: PyRefMut<'_, TraceExporterBuilderPy>,
        shared_runtime: PyRef<'_, SharedRuntimePy>,
        max_buffered_bytes: Option<usize>,
        flush_threshold_bytes: Option<usize>,
        max_flush_interval_ns: Option<u64>,
        synchronous_export: bool,
        synchronous_export_timeout_ns: Option<u64>,
    ) -> PyResult<Self> {
        let (runtime, exporter, config) = build_exporter_and_config(
            builder,
            &shared_runtime,
            max_buffered_bytes,
            flush_threshold_bytes,
            max_flush_interval_ns,
            synchronous_export,
            synchronous_export_timeout_ns,
        )?;
        let core = BufferCore::spawn(runtime, exporter, config, |exporter, discarding| {
            Box::new(SpanExportV1 {
                exporter,
                discarding,
            })
        })?;
        Ok(Self { core })
    }

    /// Project `spans` into one v1 trace chunk and enqueue it. The chunk carries the trace-level
    /// `dd_origin` at its own level. The rest of the contract matches `TraceBuffer.write`.
    #[pyo3(signature = (spans, dd_origin = None))]
    fn write(
        &self,
        py: Python<'_>,
        spans: &Bound<'_, PyAny>,
        dd_origin: Option<&Bound<'_, PyAny>>,
    ) -> Option<String> {
        let dd_origin = extract_origin(dd_origin);
        let (spans, skipped) = match collect_finished_spans(spans) {
            Ok(collected) => collected,
            Err(reason) => return Some(reason),
        };
        let chunk = build_wire_chunk_v1(py, &spans, dd_origin.as_ref());
        self.core.write_chunk(py, chunk, skipped)
    }

    /// Ask the worker to export what is buffered. Returns before the export completes.
    fn force_flush(&self, py: Python<'_>) -> PyResult<()> {
        self.core.force_flush(py)
    }

    /// Flush what is buffered and block until the worker exports it, or until `timeout_ns`
    /// elapses. See `TraceBuffer.flush` for the full contract.
    fn flush(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.core.flush(py, timeout_ns)
    }

    /// Flush what is buffered, stop the worker, and shut the exporter down, within `timeout_ns`.
    /// See `TraceBuffer.shutdown` for the full contract.
    fn shutdown(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.core.shutdown(py, timeout_ns)
    }

    /// Stop the worker and drop whatever the buffer still queues, without exporting it. See
    /// `TraceBuffer.discard` for the full contract.
    fn discard(&self, py: Python<'_>, timeout_ns: u64) -> PyResult<()> {
        self.core.discard(py, timeout_ns)
    }

    /// Replace the custom resource attributes of subsequent OTLP trace exports. See
    /// `TraceBuffer.set_otlp_resource_attributes` for the full contract.
    fn set_otlp_resource_attributes(&self, attributes: BTreeMap<String, String>) {
        self.core.set_otlp_resource_attributes(attributes)
    }

    /// Report the exporter's `trace_api.*` health metrics through an externally-owned telemetry
    /// worker. See `TraceBuffer.set_telemetry_handle` for the full contract.
    #[pyo3(signature = (worker=None))]
    fn set_telemetry_handle(
        &self,
        worker: Option<PyRef<'_, crate::telemetry::TelemetryWorkerPy>>,
    ) -> PyResult<()> {
        self.core.set_telemetry_handle(worker)
    }

    /// Take the body of the most recent changed agent response, leaving the slot empty.
    fn take_agent_response(&self) -> Option<String> {
        self.core.take_agent_response()
    }
}
