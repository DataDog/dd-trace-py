from enum import Enum
from typing import Final


class LLMObsExportMode(str, Enum):
    """The primary path LLMObs span data takes to Datadog.

    APM_AGENTLESS      — rides the APM trace to intake at 100% (APM writer swapped to agentless).
    APM_AGENT          — rides the APM trace via the Agent, which drops unsampled spans; LLMObs
                         processor re-ships predicted drops through ``LLMObsSpanWriter`` agent proxy.
    LLMOBS_AGENT_PROXY — APM tracing off; events ship via ``LLMObsSpanWriter`` through the Agent
                         EVP proxy at span finish.
    LLMOBS_AGENTLESS   — APM tracing off; events ship via ``LLMObsSpanWriter`` directly to intake
                         at span finish.
    """

    LLMOBS_AGENT_PROXY = "llmobs_agent_proxy"
    LLMOBS_AGENTLESS = "llmobs_agentless"
    APM_AGENTLESS = "apm_agentless"
    APM_AGENT = "apm_agent"


CACHED_LLMOBS_EVENT_CTX_KEY = "_llmobs.cached_event"
CACHED_LLMOBS_EXPORT_MODE_CTX_KEY = "_llmobs.export_mode"
LLMOBS_SAMPLING = "_llmobs.sampling"
# Routing context captured at span start. Stamped on the span because a span may finish in a
# different execution context than the one it started in, at which point the contextvar is gone.
CACHED_LLMOBS_ROUTING_CTX_KEY = "_llmobs.routing"
# LLMObs trace ID of a routed span. Its meta_struct is removed when the span finishes, so this keeps
# the ID that the tenant intake received available to export_span().
CACHED_LLMOBS_TRACE_ID_CTX_KEY = "_llmobs.trace_id"


SESSION_ID = "_ml_obs.session_id"
# Span tag the backend turns into the Subject (@usr.id) of evaluations, so they join to experiment exposures.
SUBJECT_IDENTIFIER_TAG = "subject_identifier"
# The user of one span, set by integrations that know it. It is sent as the span's user when no usr.id was set.
LLMOBS_USER_ID = "_ml_obs.user_id"
CAPTURED_USER = "_ml_obs.captured_user"
LLMOBS_PROPAGATION_TAG_PREFIXES = ("_dd.p.llmobs_", "_ml_obs.")
ML_APP = "_ml_obs.meta.ml_app"
ML_APP_DEFAULT = "unnamed-ml-app"
PROPAGATED_PARENT_ID_KEY = "_dd.p.llmobs_parent_id"
PROPAGATED_SAMPLE_RATE = "_dd.p.llmobs_sr"
PROPAGATED_SAMPLING_DECISION = "_dd.p.llmobs_sd"


DEFAULT_SAMPLE_RATE = "1"


class LLMObsSamplingDecision(str, Enum):
    SAMPLED = "1"
    DROPPED = "0"


LLMOBS_SUBMITTED_TAG_KEY = "_dd.llmobs.submitted"
PROPAGATED_ML_APP_KEY = "_dd.p.llmobs_ml_app"
PROPAGATED_LLMOBS_TRACE_ID_KEY = "_dd.p.llmobs_trace_id"
PROPAGATED_SESSION_ID_KEY = "_dd.p.llmobs_sid"
# Agent attribution: nearest-agent identity propagated across process boundaries.
# The id is always str(span_id) (digit-safe); the name is an arbitrary user string. Both are
# written via _stamp_agent_attribution, which drops the name (or both) rather than overflow
# the x-datadog-tags budget (see _utils.py).
PROPAGATED_PARENT_AGENT_ID_KEY = "_dd.p.llmobs_pagent_span_id"
PROPAGATED_PARENT_AGENT_NAME_KEY = "_dd.p.llmobs_pagent_name"

# W3C baggage carrier for distributed LLMObs context (independent of APM trace headers).
BAGGAGE_PARENT_ID_KEY = "llmobs.parent_id"
BAGGAGE_LLMOBS_TRACE_ID_KEY = "llmobs.trace_id"
BAGGAGE_ML_APP_KEY = "llmobs.ml_app"
BAGGAGE_SESSION_ID_KEY = "llmobs.session_id"
BAGGAGE_SAMPLE_RATE_KEY = "llmobs.sample_rate"
BAGGAGE_SAMPLING_DECISION_KEY = "llmobs.sampling_decision"
BAGGAGE_PARENT_AGENT_ID_KEY = "llmobs.parent_agent_span_id"
BAGGAGE_PARENT_AGENT_NAME_KEY = "llmobs.parent_agent_name"

# Limits on encoded (percent-escaped) bytes, because that is what the 8192-byte baggage budget counts.
# The agent name is truncated to its limit. Any other value over its limit is not sent: one oversized
# value would otherwise stop the encoder and drop every item after it.
BAGGAGE_AGENT_NAME_MAX_ENCODED_BYTES = 128
BAGGAGE_VALUE_MAX_ENCODED_BYTES = 512

# Process-local slot for the canonical hex LLMObs trace ID on an LLMObs parent Context. Not
# `_dd.p.`-prefixed, so it is never injected. Local reads use this, never `llmobs.*` baggage:
# baggage is shared by the whole trace, so a value read back from it can belong to another trace.
LLMOBS_TRACE_ID_HEX_CTX_KEY = "_ml_obs.llmobs_trace_id_hex"

PROPAGATED_KEY_TO_BAGGAGE_KEY = {
    PROPAGATED_PARENT_ID_KEY: BAGGAGE_PARENT_ID_KEY,
    PROPAGATED_ML_APP_KEY: BAGGAGE_ML_APP_KEY,
    PROPAGATED_SESSION_ID_KEY: BAGGAGE_SESSION_ID_KEY,
    PROPAGATED_SAMPLE_RATE: BAGGAGE_SAMPLE_RATE_KEY,
    PROPAGATED_SAMPLING_DECISION: BAGGAGE_SAMPLING_DECISION_KEY,
    PROPAGATED_PARENT_AGENT_ID_KEY: BAGGAGE_PARENT_AGENT_ID_KEY,
    PROPAGATED_PARENT_AGENT_NAME_KEY: BAGGAGE_PARENT_AGENT_NAME_KEY,
}

LLMOBS_TRACE_ID = "_ml_obs.llmobs_trace_id"  # Deprecated: use get_llmobs_trace_id() from ddtrace.llmobs._utils

UNKNOWN_MODEL_PROVIDER = "unknown"
UNKNOWN_MODEL_NAME = "unknown"

INPUT_PROMPT = "_ml_obs.meta.input.prompt"

SPAN_START_WHILE_DISABLED_WARNING = (
    "Span started with LLMObs disabled."
    " If using ddtrace-run, ensure DD_LLMOBS_ENABLED is set to 1. Else, use LLMObs.enable()."
    " See https://docs.datadoghq.com/llm_observability/setup/sdk/python/#setup."
)

CLAUDE_AGENT_SDK_APM_SPAN_NAME = "claude_agent_sdk.request"
CREWAI_APM_SPAN_NAME = "crewai.request"
GEMINI_APM_SPAN_NAME = "gemini.request"
LANGCHAIN_APM_SPAN_NAME = "langchain.request"
LITELLM_APM_SPAN_NAME = "litellm.request"
OPENAI_APM_SPAN_NAME = "openai.request"
VERTEXAI_APM_SPAN_NAME = "vertexai.request"

INPUT_TOKENS_METRIC_KEY = "input_tokens"
OUTPUT_TOKENS_METRIC_KEY = "output_tokens"
TOTAL_TOKENS_METRIC_KEY = "total_tokens"
CACHE_WRITE_INPUT_TOKENS_METRIC_KEY = "cache_write_input_tokens"
CACHE_READ_INPUT_TOKENS_METRIC_KEY = "cache_read_input_tokens"
BILLABLE_CHARACTER_COUNT_METRIC_KEY = "billable_character_count"
REASONING_OUTPUT_TOKENS_METRIC_KEY = "reasoning_output_tokens"
CACHE_WRITE_1H_INPUT_TOKENS_METRIC_KEY = "ephemeral_1h_input_tokens"
CACHE_WRITE_5M_INPUT_TOKENS_METRIC_KEY = "ephemeral_5m_input_tokens"
CACHE_WRITE_30M_INPUT_TOKENS_METRIC_KEY = "ephemeral_30m_input_tokens"
CACHE_WRITE_12H_INPUT_TOKENS_METRIC_KEY = "ephemeral_12h_input_tokens"

# Server-side tool calls billed per call by the provider, on top of token costs.
WEB_SEARCH_COUNT_METRIC_KEY = "web_search_count"
STORAGE_SEARCH_COUNT_METRIC_KEY = "storage_search_count"

# Cost metric keys (USD). When set on a span, these take precedence over any cost estimated from
# token metrics. Integrations set them when a provider returns the actual cost (e.g. OpenRouter).
INPUT_COST_METRIC_KEY = "input_cost"
OUTPUT_COST_METRIC_KEY = "output_cost"
TOTAL_COST_METRIC_KEY = "total_cost"

LLMOBS_APM_SHADOW_INPUT_TOKENS_METRIC_KEY = "_dd.llmobs.input_tokens"
LLMOBS_APM_SHADOW_OUTPUT_TOKENS_METRIC_KEY = "_dd.llmobs.output_tokens"
LLMOBS_APM_SHADOW_TOTAL_TOKENS_METRIC_KEY = "_dd.llmobs.total_tokens"
LLMOBS_APM_SHADOW_CACHE_READ_INPUT_TOKENS_METRIC_KEY = "_dd.llmobs.cache_read_input_tokens"
LLMOBS_APM_SHADOW_CACHE_WRITE_INPUT_TOKENS_METRIC_KEY = "_dd.llmobs.cache_write_input_tokens"
LLMOBS_APM_SHADOW_SPAN_KIND_TAG_KEY = "_dd.llmobs.span_kind"
LLMOBS_APM_SHADOW_MODEL_NAME_TAG_KEY = "_dd.llmobs.model_name"
LLMOBS_APM_SHADOW_MODEL_PROVIDER_TAG_KEY = "_dd.llmobs.model_provider"
LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY = "_dd.llmobs.enabled"
LLMOBS_ARTIFICIAL_GEN_AI_TAGS_KEY = "_dd.llmobs.artificial_gen_ai_tags"

GEN_AI_OPERATION_NAME_TAG_KEY = "gen_ai.operation.name"
GEN_AI_REQUEST_MODEL_TAG_KEY = "gen_ai.request.model"
GEN_AI_PROVIDER_NAME_TAG_KEY = "gen_ai.provider.name"
GEN_AI_APPLICATION_NAME_TAG_KEY = "gen_ai.application.name"
GEN_AI_CONVERSATION_ID_TAG_KEY = "gen_ai.conversation.id"

GEN_AI_USAGE_INPUT_TOKENS_METRIC_KEY = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS_METRIC_KEY = "gen_ai.usage.output_tokens"
GEN_AI_USAGE_TOTAL_TOKENS_METRIC_KEY = "gen_ai.usage.total_tokens"
GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS_METRIC_KEY = "gen_ai.usage.cache_read_input_tokens"
GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS_METRIC_KEY = "gen_ai.usage.cache_write_input_tokens"
GEN_AI_USAGE_REASONING_OUTPUT_TOKENS_METRIC_KEY = "gen_ai.usage.reasoning_output_tokens"

TIME_TO_FIRST_TOKEN_METRIC_KEY = "time_to_first_token"  # nosec B105
TIME_IN_QUEUE_METRIC_KEY = "time_in_queue"
TIME_IN_MODEL_PREFILL_METRIC_KEY = "time_in_model_prefill"
TIME_IN_MODEL_DECODE_METRIC_KEY = "time_in_model_decode"
TIME_IN_MODEL_INFERENCE_METRIC_KEY = "time_in_model_inference"
# TIME_E2E_METRIC_KEY = "time_e2e"

EVAL_ENDPOINT = "/api/intake/llm-obs/v2/eval-metric"
SPAN_ENDPOINT = "/api/v2/llmobs"
SPAN_SUBDOMAIN_NAME = "llmobs-intake"
EVAL_SUBDOMAIN_NAME = "api"
EXP_SUBDOMAIN_NAME = "api"
AGENTLESS_SPAN_BASE_URL = f"https://{SPAN_SUBDOMAIN_NAME}"
AGENTLESS_EVAL_BASE_URL = f"https://{EVAL_SUBDOMAIN_NAME}"
AGENTLESS_EXP_BASE_URL = f"https://{EXP_SUBDOMAIN_NAME}"

# from https://docs.datadoghq.com/getting_started/site/#access-the-datadog-site
DD_SITES_NEEDING_APP_SUBDOMAIN = {"datadoghq.com", "datadoghq.eu", "ddog-gov.com"}
DD_SITE_STAGING = "datad0g.com"

EXPERIMENT_CSV_FIELD_MAX_SIZE = 10 * 1024 * 1024

DROPPED_IO_COLLECTION_ERROR = "dropped_io"
DROPPED_VALUE_TEXT = "[This value has been dropped because this span's size exceeds the 5MB size limit.]"

ROOT_PARENT_ID = "undefined"

ANNOTATIONS_CONTEXT_ID = "annotations_context_id"
INTERNAL_CONTEXT_VARIABLE_KEYS = "_dd_context_variable_keys"
INTERNAL_QUERY_VARIABLE_KEYS = "_dd_query_variable_keys"

# Prompt constants
DEFAULT_PROMPT_NAME = "unnamed-prompt"

# Prompt tracking tags
PROMPT_TRACKING_INSTRUMENTATION_METHOD = "prompt_tracking_instrumentation_method"
PROMPT_MULTIMODAL = "prompt_multimodal"
INSTRUMENTATION_METHOD_AUTO = "auto"
INSTRUMENTATION_METHOD_ANNOTATED = "annotated"

# Agent tracking tag set at span finish.
AGENT_VERSION_TAG_KEY = "agent_version"
# Holds the version an annotation supplied, until the span kind is known at finish.
AGENT_VERSION = "_ml_obs.agent_annotation"
# Holds the version of the nearest agent ancestor, resolved at activation. Also carried on the
# in-process context handed to asyncio tasks and threads. It is never propagated across services.
PARENT_AGENT_VERSION = "_ml_obs.parent_agent_version"
# Holds the manifest the annotations declared, for the same reason. Each annotation is validated
# and shallow-merged into it as it runs.
AGENT_MANIFEST = "_ml_obs.agent_declaration_annotation"

DISPATCH_ON_TOOL_CALL_OUTPUT_USED = "on_tool_call_output_used"
DISPATCH_ON_LLM_TOOL_CHOICE = "on_llm_tool_choice"
DISPATCH_ON_TOOL_CALL = "on_tool_call"

DISPATCH_ON_GUARDRAIL_SPAN_START = "on_guardrail_span_start"
# Marks a guardrail span, so model calls made while validating are never linked as the checked call.
GUARDRAIL_SPAN_CTX_KEY = "_ml_obs.is_guardrail"
DISPATCH_ON_LLM_SPAN_FINISH = "on_llm_span_finish"
# Dispatched once an LLM span's event is built, so not for a span the user span processor dropped.
DISPATCH_ON_LLM_SPAN_EVENT = "on_llm_span_event"
DISPATCH_ON_OPENAI_AGENT_SPAN_FINISH = "on_openai_agent_span_finish"

# Tool call arguments are used to lookup the associated tool call info.
# When there are no tool call args, we use this as a place-holder lookup key
OAI_HANDOFF_TOOL_ARG = "{}"

PROXY_REQUEST = "llmobs.proxy_request"

REQUEST_BASE_URL = "llmobs.request_base_url"

# Kind of the LLM gateway that serves a request, such as "litellm". LLMObs sets it on the core
# context of the request. Each LLMObs span that starts in that context keeps a copy.
GATEWAY = "llmobs.gateway"

# experiment span baggage keys to be propagated across boundaries
EXPERIMENT_ID_KEY = "_ml_obs.experiment_id"
EXPERIMENT_RUN_ID_KEY = "_ml_obs.experiment_run_id"
EXPERIMENT_RUN_ITERATION_KEY = "_ml_obs.experiment_run_iteration"
EXPERIMENT_PROJECT_NAME_KEY = "_ml_obs.experiment_project_name"
EXPERIMENT_PROJECT_ID_KEY = "_ml_obs.experiment_project_id"
EXPERIMENT_DATASET_NAME_KEY = "_ml_obs.experiment_dataset_name"
EXPERIMENT_DATASET_ID_KEY = "_ml_obs.experiment_dataset_id"
EXPERIMENT_NAME_KEY = "_ml_obs.experiment_name"

# experiment context keys
DEFAULT_PROJECT_NAME = "default-project"

# Fallback markers for prompt tracking when OpenAI strips values
IMAGE_FALLBACK_MARKER = "[image]"
FILE_FALLBACK_MARKER = "[file]"
AUDIO_FALLBACK_MARKER = "[audio]"
# Distinct from IMAGE_FALLBACK_MARKER so a dropped inline image stays greppable instead of looking
# like a remote reference we never fetch.
IMAGE_TOO_LARGE_MARKER = "[image omitted: too large]"

# Anthropic/Bedrock marker for an image we saw but did not capture (URL, file id, unsupported source).
IMAGE_DETECTED_MARKER = "([IMAGE DETECTED])"

# Deliberately size-free: span content is aggregated, and a per-image size would fragment grouping.
IMAGE_TOO_LARGE_MARKER = "[image omitted: too large]"

# OpenAI input types
INPUT_TYPE_IMAGE = "input_image"
INPUT_TYPE_FILE = "input_file"
INPUT_TYPE_TEXT = "input_text"

# Managed Prompts Cache and Timeout defaults
DEFAULT_PROMPTS_CACHE_TTL = 60  # seconds before stale
DEFAULT_PROMPTS_CACHE_MAXSIZE = 1024  # max in-memory prompt entries (LRU); bounds per-subject resolve growth
DEFAULT_PROMPTS_TIMEOUT = 5.0  # seconds for all prompt fetch operations

# Managed Prompts API
PROMPTS_ENDPOINT = "/api/unstable/llm-obs/v1/prompts"


class LLMOBS_STRUCT:
    """Nested LLMObs struct keys in span._meta_struct."""

    KEY: Final = "_llmobs"
    NAME: Final = "name"
    PARENT_ID: Final = "parent_id"
    PARENT_AGENT_NAME: Final = "pagent_name"
    PARENT_AGENT_SPAN_ID: Final = "pagent_span_id"
    TRACE_ID: Final = "trace_id"
    ML_APP: Final = "ml_app"
    SESSION_ID: Final = "session_id"
    USR: Final = "usr"
    TAGS: Final = "tags"
    COST_TAGS: Final = "cost_tags"
    INTEGRATION: Final = "integration"
    PROMPT: Final = "prompt"
    METRICS: Final = "metrics"
    METADATA: Final = "metadata"
    METADATA_DD: Final = "_dd"
    DD: Final = "_dd"
    SCOPE: Final = "scope"
    SAMPLE_RATE: Final = "sample_rate"
    SAMPLING_DECISION: Final = "sampling_decision"
    AB_BASE_MODEL: Final = "ab_base_model"
    AB_EXPERIMENT_ID: Final = "ab_experiment_id"
    AB_ERROR: Final = "ab_error"
    SPAN_LINKS: Final = "span_links"
    META: Final = "meta"
    ERROR: Final = "error"
    TOOL: Final = "tool"
    TOOL_DEFINITIONS: Final = "tool_definitions"
    VERSION: Final = "version"
    INPUT: Final = "input"
    OUTPUT: Final = "output"
    EXPECTED_OUTPUT: Final = "expected_output"
    VALUE: Final = "value"
    MESSAGES: Final = "messages"
    DOCUMENTS: Final = "documents"
    AGENT_MANIFEST: Final = "agent_manifest"
    GATEWAY: Final = "gateway"
    SPAN: Final = "span"
    KIND: Final = "kind"
    MODEL_NAME: Final = "model_name"
    MODEL_PROVIDER: Final = "model_provider"
    INTENT: Final = "intent"
    CONFIG: Final = "config"


SUPPORTED_LLMOBS_INTEGRATIONS: dict[str, str] = {
    "anthropic": "anthropic",
    "bedrock": "botocore",
    "aws_sdk_bedrock_runtime": "aws_sdk_bedrock_runtime",
    "openai": "openai",
    "elevenlabs": "elevenlabs",
    "langchain": "langchain",
    "google_adk": "google_adk",
    "google_genai": "google_genai",
    "vertexai": "vertexai",
    "langgraph": "langgraph",
    "litellm": "litellm",
    "crewai": "crewai",
    "openai_agents": "openai_agents",
    "mcp": "mcp",
    "mistralai": "mistralai",
    "pydantic_ai": "pydantic_ai",
    "claude_agent_sdk": "claude_agent_sdk",
    "typesafe": "typesafe",
}

# Deprecated constants kept for backwards compatibility with downstream consumers of ddtrace internals.
# These were removed in the span._store -> span._meta_struct migration (PR #16774).
EXPERIMENT_RECORD_METADATA = "_ml_obs.meta.metadata"
EXPERIMENT_EXPECTED_OUTPUT = "_ml_obs.meta.input.expected_output"


class PromptSource(str, Enum):
    HOT_CACHE = "hot_cache"
    WARM_CACHE = "warm_cache"
    REGISTRY = "registry"
    RESOLVE = "resolve"
    FF = "ff"
    FALLBACK = "fallback"
