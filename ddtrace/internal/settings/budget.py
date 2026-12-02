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

    level = DDConfig.v(
        str,
        "level",
        default="full",
        help_type="String",
        help="Trace level applied when Remote Configuration has delivered no policy: full, integration or service",
    )

    route = DDConfig.v(
        str,
        "route",
        default="remove",
        help_type="String",
        help="How a span the level skips is taken out: remove (in the tracer) or mark (tagged for the receiver)",
    )

    whole_trace_share = DDConfig.v(
        float,
        "whole_trace_share",
        default=0.02,
        help_type="Float",
        help="Share of traces left whole under DD_TRACE_BUDGET_LEVEL",
    )

    report_interval = DDConfig.v(
        float,
        "report_interval",
        default=10.0,
        help_type="Float",
        help="Seconds between per-integration budget counters sent as telemetry metrics",
    )


config = BudgetConfig()
