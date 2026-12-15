// FFE (Feature Flagging and Experimentation) module.

use pyo3::pymodule;

#[pymodule]
pub mod ffe {
    use std::collections::HashMap;
    use std::sync::Arc;

    use pyo3::{exceptions::PyValueError, prelude::*, types::PyTuple};
    use tracing::debug;

    use libdd_ffe::rules_based as ffe;
    use libdd_ffe::rules_based::{
        get_assignment, now, AssignmentReason, AssignmentValue, Configuration, EvaluationContext,
        EvaluationError, Feature, Str, UniversalFlagConfig,
    };

    /// UFC extensions supported by both the linked evaluator and this binding.
    /// Only add a token after its evaluation semantics, error propagation, and
    /// exposure reporting are supported. The binding does not expose prerequisite
    /// evaluations yet, so transports must not advertise dependent-flag support.
    #[pyfunction]
    fn get_evaluator_capabilities() -> Vec<&'static str> {
        Vec::new()
    }

    #[pyclass(frozen)]
    #[pyo3(name = "Configuration")]
    struct FfeConfiguration {
        inner: Configuration,
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    #[pyclass(eq, eq_int, from_py_object)]
    enum FlagType {
        String,
        Integer,
        Float,
        Boolean,
        Object,
    }

    #[pyclass(frozen)]
    struct ResolutionDetails {
        #[pyo3(get)]
        value: Option<AssignmentValue>,
        #[pyo3(get)]
        error_code: Option<ErrorCode>,
        #[pyo3(get)]
        error_message: Option<Str>,
        #[pyo3(get)]
        reason: Option<Reason>,
        #[pyo3(get)]
        variant: Option<Str>,
        #[pyo3(get)]
        allocation_key: Option<Str>,
        #[pyo3(get)]
        flag_metadata: HashMap<Str, Str>,
        #[pyo3(get)]
        do_log: bool,
        // Serial id of the selected split, surfaced for APM span enrichment
        // (DD_EXPERIMENTAL_FLAGGING_PROVIDER_SPAN_ENRICHMENT_ENABLED). Threaded
        // into the provider flag_metadata as __dd_split_serial_id. The libdatadog
        // assignment field is Option<i32>; cast to i64 to match the Python stub.
        #[pyo3(get)]
        serial_id: Option<i64>,
        features: Option<Arc<[Feature]>>,
    }

    type AssignmentBatch = (i64, Vec<(String, &'static str, ResolutionDetails)>);

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    #[pyclass(eq, eq_int)]
    enum Reason {
        Static,
        Default,
        TargetingMatch,
        Split,
        Cached,
        Disabled,
        Unknown,
        Stale,
        Error,
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    #[pyclass(eq, eq_int)]
    enum ErrorCode {
        /// The type of the flag value does not match the expected type.
        TypeMismatch,
        /// An error occured during parsing configuration.
        ParseError,
        /// Flog is disabled or not found.
        FlagNotFound,
        TargetingKeyMissing,
        InvalidContext,
        ProviderNotReady,
        /// Catch-all / unknown error.
        General,
    }

    #[pymethods]
    impl FfeConfiguration {
        /// Process feature flag configuration rules.
        ///
        /// This function receives raw bytes containing the configuration data from Remote Configuration
        /// and creates `FfeConfiguration` that can be used to evaluate feature flags..
        ///
        /// # Arguments
        /// * `config_bytes` - Raw bytes containing the configuration data
        #[new]
        fn new(config_bytes: Vec<u8>) -> PyResult<FfeConfiguration> {
            debug!(
                "Processing FFE configuration, size: {} bytes",
                config_bytes.len()
            );

            let configuration = Configuration::from_server_response(
                UniversalFlagConfig::from_json(config_bytes).map_err(|err| {
                    debug!("Failed to parse FFE configuration: {err}");
                    PyValueError::new_err(format!("failed to parse configuration: {err}"))
                })?,
            );

            Ok(FfeConfiguration {
                inner: configuration,
            })
        }

        #[staticmethod]
        fn from_protobuf(config_bytes: Vec<u8>) -> PyResult<FfeConfiguration> {
            let flags = UniversalFlagConfig::from_protobuf(&config_bytes)
                .map_err(|_| PyValueError::new_err("invalid protobuf rules response"))?;
            Ok(FfeConfiguration {
                inner: Configuration::from_server_response(flags),
            })
        }

        #[getter]
        fn observe_full_evaluation_data(&self) -> bool {
            self.inner.observe_full_evaluation_data()
        }

        #[getter]
        fn semantic_configuration(&self) -> PyResult<String> {
            let response = self
                .inner
                .get_flags_configuration()
                .ok_or_else(|| PyValueError::new_err("missing rules configuration"))?;
            let mut value: serde_json::Value = serde_json::from_slice(&response)
                .map_err(|_| PyValueError::new_err("invalid rules configuration"))?;
            // Build timestamps do not change evaluation semantics or exposure identity.
            if let Some(object) = value.as_object_mut() {
                object.remove("createdAt");
            }
            value.sort_all_objects();
            serde_json::to_string(&value)
                .map_err(|_| PyValueError::new_err("invalid rules configuration"))
        }

        #[getter]
        fn flag_keys(&self) -> Vec<String> {
            let mut keys: Vec<_> = self.inner.flag_keys().map(ToString::to_string).collect();
            keys.sort();
            keys
        }

        #[getter]
        fn environment(&self) -> &str {
            self.inner.environment()
        }

        /// Resolve selected keys against one configuration and evaluation instant.
        fn resolve_assignments(
            &self,
            context: Bound<'_, PyAny>,
            flag_keys: Vec<String>,
        ) -> PyResult<AssignmentBatch> {
            let context = context
                .extract::<EvaluationContext>()
                .map_err(|_| PyValueError::new_err("invalid precomputation context"))?;
            let instant = now();
            let results = flag_keys
                .into_iter()
                .map(|key| {
                    match get_assignment(
                        Some(&self.inner),
                        &key,
                        &context,
                        ffe::ExpectedFlagType::Any,
                        instant,
                    ) {
                        Ok(assignment) => {
                            let kind = match &assignment.value {
                                AssignmentValue::String(_) => "string",
                                AssignmentValue::Integer(_) => "integer",
                                AssignmentValue::Float(_) => "number",
                                AssignmentValue::Boolean(_) => "boolean",
                                AssignmentValue::Json { .. } => "object",
                            };
                            (key, kind, assignment.into())
                        }
                        Err(error) => (key, "", error.into()),
                    }
                })
                .collect();
            Ok((instant.timestamp_millis(), results))
        }

        fn resolve_value<'py>(
            &self,
            flag_key: &str,
            expected_type: FlagType,
            context: Bound<'py, PyAny>,
        ) -> PyResult<ResolutionDetails> {
            let context = match context.extract::<EvaluationContext>() {
                Ok(context) => context,
                Err(err) => {
                    return Ok(ResolutionDetails::error(
                        ErrorCode::InvalidContext,
                        err.to_string(),
                    ))
                }
            };

            let assignment = get_assignment(
                Some(&self.inner),
                flag_key,
                &context,
                expected_type.into(),
                now(),
            );

            let result = match assignment {
                Ok(assignment) => assignment.into(),
                Err(err) => err.into(),
            };

            Ok(result)
        }
    }

    #[pymethods]
    impl ResolutionDetails {
        /// Features of the selected split as `(key, value, destinations)` tuples, or `None` when
        /// the split has none. Destinations are passed through unfiltered.
        #[getter]
        fn features<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyTuple>>> {
            let Some(features) = self.features.as_deref() else {
                return Ok(None);
            };
            let items = features
                .iter()
                .map(|feature| {
                    let destinations =
                        PyTuple::new(py, feature.destinations.iter().map(|d| d.as_str()))?;
                    (feature.key.as_str(), &feature.value, destinations).into_pyobject(py)
                })
                .collect::<PyResult<Vec<_>>>()?;
            PyTuple::new(py, items).map(Some)
        }
    }

    impl From<ffe::Assignment> for ResolutionDetails {
        fn from(assignment: ffe::Assignment) -> Self {
            Self {
                value: Some(assignment.value),
                error_code: None,
                error_message: None,
                reason: Some(assignment.reason.into()),
                variant: Some(assignment.variation_key),
                allocation_key: Some(assignment.allocation_key.clone()),
                flag_metadata: [("allocation_key".into(), assignment.allocation_key)]
                    .into_iter()
                    .collect(),
                do_log: assignment.do_log,
                serial_id: assignment.serial_id.map(|id| id as i64),
                features: assignment.features,
            }
        }
    }

    impl ResolutionDetails {
        fn empty(reason: impl Into<Reason>) -> ResolutionDetails {
            ResolutionDetails {
                value: None,
                error_code: None,
                error_message: None,
                reason: Some(reason.into()),
                variant: None,
                allocation_key: None,
                flag_metadata: HashMap::new(),
                do_log: false,
                serial_id: None,
                features: None,
            }
        }

        fn error(code: impl Into<ErrorCode>, message: impl Into<Str>) -> ResolutionDetails {
            ResolutionDetails {
                value: None,
                error_code: Some(code.into()),
                error_message: Some(message.into()),
                reason: Some(Reason::Error),
                variant: None,
                allocation_key: None,
                flag_metadata: HashMap::new(),
                do_log: false,
                serial_id: None,
                features: None,
            }
        }
    }

    impl From<EvaluationError> for ResolutionDetails {
        fn from(value: EvaluationError) -> ResolutionDetails {
            match value {
                EvaluationError::TypeMismatch { expected, found } => ResolutionDetails::error(
                    ErrorCode::TypeMismatch,
                    format!("type mismatch, expected={expected:?}, found={found:?}"),
                ),
                EvaluationError::ConfigurationParseError
                | EvaluationError::FlagConfigurationInvalid => {
                    ResolutionDetails::error(ErrorCode::ParseError, "configuration error")
                }
                EvaluationError::ConfigurationMissing => ResolutionDetails::error(
                    ErrorCode::ProviderNotReady,
                    "configuration is missing",
                ),
                EvaluationError::FlagUnrecognizedOrDisabled => ResolutionDetails::error(
                    ErrorCode::FlagNotFound,
                    "flag is unrecognized or disabled",
                ),
                EvaluationError::FlagDisabled => ResolutionDetails::empty(Reason::Disabled),
                EvaluationError::DefaultAllocationNull => ResolutionDetails::empty(Reason::Default),
                // libdatadog returns TargetingKeyMissing when a flag has shard-based
                // allocation but no targeting key was provided (nothing to hash).
                // See: https://github.com/DataDog/libdatadog/blob/1b7b2daf790f/datadog-ffe/src/rules_based/eval/eval_assignment.rs#L186
                EvaluationError::TargetingKeyMissing => ResolutionDetails::error(
                    ErrorCode::TargetingKeyMissing,
                    "targeting key is missing",
                ),
                err => ResolutionDetails::error(ErrorCode::General, err.to_string()),
            }
        }
    }

    impl From<FlagType> for ffe::ExpectedFlagType {
        fn from(value: FlagType) -> ffe::ExpectedFlagType {
            match value {
                FlagType::String => ffe::ExpectedFlagType::String,
                FlagType::Integer => ffe::ExpectedFlagType::Integer,
                FlagType::Float => ffe::ExpectedFlagType::Float,
                FlagType::Boolean => ffe::ExpectedFlagType::Boolean,
                FlagType::Object => ffe::ExpectedFlagType::Object,
            }
        }
    }

    impl From<AssignmentReason> for Reason {
        fn from(value: AssignmentReason) -> Self {
            match value {
                AssignmentReason::TargetingMatch => Reason::TargetingMatch,
                AssignmentReason::Split => Reason::Split,
                AssignmentReason::Static => Reason::Static,
                AssignmentReason::Default => Reason::Default,
                AssignmentReason::Unknown => Reason::Unknown,
            }
        }
    }
}
