from ddtrace.internal.settings._core import DDConfig


class BudgetConfig(DDConfig):
    __prefix__ = "dd.trace.budget"

    enabled = DDConfig.v(
        bool,
        "enabled",
        default=False,
        help_type="Boolean",
        help="Apply a per-integration tracing budget policy, delivered by Remote Configuration, before spans are sent",
    )

    policy = DDConfig.v(
        str,
        "policy",
        default="",
        help_type="String",
        help="A tracing budget policy as a JSON document, in force whenever Remote Configuration has delivered none",
    )

    report_interval = DDConfig.v(
        float,
        "report_interval",
        default=10.0,
        help_type="Float",
        help="Seconds between per-integration budget counters sent as telemetry metrics",
    )


config = BudgetConfig()
