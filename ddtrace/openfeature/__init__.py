from importlib.metadata import PackageNotFoundError
from importlib.metadata import version
import typing

from ddtrace.internal.logger import get_logger
from ddtrace.internal.openfeature._configuration import FlagsConfiguration as FlagsConfiguration
from ddtrace.internal.openfeature._configuration import configuration_from_string as configuration_from_string
from ddtrace.internal.openfeature._configuration import configuration_to_string as configuration_to_string
from ddtrace.internal.openfeature._fetch_rules import ConfigurationFetchError as ConfigurationFetchError
from ddtrace.internal.openfeature._fetch_rules import FlagSelection as FlagSelection
from ddtrace.internal.openfeature._fetch_rules import fetch_rules_configuration as fetch_rules_configuration


log = get_logger(__name__)

try:
    pkg_version = version("openfeature-sdk")
    _HAS_OPENFEATURE = True
except PackageNotFoundError:
    _HAS_OPENFEATURE = False

if _HAS_OPENFEATURE:
    try:
        from ddtrace.internal.openfeature._core_provider import DatadogCoreProvider as DatadogCoreProvider
        from ddtrace.internal.openfeature._exposure_hook import ExposureEvaluation as ExposureEvaluation
        from ddtrace.internal.openfeature._exposure_hook import ExposureHook as ExposureHook
        from ddtrace.internal.openfeature._fetch_precomputed import (
            fetch_precomputed_configuration as fetch_precomputed_configuration,
        )
        from ddtrace.internal.openfeature._precompute import (
            ConfigurationPrecomputeError as ConfigurationPrecomputeError,
        )
        from ddtrace.internal.openfeature._precompute import PrecomputeEvaluationError as PrecomputeEvaluationError
        from ddtrace.internal.openfeature._precompute import PrecomputeFlagSelection as PrecomputeFlagSelection
        from ddtrace.internal.openfeature._precompute import precompute_configuration as precompute_configuration
        from ddtrace.internal.openfeature._precomputed_context import get_precomputed_context as get_precomputed_context
        from ddtrace.internal.openfeature._provider import DataDogProvider as DataDogProvider
        from ddtrace.internal.openfeature._tracking import DatadogTrackingHooks as DatadogTrackingHooks
        from ddtrace.internal.openfeature._tracking import (
            create_datadog_tracking_hooks as create_datadog_tracking_hooks,
        )
    except ImportError:
        # openfeature imports failed in _provider.py
        _HAS_OPENFEATURE = False

if not _HAS_OPENFEATURE:
    # OpenFeature SDK is not installed - provide stub implementation
    class DataDogProvider:  # type: ignore[no-redef]
        """
        Stub DataDogProvider when openfeature-sdk is not installed.

        Logs an error when instantiated, informing users to install the openfeature-sdk package.
        """

        def __init__(self, *args: typing.Any, **kwargs: typing.Any):
            log.warning(
                "DataDogProvider could not be loaded. This may be due to openfeature-sdk not being installed "
                "or an incompatibility between the ddtrace provider and the installed openfeature-sdk version. "
                "Please ensure openfeature-sdk is installed and compatible. "
                "Check the official documentation: https://openfeature.dev/docs/reference/technologies/server/python"
            )

        def shutdown(self):
            pass

        def initialize(self, evaluation_context) -> None:
            pass

        def get_provider_hooks(self):
            return []

        def resolve_string_details(self, *args, **kwargs):
            pass

        def resolve_boolean_details(self, *args, **kwargs):
            pass

        def resolve_integer_details(self, *args, **kwargs):
            pass

        def resolve_float_details(self, *args, **kwargs):
            pass

        def resolve_object_details(self, *args, **kwargs):
            pass

    class ExposureEvaluation:  # type: ignore[no-redef]
        """Stub ExposureEvaluation when openfeature-sdk is not installed."""

    class ExposureHook:  # type: ignore[no-redef]
        """Stub ExposureHook when openfeature-sdk is not installed; it never calls the callback."""

        def __init__(self, callback: typing.Callable[..., None]) -> None:
            log.warning("ExposureHook could not be loaded because openfeature-sdk is not installed or is incompatible.")
