# Capture unpatched primitives before any settings imports.
from . import _unpatched  # noqa: F401
from .settings import _supported_configurations
from .settings.env import register_supported_configurations


# ddtrace owns the bundled registry. Install it here so startup consumers,
# including bridges to the shared logger, have it before reading configuration.
register_supported_configurations(
    _supported_configurations.SUPPORTED_CONFIGURATIONS,
    _supported_configurations.CONFIGURATION_ALIASES,
    _supported_configurations.DEPRECATED_CONFIGURATIONS,
    _supported_configurations.SENSITIVE_CONFIGURATIONS,
)
del _supported_configurations, register_supported_configurations
