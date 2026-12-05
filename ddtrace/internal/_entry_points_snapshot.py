# AUTO-GENERATED from pyproject.toml — do not edit manually.
# Run: python scripts/entry_points_snapshot.py
#
# ddtrace's own entry points, used by ddtrace.internal.entry_points where package metadata is missing
# or stale.

ENTRY_POINTS: dict[str, tuple[tuple[str, str], ...]] = {
    "ddtrace.integration_hooks": (
        ("anthropic", "ddtrace.llmobs._contrib.anthropic"),
        ("botocore", "ddtrace.llmobs._contrib.botocore"),
        ("crewai", "ddtrace.llmobs._contrib.crewai"),
        ("google_adk", "ddtrace.llmobs._contrib.google_adk"),
        ("langchain", "ddtrace.llmobs._contrib.langchain"),
        ("langgraph", "ddtrace.llmobs._contrib.langgraph"),
        ("claude_agent_sdk", "ddtrace.llmobs._contrib.claude_agent_sdk"),
        ("google_genai", "ddtrace.llmobs._contrib.google_genai"),
        ("llama_index", "ddtrace.llmobs._contrib.llama_index"),
        ("litellm", "ddtrace.llmobs._contrib.litellm"),
        ("mcp", "ddtrace.llmobs._contrib.mcp"),
        ("mistralai", "ddtrace.llmobs._contrib.mistralai"),
        ("openai_agents", "ddtrace.llmobs._contrib.openai_agents"),
        ("pydantic_ai", "ddtrace.llmobs._contrib.pydantic_ai"),
        ("openai", "ddtrace.llmobs._contrib.openai"),
        ("typesafe", "ddtrace.llmobs._contrib.typesafe"),
        ("mlflow", "ddtrace.llmobs._contrib.mlflow"),
        ("vertexai", "ddtrace.llmobs._contrib.vertexai"),
        ("vllm", "ddtrace.llmobs._contrib.vllm"),
    ),
    "ddtrace.products": (
        ("apm-tracing-rc", "ddtrace.internal.remoteconfig.products.apm_tracing"),
        ("llmobs", "ddtrace.llmobs._product"),
        ("code-origin-for-spans", "ddtrace.debugging._products.code_origin.span"),
        ("dynamic-instrumentation", "ddtrace.debugging._products.dynamic_instrumentation"),
        ("exception-replay", "ddtrace.debugging._products.exception_replay"),
        ("profiler", "ddtrace.internal.profiling.product"),
        ("live-debugger", "ddtrace.debugging._products.live_debugger"),
        ("error-tracking", "ddtrace.errortracking.product"),
        ("openfeature", "ddtrace.internal.openfeature.product"),
        ("remote-configuration", "ddtrace.internal.remoteconfig.products.client"),
        ("symbol-database", "ddtrace.internal.symbol_db.product"),
        ("appsec", "ddtrace.internal.appsec.product"),
        ("aiguard", "ddtrace.internal.aiguard.product"),
        ("iast", "ddtrace.internal.iast.product"),
        ("sca", "ddtrace.internal.sca.product"),
        ("tracer", "ddtrace._trace.product"),
        ("otel-thread-context", "ddtrace.internal.opentelemetry.thread_context_product"),
    ),
}
