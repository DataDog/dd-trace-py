use libdd_config_core::{
    AliasOrder, ConfigSchema, Entry, InputValue, Layer, Number, Origin, ParsePolicy, Resolution,
    ResolveInputs, TransformRegistry, Value,
};
#[cfg(target_os = "linux")]
use libdd_library_config::tracer_metadata::ThreadLocalMetadata;
use libdd_library_config::{
    tracer_metadata::{store_tracer_metadata, AnonymousFileHandle, TracerMetadata},
    Configurator, ProcessInfo,
};
use pyo3::exceptions::{PyException, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};
use pyo3::IntoPyObjectExt;

type StartupEntries<'py> = Vec<(String, Bound<'py, PyAny>, Option<String>)>;
type StartupSnapshot<'py> = (Bound<'py, PyDict>, Bound<'py, PyDict>);

fn origin_name(origin: Origin) -> &'static str {
    match origin {
        Origin::Default => "default",
        Origin::LocalStableConfig => "local_stable_config",
        Origin::EnvVar => "env_var",
        Origin::OtelEnvVar => "otel_env_var",
        Origin::FleetStableConfig => "fleet_stable_config",
        Origin::Code => "code",
        Origin::RemoteConfig => "remote_config",
    }
}

fn startup_input(value: &Bound<'_, PyAny>) -> PyResult<InputValue> {
    if let Ok(string) = value.cast::<PyString>() {
        return Ok(InputValue::Raw(string.to_str()?.to_owned()));
    }
    let value = if value.is_instance_of::<PyBool>() {
        Value::Boolean(value.extract()?)
    } else if value.is_instance_of::<PyInt>() {
        Value::Number(Number::Integer(value.extract()?))
    } else if value.is_instance_of::<PyFloat>() {
        let number = Number::from_float(value.extract()?)
            .ok_or_else(|| PyValueError::new_err("NaN is not a configuration value"))?;
        Value::Number(number)
    } else {
        return Err(PyTypeError::new_err("expected a startup configuration scalar"));
    };
    Ok(InputValue::Typed(value))
}

fn startup_value(py: Python<'_>, value: &Value) -> PyResult<Py<PyAny>> {
    match value {
        Value::Boolean(value) => value.into_py_any(py),
        Value::Number(Number::Integer(value)) => value.into_py_any(py),
        Value::Number(number) => number.as_float().into_py_any(py),
        Value::String(value) => value.as_str().into_py_any(py),
        _ => Err(PyValueError::new_err("expected a startup configuration scalar")),
    }
}

#[pyclass(frozen, module = "ddtrace.internal.native._native")]
pub struct StartupConfigSchema(ConfigSchema);

#[pymethods]
impl StartupConfigSchema {
    #[new]
    fn new(manifest: &str) -> PyResult<Self> {
        ConfigSchema::from_bytes(
            manifest.as_bytes(),
            ParsePolicy::default(),
            &TransformRegistry::with_builtins(),
        )
        .map(Self)
        .map_err(|error| PyValueError::new_err(error.to_string()))
    }

    #[pyo3(signature = (layers, report_sources, *, skip_defaults = false))]
    fn resolve<'py>(
        &self,
        py: Python<'py>,
        layers: Vec<(String, StartupEntries<'py>)>,
        report_sources: bool,
        skip_defaults: bool,
    ) -> PyResult<StartupSnapshot<'py>> {
        let mut inputs = ResolveInputs {
            layers: Vec::with_capacity(layers.len()),
            report_sources,
            skip_defaults,
        };
        for (source, values) in layers {
            let origin = [
                Origin::LocalStableConfig,
                Origin::EnvVar,
                Origin::FleetStableConfig,
                Origin::Code,
            ]
            .into_iter()
            .find(|origin| origin_name(*origin) == source)
            .ok_or_else(|| PyValueError::new_err("unknown startup configuration source"))?;
            let mut entries = Vec::with_capacity(values.len());
            for (name, value, config_id) in values {
                entries.push(Entry {
                    name,
                    value: startup_input(&value)?,
                    config_id,
                });
            }
            inputs.layers.push(Layer {
                origin,
                entries,
                skip_empty: false,
                alias_order: AliasOrder::AsProvided,
            });
        }

        let Resolution::Complete(snapshot) = self
            .0
            .resolve(inputs)
            .map_err(|error| PyValueError::new_err(error.to_string()))?
        else {
            return Err(PyValueError::new_err(
                "startup configuration requires a host transformer",
            ));
        };
        let settings = PyDict::new(py);
        for setting in snapshot.settings() {
            if let Some(resolved) = setting.resolved {
                let value = startup_value(py, &resolved.value)?;
                settings.set_item(setting.property, (value, origin_name(resolved.origin)))?;
            } else if !skip_defaults {
                settings.set_item(setting.property, py.None())?;
            }
        }
        let sources = PyDict::new(py);
        for event in snapshot.source_events() {
            if let Some(value) = &event.value {
                let name = PyString::new(py, event.name.as_str());
                let source = (
                    startup_value(py, value)?,
                    origin_name(event.origin),
                    event.config_id.as_deref(),
                );
                if let Some(events) = sources.get_item(&name)? {
                    events.cast::<PyList>()?.append(source)?;
                } else {
                    sources.set_item(name, PyList::new(py, [source])?)?;
                }
            }
        }
        Ok((settings, sources))
    }
}

#[pyclass(name = "PyConfigurator", module = "ddtrace.internal.native._native")]
pub struct PyConfigurator {
    configurator: Box<Configurator>,
    local_file: String,
    fleet_file: String,
}

#[pymethods]
impl PyConfigurator {
    #[new]
    pub fn new(debug_logs: bool) -> Self {
        PyConfigurator {
            configurator: Box::new(Configurator::new(debug_logs)),
            fleet_file: Configurator::FLEET_STABLE_CONFIGURATION_PATH.to_string(),
            local_file: Configurator::LOCAL_STABLE_CONFIGURATION_PATH.to_string(),
        }
    }

    pub fn set_local_file_override(&mut self, file: String) -> PyResult<()> {
        self.local_file = file;
        Ok(())
    }

    pub fn set_managed_file_override(&mut self, file: String) -> PyResult<()> {
        self.fleet_file = file;
        Ok(())
    }

    pub fn get_configuration(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let res_config = self.configurator.get_config_from_file(
            self.local_file.as_ref(),
            self.fleet_file.as_ref(),
            &ProcessInfo::detect_global("python".to_string()),
        );
        match res_config {
            libdd_library_config::LoggedResult::Ok(config, logs) => {
                // Previously, `libdatadog` printed debug logs to stderr. However,
                // in v21.0.0, we changed the behavior to buffer them and return
                // them in the logs returned by this `LoggedResult`.
                for log_msg in logs.iter() {
                    eprintln!("{}", log_msg);
                }
                let list = PyList::empty(py);
                for c in config.iter() {
                    let dict = PyDict::new(py);
                    dict.set_item("name", c.name.to_string().to_owned())?;
                    dict.set_item("value", c.value.clone())?;
                    dict.set_item("source", c.source.to_str().to_owned())?;
                    dict.set_item("config_id", c.config_id.as_deref().unwrap_or("").to_owned())?;
                    list.append(dict)?;
                }
                Ok(list.into())
            }
            libdd_library_config::LoggedResult::Err(e) => {
                let err_msg = format!("Failed to get configuration: {e:?}");
                Err(PyException::new_err(err_msg))
            }
        }
    }
}

#[pyclass(name = "PyTracerMetadata", module = "ddtrace.internal.native._native")]
pub struct PyTracerMetadata {
    pub runtime_id: Option<String>,
    pub tracer_version: String,
    pub hostname: String,
    pub service_name: Option<String>,
    pub service_env: Option<String>,
    pub service_version: Option<String>,
    pub process_tags: Option<String>,
    pub container_id: Option<String>,
}

#[pymethods]
impl PyTracerMetadata {
    #[new]
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        runtime_id: Option<String>,
        tracer_version: String,
        hostname: String,
        service_name: Option<String>,
        service_env: Option<String>,
        service_version: Option<String>,
        process_tags: Option<String>,
        container_id: Option<String>,
    ) -> Self {
        PyTracerMetadata {
            runtime_id,
            tracer_version,
            hostname,
            service_name,
            service_env,
            service_version,
            process_tags,
            container_id,
        }
    }
}

#[pyclass(
    name = "PyAnonymousFileHandle",
    module = "ddtrace.internal.native._native"
)]
#[allow(dead_code)]
pub struct PyAnonymousFileHandle {
    internal: AnonymousFileHandle,
}

#[pyfunction]
#[allow(dead_code)]
pub fn store_metadata(data: &PyTracerMetadata) -> PyResult<PyAnonymousFileHandle> {
    let metadata = TracerMetadata {
        schema_version: 1,
        runtime_id: data.runtime_id.clone(),
        tracer_language: String::from("python"),
        tracer_version: data.tracer_version.clone(),
        hostname: data.hostname.clone(),
        service_name: data.service_name.clone(),
        service_env: data.service_env.clone(),
        service_version: data.service_version.clone(),
        process_tags: data.process_tags.clone(),
        container_id: data.container_id.clone(),
        #[cfg(target_os = "linux")]
        threadlocal_metadata: Some(ThreadLocalMetadata {
            attribute_keys: vec![],
            schema_version: None,
            extra_attributes: vec![],
        }),
    };

    let res = store_tracer_metadata(&metadata);
    match res {
        Ok(handle) => Ok(PyAnonymousFileHandle { internal: handle }),
        Err(e) => {
            let err_msg = format!("Failed to store the tracer configuration: {e:?}");
            Err(PyException::new_err(err_msg))
        }
    }
}
