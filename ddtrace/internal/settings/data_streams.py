from ddtrace.internal.settings._core import DDConfig


class DataStreamsConfig(DDConfig):
    __prefix__ = "dd.data_streams"

    http_enabled = DDConfig.v(
        bool,
        "http.enabled",
        default=True,
        help_type="Boolean",
        help="Record HTTP and gRPC requests and calls when Data Streams Monitoring is enabled",
    )


config = DataStreamsConfig()
