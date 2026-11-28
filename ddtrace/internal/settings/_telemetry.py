import sys
import typing as t

from ddtrace.internal.settings._core import DDConfig
from ddtrace.internal.settings._inferred_base_service import detect_service
from ddtrace.internal.settings._supported_configurations import STARTUP_CONFIGURATIONS


class TelemetryConfig(DDConfig):
    __prefix__ = "dd"

    ENV = DDConfig.v(str, "env", default="")
    SERVICE = DDConfig.v(str, "service", default=detect_service(sys.argv) or "unnamed-python-service")
    VERSION = DDConfig.v(str, "version", default="")
    DEBUG = DDConfig.v(bool, "internal.telemetry.debug.enabled", default=False)
    HEARTBEAT_INTERVAL = DDConfig.v(
        float,
        "telemetry.heartbeat_interval",
        default=t.cast(float, STARTUP_CONFIGURATIONS["_telemetry_heartbeat_interval"][2]),
    )
    TELEMETRY_ENABLED = DDConfig.v(
        bool, "instrumentation_telemetry.enabled", default=t.cast(bool, STARTUP_CONFIGURATIONS["_telemetry_enabled"][2])
    )
    DEPENDENCY_COLLECTION = DDConfig.v(
        bool,
        "telemetry.dependency_collection.enabled",
        default=t.cast(bool, STARTUP_CONFIGURATIONS["_telemetry_dependency_collection"][2]),
    )
    INSTALL_ID = DDConfig.v(t.Optional[str], "instrumentation.install_id", default=None)
    INSTALL_TYPE = DDConfig.v(t.Optional[str], "instrumentation.install_type", default=None)
    INSTALL_TIME = DDConfig.v(t.Optional[str], "instrumentation.install_time", default=None)
    LOG_COLLECTION_ENABLED = DDConfig.v(bool, "telemetry.log_collection.enabled", default=True)
    # Interval should be fixed to 24 hours. The value should only be overridden in tests.
    EXTENDED_HEARTBEAT_INTERVAL = DDConfig.v(
        float, "telemetry.extended_heartbeat_interval", default=3600 * 24.0, private=True
    )


config = TelemetryConfig()
