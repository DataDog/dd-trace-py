"""Instance-owned evaluation without a source, polling, or automatic tracking."""

import time
from typing import Any
from typing import Optional
from typing import Sequence
from typing import TypeVar
from typing import cast

from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEventDetails
from openfeature.exception import ErrorCode
from openfeature.flag_evaluation import FlagResolutionDetails
from openfeature.flag_evaluation import Reason
from openfeature.hook import Hook
from openfeature.provider import AbstractProvider
from openfeature.provider import Metadata

from ddtrace.internal import forksafe
from ddtrace.internal.native._native import ffe
from ddtrace.internal.openfeature._configuration import FlagsConfiguration
from ddtrace.internal.openfeature._exposure_decision import FlagMetadata
from ddtrace.internal.openfeature._flageval_metrics import METADATA_ALLOCATION_KEY
from ddtrace.internal.openfeature._flagevaluation_writer import EVAL_TIMESTAMP_METADATA_KEY
from ddtrace.internal.openfeature._flagevaluation_writer import METADATA_OBSERVE_FULL_EVALUATION_DATA
from ddtrace.internal.openfeature._native import resolve_flag
from ddtrace.internal.openfeature._precomputed_configuration import PrecomputedConfiguration
from ddtrace.internal.openfeature._precomputed_evaluation import matches_precomputed
from ddtrace.internal.openfeature._precomputed_evaluation import resolve_precomputed
from ddtrace.internal.openfeature._span_enrichment import METADATA_DO_LOG
from ddtrace.internal.openfeature._span_enrichment import METADATA_SERIAL_ID
from ddtrace.internal.openfeature._split_features import add_split_features


T = TypeVar("T")
_REASONS = (
    (ffe.Reason.Static, Reason.STATIC),
    (ffe.Reason.Default, Reason.DEFAULT),
    (ffe.Reason.TargetingMatch, Reason.TARGETING_MATCH),
    (ffe.Reason.Split, Reason.SPLIT),
    (ffe.Reason.Disabled, Reason.DISABLED),
    (ffe.Reason.Cached, Reason.CACHED),
    (ffe.Reason.Stale, Reason.STALE),
)
_ERRORS = (
    (ffe.ErrorCode.TypeMismatch, ErrorCode.TYPE_MISMATCH),
    (ffe.ErrorCode.ParseError, ErrorCode.PARSE_ERROR),
    (ffe.ErrorCode.FlagNotFound, ErrorCode.FLAG_NOT_FOUND),
    (ffe.ErrorCode.TargetingKeyMissing, ErrorCode.TARGETING_KEY_MISSING),
    (ffe.ErrorCode.InvalidContext, ErrorCode.INVALID_CONTEXT),
    (ffe.ErrorCode.ProviderNotReady, ErrorCode.PROVIDER_NOT_READY),
)


class DatadogCoreProvider(AbstractProvider):
    """Evaluate a local configuration with no automatic fetching or event tracking.

    :param configuration: Parsed rules, precomputed assignments, or both.
    :param hooks: Explicit provider-scoped OpenFeature hooks. Their lifecycle
        remains owned by the caller, including after provider shutdown.
    """

    def __init__(self, configuration: FlagsConfiguration, *, hooks: Optional[Sequence[Hook]] = None) -> None:
        super().__init__()
        self._validate(configuration)
        self._lock = forksafe.RLock()
        self._configuration: Optional[FlagsConfiguration] = configuration
        self._hooks = list(hooks or ())

    @staticmethod
    def _validate(configuration: FlagsConfiguration) -> None:
        if isinstance(configuration, FlagsConfiguration):
            if isinstance(configuration.precomputed, PrecomputedConfiguration):
                return
            if configuration.rules is not None and isinstance(configuration.rules._native, ffe.Configuration):
                return
        raise ValueError("A decoded rules or precomputed configuration is required")

    def get_metadata(self) -> Metadata:
        return Metadata(name="Datadog Core")

    def get_provider_hooks(self) -> list[Hook]:
        return list(self._hooks)

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        self.get_configuration()

    def get_configuration(self) -> FlagsConfiguration:
        """Return the active immutable configuration.

        :raises RuntimeError: After the provider has shut down.
        """
        with self._lock:
            if self._configuration is None:
                raise RuntimeError("The core provider has shut down")
            return self._configuration

    def set_configuration(self, configuration: FlagsConfiguration) -> None:
        """Validate then replace the active configuration and notify observers.

        :raises ValueError: If no supported decoded capability is present. The active
            configuration remains unchanged.
        :raises RuntimeError: After the provider has shut down.
        """
        self._validate(configuration)
        with self._lock:
            if self._configuration is None:
                raise RuntimeError("The core provider has shut down")
            self._configuration = configuration
        self.emit_provider_configuration_changed(ProviderEventDetails())

    def shutdown(self) -> None:
        with self._lock:
            self._configuration = None

    def resolve_boolean_details(
        self, flag_key: str, default_value: bool, evaluation_context: Optional[EvaluationContext] = None
    ) -> FlagResolutionDetails[bool]:
        return self._resolve(flag_key, default_value, evaluation_context, ffe.FlagType.Boolean)

    def resolve_string_details(
        self, flag_key: str, default_value: str, evaluation_context: Optional[EvaluationContext] = None
    ) -> FlagResolutionDetails[str]:
        return self._resolve(flag_key, default_value, evaluation_context, ffe.FlagType.String)

    def resolve_integer_details(
        self, flag_key: str, default_value: int, evaluation_context: Optional[EvaluationContext] = None
    ) -> FlagResolutionDetails[int]:
        return self._resolve(flag_key, default_value, evaluation_context, ffe.FlagType.Integer)

    def resolve_float_details(
        self, flag_key: str, default_value: float, evaluation_context: Optional[EvaluationContext] = None
    ) -> FlagResolutionDetails[float]:
        return self._resolve(flag_key, default_value, evaluation_context, ffe.FlagType.Float)

    def resolve_object_details(
        self, flag_key: str, default_value: Any, evaluation_context: Optional[EvaluationContext] = None
    ) -> FlagResolutionDetails[Any]:
        return self._resolve(flag_key, default_value, evaluation_context, ffe.FlagType.Object)

    def _resolve(
        self, key: str, default: T, context: Optional[EvaluationContext], expected: ffe.FlagType
    ) -> FlagResolutionDetails[T]:
        metadata = FlagMetadata()
        metadata[EVAL_TIMESTAMP_METADATA_KEY] = int(time.time() * 1000)
        metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] = False
        metadata._dd_evaluation_context = context
        try:
            configuration = self.get_configuration()
        except RuntimeError:
            return FlagResolutionDetails(
                value=default,
                reason=Reason.ERROR,
                error_code=ErrorCode.PROVIDER_NOT_READY,
                error_message="The core provider has shut down",
                flag_metadata=metadata,
            )
        rules = configuration.rules
        precomputed = configuration.precomputed
        if precomputed is not None:
            if matches_precomputed(precomputed, context):
                return resolve_precomputed(precomputed, key, default, expected, metadata)
            if rules is None:
                return FlagResolutionDetails(
                    value=default,
                    reason=Reason.ERROR,
                    error_code=ErrorCode.INVALID_CONTEXT,
                    error_message=(
                        "Precomputed configuration does not match the context or experimentation opt-out policy"
                    ),
                    flag_metadata=metadata,
                )
        if rules is None:
            return FlagResolutionDetails(
                value=default,
                reason=Reason.ERROR,
                error_code=ErrorCode.PROVIDER_NOT_READY,
                error_message="No usable configuration is available",
                flag_metadata=metadata,
            )
        metadata._dd_configuration_identity = rules._identity
        metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] = rules._native.observe_full_evaluation_data is True
        try:
            result = resolve_flag(rules._native, key, context, expected)
            if result is None:
                raise ValueError()
            if result.error_code is not None:
                code = next((code for native, code in _ERRORS if native == result.error_code), ErrorCode.GENERAL)
                return FlagResolutionDetails(
                    value=default,
                    reason=Reason.ERROR,
                    error_code=code,
                    error_message="Flag evaluation failed: " + code.value,
                    flag_metadata=metadata,
                )
            reason = next((reason for native, reason in _REASONS if native == result.reason), Reason.UNKNOWN)
            if result.allocation_key is not None:
                metadata[METADATA_ALLOCATION_KEY] = result.allocation_key
            metadata[METADATA_DO_LOG] = result.do_log
            if result.serial_id is not None:
                metadata[METADATA_SERIAL_ID] = result.serial_id
            add_split_features(metadata, result.features)
            return FlagResolutionDetails(
                value=cast(T, result.value) if result.variant is not None else default,
                variant=result.variant,
                reason=reason,
                flag_metadata=metadata,
            )
        except Exception:
            return FlagResolutionDetails(
                value=default,
                reason=Reason.ERROR,
                error_code=ErrorCode.GENERAL,
                error_message="Flag evaluation failed",
                flag_metadata=metadata,
            )
