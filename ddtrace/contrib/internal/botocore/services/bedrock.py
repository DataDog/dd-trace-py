from contextvars import ContextVar
import json
import sys
from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.bedrock_inference_profiles import begin_resolve
from ddtrace.contrib.internal.bedrock_inference_profiles import lookup_inference_profile
from ddtrace.contrib.internal.bedrock_inference_profiles import record_inference_profile
from ddtrace.contrib.internal.bedrock_inference_profiles import record_resolve_failure
from ddtrace.contrib.internal.botocore.constants import BEDROCK_COMPONENT
from ddtrace.contrib.internal.botocore.constants import BEDROCK_CONVERSE_STREAM_CONSUMER
from ddtrace.contrib.internal.botocore.services._bedrock_models import _AI21
from ddtrace.contrib.internal.botocore.services._bedrock_models import _AMAZON
from ddtrace.contrib.internal.botocore.services._bedrock_models import _ANTHROPIC
from ddtrace.contrib.internal.botocore.services._bedrock_models import _COHERE
from ddtrace.contrib.internal.botocore.services._bedrock_models import _META
from ddtrace.contrib.internal.botocore.services._bedrock_models import _STABILITY
from ddtrace.contrib.internal.botocore.services._bedrock_models import parse_model_id
from ddtrace.contrib.internal.stream_handler import StreamHandler
from ddtrace.contrib.internal.stream_handler import make_traced_stream
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.span_bus import span_from_context


log = get_logger(__name__)

# Set while resolving an application-inference-profile ARN via bedrock:GetInferenceProfile
# so the botocore patch skips tracing that internal control-plane call (no APM/LLM span).
_resolve_inference_profile_in_progress: ContextVar[bool] = ContextVar(
    "_dd_bedrock_resolve_inference_profile_in_progress", default=False
)


def _end_request(ctx: core.ExecutionContext, event: LlmRequestEvent, response=None, exc_info=None) -> None:
    """Finish the request's span. The error is recorded first, so products tagging the span when it
    finishes see it.
    """
    if exc_info is not None:
        span_from_context(ctx).set_exc_info(*exc_info)
    event.response = response
    ctx.dispatch_ended_event()


def _exc_info(exception):
    # Prefer the passed exception: during a stream's __exit__, sys.exc_info() can be a wrapped-cleanup error.
    return (type(exception), exception, exception.__traceback__) if exception is not None else sys.exc_info()


def traced_stream_read(traced_stream, original_read, amt=None):
    """Wraps around method to tags the response data and finish the span as the user consumes the stream."""
    handler = traced_stream.handler
    ctx, event = handler.options["execution_ctx"], handler.options["event"]
    try:
        body = original_read(amt=amt)
        handler.chunks.append(json.loads(body))
        if traced_stream.__wrapped__.tell() == int(traced_stream.__wrapped__._content_length):
            _set_usage_from_invoke_body(event.request_kwargs, handler.chunks[0])
            formatted_response = _extract_text_and_response_reason(event.request_kwargs, handler.chunks[0])
            _end_request(ctx, event, formatted_response)
        return body
    except Exception:
        _end_request(ctx, event, exc_info=sys.exc_info())
        raise


def traced_stream_readlines(traced_stream, original_readlines):
    """Wraps around method to tags the response data and finish the span as the user consumes the stream."""
    handler = traced_stream.handler
    ctx, event = handler.options["execution_ctx"], handler.options["event"]
    try:
        lines = original_readlines()
        for line in lines:
            handler.chunks.append(json.loads(line))
        _set_usage_from_invoke_body(event.request_kwargs, handler.chunks[0])
        formatted_response = _extract_text_and_response_reason(event.request_kwargs, handler.chunks[0])
        _end_request(ctx, event, formatted_response)
        return lines
    except Exception:
        _end_request(ctx, event, exc_info=sys.exc_info())
        raise


class BotocoreStreamingBodyStreamHandler(StreamHandler):
    def process_chunk(self, chunk, iterator=None):
        self.chunks.append(json.loads(chunk["chunk"]["bytes"]))

    def handle_exception(self, exception):
        ctx, event = self.options["execution_ctx"], self.options["event"]
        partial_response = None
        try:
            _extract_streamed_response_metadata(event.request_kwargs, self.chunks)
            partial_response = _extract_streamed_response(event.request_kwargs, self.chunks)
        except Exception:
            log.warning("Error processing partial streamed bedrock response.", exc_info=True)
        _end_request(ctx, event, partial_response, exc_info=_exc_info(exception))

    def finalize_stream(self, exception=None):
        if exception:
            return
        ctx, event = self.options["execution_ctx"], self.options["event"]
        # Extract token usage metrics from the streamed chunks (e.g. the trailing
        # ``amazon-bedrock-invocationMetrics`` event) and record them on the request so
        # LLM Observability spans report accurate token counts instead of zeros.
        _extract_streamed_response_metadata(event.request_kwargs, self.chunks)
        formatted_response = _extract_streamed_response(event.request_kwargs, self.chunks)
        _end_request(ctx, event, formatted_response)


class BotocoreConverseStreamHandler(StreamHandler):
    def process_chunk(self, chunk: dict[str, Any], iterator=None):
        consumer = self.options.get("consumer")
        if consumer is not None:
            consumer.send(chunk)

    def handle_exception(self, exception):
        ctx, event = self.options["execution_ctx"], self.options["event"]
        _end_request(ctx, event, self.options.get("consumer"), exc_info=_exc_info(exception))

    def finalize_stream(self, exception=None):
        if exception:
            return
        _end_request(self.options["execution_ctx"], self.options["event"], self.options.get("consumer"))


def make_botocore_streaming_body_traced_stream(streaming_body, ctx, event):
    original_read = getattr(streaming_body, "read", None)
    original_readlines = getattr(streaming_body, "readlines", None)
    traced_stream = make_traced_stream(
        streaming_body,
        BotocoreStreamingBodyStreamHandler(None, None, None, None, execution_ctx=ctx, event=event),
    )
    # add bedrock-specific methods to the traced stream
    if original_read:
        traced_stream.read = lambda amt=None: traced_stream_read(traced_stream, original_read, amt)
    if original_readlines:
        traced_stream.readlines = lambda: traced_stream_readlines(traced_stream, original_readlines)
    return traced_stream


def make_botocore_converse_traced_stream(stream, ctx, event):
    # Only products that need the streamed output set a consumer, so APM-only streams buffer nothing.
    consumer = span_from_context(ctx)._get_ctx_item(BEDROCK_CONVERSE_STREAM_CONSUMER)
    return make_traced_stream(
        stream,
        BotocoreConverseStreamHandler(None, None, None, None, execution_ctx=ctx, event=event, consumer=consumer),
    )


def safe_token_count(token_count) -> Optional[int]:
    """
    Converse api returns integer token counts, while invoke api returns string token counts.

    Use this function to safely return an integer token count from either type.
    """
    if isinstance(token_count, int):
        return token_count
    elif isinstance(token_count, str) and token_count:
        try:
            return int(token_count)
        except ValueError:
            return None
    return None


def get_cache_write_tokens_by_ttl(usage: dict[str, Any]) -> dict[str, int]:
    """
    Return the cache write token counts per TTL from a Converse ``usage.cacheDetails`` list.

    The keys are ``ephemeral_1h_input_tokens`` and ``ephemeral_5m_input_tokens``. Returns an empty dict when
    the response has no ``cacheDetails``, so callers do not guess a TTL.
    """
    cache_details = usage.get("cacheDetails")
    if not cache_details or not isinstance(cache_details, list):
        return {}
    tokens_by_ttl = {"1h": 0, "5m": 0}
    found = False
    for detail in cache_details:
        if not isinstance(detail, dict):
            continue
        ttl = detail.get("ttl")
        input_tokens = safe_token_count(detail.get("inputTokens"))
        if ttl in tokens_by_ttl and input_tokens is not None:
            tokens_by_ttl[ttl] += input_tokens
            found = True
    if not found:
        return {}
    return {
        "ephemeral_1h_input_tokens": tokens_by_ttl["1h"],
        "ephemeral_5m_input_tokens": tokens_by_ttl["5m"],
    }


def _set_usage(
    request: dict[str, Any],
    input_tokens: Optional[int],
    output_tokens: Optional[int],
    total_tokens: Optional[int] = None,
    cache_read_tokens: Optional[int] = None,
    cache_write_tokens: Optional[int] = None,
    cache_write_tokens_by_ttl: Optional[dict[str, int]] = None,
) -> None:
    """Record the request's token usage, for products that tag the span when it finishes."""
    usage = {}
    if input_tokens is not None:
        usage["input_tokens"] = input_tokens
    if output_tokens is not None:
        usage["output_tokens"] = output_tokens
    if total_tokens is not None:
        usage["total_tokens"] = total_tokens
    if cache_read_tokens is not None:
        usage["cache_read_input_tokens"] = cache_read_tokens
    if cache_write_tokens is not None:
        usage["cache_write_input_tokens"] = cache_write_tokens
    if cache_write_tokens_by_ttl:
        usage.update(cache_write_tokens_by_ttl)
    if usage:
        request["usage"] = usage


def _anthropic_usage(usage: Any) -> dict[str, int]:
    """
    Returns the token counts in an Anthropic Messages API ``usage`` object.

    InvokeModel returns the Anthropic response body as-is. Bedrock reports cache read and write totals
    for every provider (``x-amzn-bedrock-cache-*-input-token-count`` headers, or
    ``amazon-bedrock-invocationMetrics`` when streamed), but only the Anthropic body splits cache writes
    by TTL. ``input_tokens`` (like the input token header) excludes cached tokens;
    ``normalize_input_tokens`` adds them back.
    """
    if not isinstance(usage, dict):
        return {}
    counts = {}
    for usage_key, metric_key in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cache_read_input_tokens", "cache_read_input_tokens"),
        ("cache_creation_input_tokens", "cache_write_input_tokens"),
    ):
        value = safe_token_count(usage.get(usage_key))
        if value is not None:
            counts[metric_key] = value
    cache_creation = usage.get("cache_creation")
    if isinstance(cache_creation, dict):
        for usage_key in (
            "ephemeral_1h_input_tokens",
            "ephemeral_5m_input_tokens",
        ):
            value = safe_token_count(cache_creation.get(usage_key))
            if value is not None:
                counts[usage_key] = value
    return counts


def _merge_anthropic_usage(request: dict[str, Any], counts: dict[str, int]) -> None:
    """Record Anthropic token counts on the request, in place of the header or invocation-metric counts."""
    if not counts:
        return
    if "cache_write_input_tokens" in counts:
        has_1h = "ephemeral_1h_input_tokens" in counts
        has_5m = "ephemeral_5m_input_tokens" in counts
        if not has_1h and not has_5m:
            # Responses without the cache_creation breakdown only support the 5 minute TTL.
            counts["ephemeral_5m_input_tokens"] = counts["cache_write_input_tokens"]
        counts.setdefault("ephemeral_1h_input_tokens", 0)
        counts.setdefault("ephemeral_5m_input_tokens", 0)
    usage = dict(request.get("usage") or {})
    usage.update(counts)
    request["usage"] = usage


def _set_usage_from_invoke_body(request: dict[str, Any], body: Any) -> None:
    """Record the token usage in a non-streamed Anthropic Messages API response body.

    Matches the body shape, not the model provider, so that a Claude model behind an unresolved
    application inference profile (provider "custom") is also recorded.
    """
    if not isinstance(body, dict) or body.get("type") != "message":
        return
    _merge_anthropic_usage(request, _anthropic_usage(body.get("usage")))


def _anthropic_streamed_usage(streamed_body: list[dict[str, Any]]) -> dict[str, int]:
    """
    Returns the token counts in a streamed Anthropic Messages API response.

    ``message_start`` gives the input and cache counts. ``message_delta`` gives the final output count,
    and can repeat the input and cache counts. Later values replace earlier values.
    """
    counts: dict[str, int] = {}
    for chunk in streamed_body:
        if not isinstance(chunk, dict):
            continue
        if chunk.get("type") == "message_start":
            message = chunk.get("message")
            if isinstance(message, dict):
                counts.update(_anthropic_usage(message.get("usage")))
        elif chunk.get("type") == "message_delta":
            counts.update(_anthropic_usage(chunk.get("usage")))
    return counts


def _extract_request_params_for_converse(params: dict[str, Any]) -> dict[str, Any]:
    """
    Extracts request parameters including prompt, temperature, top_p, max_tokens, and stop_sequences
        for converse and converse_stream.
    """
    messages = params.get("messages", [])
    inference_config = params.get("inferenceConfig", {})
    prompt = []
    system_content_block = params.get("system", None)
    if system_content_block:
        prompt.append({"role": "system", "content": system_content_block})
    prompt += messages
    tool_config = params.get("toolConfig", {})
    return {
        "prompt": prompt,
        "temperature": inference_config.get("temperature", ""),
        "top_p": inference_config.get("topP", ""),
        "max_tokens": inference_config.get("maxTokens", ""),
        "stop_sequences": inference_config.get("stopSequences", []),
        "tool_config": tool_config,
    }


def _extract_request_params_for_invoke(params: dict[str, Any], provider: str) -> dict[str, Any]:
    """
    Extracts request parameters including prompt, temperature, top_p, max_tokens, and stop_sequences
        for invoke.
    """
    request_body = json.loads(params.get("body"))
    model_id = params.get("modelId")
    if provider == _AI21:
        return {
            "prompt": request_body.get("prompt"),
            "temperature": request_body.get("temperature", ""),
            "top_p": request_body.get("topP", ""),
            "max_tokens": request_body.get("maxTokens", ""),
            "stop_sequences": request_body.get("stopSequences", []),
        }
    elif provider == _AMAZON and "embed" in model_id:
        return {"prompt": request_body.get("inputText")}
    elif provider == _AMAZON:
        text_generation_config = request_body.get("textGenerationConfig", {})
        return {
            "prompt": request_body.get("inputText"),
            "temperature": text_generation_config.get("temperature", ""),
            "top_p": text_generation_config.get("topP", ""),
            "max_tokens": text_generation_config.get("maxTokenCount", ""),
            "stop_sequences": text_generation_config.get("stopSequences", []),
        }
    elif provider == _ANTHROPIC:
        prompt = request_body.get("prompt", "")
        messages = request_body.get("messages", "")
        return {
            "prompt": prompt or messages,
            "temperature": request_body.get("temperature", ""),
            "top_p": request_body.get("top_p", ""),
            "top_k": request_body.get("top_k", ""),
            "max_tokens": request_body.get("max_tokens_to_sample", ""),
            "stop_sequences": request_body.get("stop_sequences", []),
            "tools": request_body.get("tools", []),
        }
    elif provider == _COHERE and "embed" in model_id:
        return {
            "prompt": request_body.get("texts"),
            "input_type": request_body.get("input_type", ""),
            "truncate": request_body.get("truncate", ""),
        }
    elif provider == _COHERE:
        return {
            "prompt": request_body.get("prompt"),
            "temperature": request_body.get("temperature", ""),
            "top_p": request_body.get("p", ""),
            "top_k": request_body.get("k", ""),
            "max_tokens": request_body.get("max_tokens", ""),
            "stop_sequences": request_body.get("stop_sequences", []),
            "stream": request_body.get("stream", ""),
            "n": request_body.get("num_generations", ""),
        }
    elif provider == _META:
        return {
            "prompt": request_body.get("prompt"),
            "temperature": request_body.get("temperature", ""),
            "top_p": request_body.get("top_p", ""),
            "max_tokens": request_body.get("max_gen_len", ""),
        }
    elif provider == _STABILITY:
        # TODO: request/response formats are different for image-based models. Defer for now
        return {}
    return {}


def _extract_text_and_response_reason(request: dict[str, Any], body: dict[str, Any]) -> dict[str, list[str]]:
    text, finish_reason = "", ""
    model_name = request["model_name"]
    provider = request["model_provider"]
    try:
        if provider == _AI21:
            completions = body.get("completions", [])
            if completions:
                data = completions[0].get("data", {})
                text = data.get("text")
                finish_reason = completions[0].get("finishReason")
        elif provider == _AMAZON and "embed" in model_name:
            text = [body.get("embedding", [])]
        elif provider == _AMAZON:
            results = body.get("results", [])
            if results:
                text = results[0].get("outputText")
                finish_reason = results[0].get("completionReason")
        elif provider == _ANTHROPIC:
            text = body.get("completion", "") or body.get("content", "")
            finish_reason = body.get("stop_reason")
        elif provider == _COHERE and "embed" in model_name:
            text = body.get("embeddings", [[]])
        elif provider == _COHERE:
            generations = body.get("generations", [])
            text = [generation["text"] for generation in generations]
            finish_reason = [generation["finish_reason"] for generation in generations]
        elif provider == _META:
            text = body.get("generation")
            finish_reason = body.get("stop_reason")
        elif provider == _STABILITY:
            # TODO: request/response formats are different for image-based models. Defer for now
            pass
    except (IndexError, AttributeError, TypeError):
        log.warning("Unable to extract text/finish_reason from response body. Defaulting to empty text/finish_reason.")

    if not isinstance(text, list):
        text = [text]
    if not isinstance(finish_reason, list):
        finish_reason = [finish_reason]

    return {"text": text, "finish_reason": finish_reason}


def _extract_streamed_response(request: dict[str, Any], streamed_body: list[dict[str, Any]]) -> dict[str, list[str]]:
    text, finish_reason = "", ""
    model_name = request["model_name"]
    provider = request["model_provider"]
    try:
        if provider == _AI21:
            pass  # DEV: ai21 does not support streamed responses
        elif provider == _AMAZON and "embed" in model_name:
            pass  # DEV: amazon embed models do not support streamed responses
        elif provider == _AMAZON:
            text = "".join([chunk["outputText"] for chunk in streamed_body])
            finish_reason = streamed_body[-1]["completionReason"]
        elif provider == _ANTHROPIC:
            for chunk in streamed_body:
                if "completion" in chunk:
                    text += chunk["completion"]
                    if chunk["stop_reason"]:
                        finish_reason = chunk["stop_reason"]
                elif "delta" in chunk:
                    text += chunk["delta"].get("text", "")
                    if "stop_reason" in chunk["delta"]:
                        finish_reason = str(chunk["delta"]["stop_reason"])
        elif provider == _COHERE and "embed" in model_name:
            pass  # DEV: cohere embed models do not support streamed responses
        elif provider == _COHERE:
            if "is_finished" in streamed_body[0]:  # streamed response
                if "index" in streamed_body[0]:  # n >= 2
                    num_generations = int(request.get("num_generations") or 0)
                    text = [
                        "".join([chunk["text"] for chunk in streamed_body[:-1] if chunk["index"] == i])
                        for i in range(num_generations)
                    ]
                    finish_reason = [streamed_body[-1]["finish_reason"] for _ in range(num_generations)]
                else:
                    text = "".join([chunk["text"] for chunk in streamed_body[:-1]])
                    finish_reason = streamed_body[-1]["finish_reason"]
            else:
                text = [chunk["text"] for chunk in streamed_body[0]["generations"]]
                finish_reason = [chunk["finish_reason"] for chunk in streamed_body[0]["generations"]]
        elif provider == _META:
            text = "".join([chunk["generation"] for chunk in streamed_body])
            finish_reason = streamed_body[-1]["stop_reason"]
        elif provider == _STABILITY:
            pass  # DEV: we do not yet support image modality models
    except (IndexError, KeyError, AttributeError):
        log.warning("Unable to extract text/finish_reason from response body. Defaulting to empty text/finish_reason.")

    if not isinstance(text, list):
        text = [text]
    if not isinstance(finish_reason, list):
        finish_reason = [finish_reason]

    return {"text": text, "finish_reason": finish_reason}


def _extract_streamed_response_metadata(request: dict[str, Any], streamed_body: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Returns token usage metadata from streamed response, records it on the request, and returns it.
    """
    provider = request["model_provider"]
    metadata = {}
    usage = {}
    if provider == _AI21:
        pass  # ai21 does not support streamed responses
    elif provider == _STABILITY:
        # TODO: figure out extraction for image-based models
        pass
    elif streamed_body and isinstance(streamed_body[-1], dict):
        # Bedrock adds the invocation metrics for every provider, including models behind an
        # unresolved inference profile (provider "custom").
        # Treat a non-dict value as absent; otherwise reading it raises into the caller's stream.
        invocation_metrics = streamed_body[-1].get("amazon-bedrock-invocationMetrics")
        if isinstance(invocation_metrics, dict):
            metadata = invocation_metrics
        # The final chunk can carry "metadata": null, so treat a non-dict value as absent.
        stream_metadata = streamed_body[-1].get("metadata")
        if isinstance(stream_metadata, dict) and isinstance(stream_metadata.get("usage"), dict):
            usage = stream_metadata["usage"]

    input_tokens = metadata.get("inputTokenCount")
    output_tokens = metadata.get("outputTokenCount")
    cache_read_tokens = metadata.get("cacheReadInputTokenCount")
    cache_write_tokens = metadata.get("cacheWriteInputTokenCount")
    # Amazon Nova streams report 0 tokens in the invocation metrics; the counts are in metadata.usage
    if not input_tokens and not output_tokens and usage:
        input_tokens = usage.get("inputTokens")
        output_tokens = usage.get("outputTokens")
        cache_read_tokens = usage.get("cacheReadInputTokenCount")
        cache_write_tokens = usage.get("cacheWriteInputTokenCount")

    _set_usage(
        request,
        safe_token_count(input_tokens),
        safe_token_count(output_tokens),
        None,
        safe_token_count(cache_read_tokens),
        safe_token_count(cache_write_tokens),
    )
    _merge_anthropic_usage(request, _anthropic_streamed_usage(streamed_body))
    return {
        "response.duration": metadata.get("invocationLatency", None),
        "usage.prompt_tokens": input_tokens,
        "usage.completion_tokens": output_tokens,
    }


def handle_bedrock_request(request: dict[str, Any], operation: str, params: dict[str, Any]) -> None:
    """Record the request parameters, for products that tag the span when it finishes."""
    request_params = (
        _extract_request_params_for_converse(params)
        if operation in ("Converse", "ConverseStream")
        else _extract_request_params_for_invoke(params, request["model_provider"])
    )
    request["request_params"] = request_params
    if "n" in request_params:
        request["num_generations"] = str(request_params["n"])


def handle_bedrock_response(
    ctx: core.ExecutionContext,
    event: LlmRequestEvent,
    result: dict[str, Any],
) -> dict[str, Any]:
    request = event.request_kwargs
    operation = event.operation
    metadata = result["ResponseMetadata"]
    http_headers = metadata["HTTPHeaders"]

    total_tokens = None
    input_tokens = http_headers.get("x-amzn-bedrock-input-token-count", "")
    output_tokens = http_headers.get("x-amzn-bedrock-output-token-count", "")
    request_latency = str(http_headers.get("x-amzn-bedrock-invocation-latency", ""))

    cache_read_tokens = None
    cache_write_tokens = None
    cache_write_tokens_by_ttl = None
    if operation == "InvokeModel":
        # Bedrock reports cache totals in headers for every provider; Converse reads them from the body.
        cache_read_tokens = http_headers.get("x-amzn-bedrock-cache-read-input-token-count")
        cache_write_tokens = http_headers.get("x-amzn-bedrock-cache-write-input-token-count")

    if operation == "Converse":
        if "metrics" in result:
            latency = result.get("metrics", {}).get("latencyMs", "")
            request_latency = str(latency) if latency else request_latency
        if "usage" in result:
            usage = result.get("usage", {})
            if usage:
                input_tokens = usage.get("inputTokens", input_tokens)
                output_tokens = usage.get("outputTokens", output_tokens)
                total_tokens = usage.get("totalTokens", total_tokens)
                cache_read_tokens = usage.get("cacheReadInputTokenCount", None) or usage.get(
                    "cacheReadInputTokens", None
                )
                cache_write_tokens = usage.get("cacheWriteInputTokenCount", None) or usage.get(
                    "cacheWriteInputTokens", None
                )
                cache_write_tokens_by_ttl = get_cache_write_tokens_by_ttl(usage)

        if "stopReason" in result:
            request["stop_reason"] = result.get("stopReason")

    _set_usage(
        request,
        safe_token_count(input_tokens),
        safe_token_count(output_tokens),
        safe_token_count(total_tokens),
        safe_token_count(cache_read_tokens),
        safe_token_count(cache_write_tokens),
        cache_write_tokens_by_ttl,
    )

    if operation == "Converse":
        _end_request(ctx, event, result)
        return result
    if operation == "ConverseStream":
        if "stream" in result:
            result["stream"] = make_botocore_converse_traced_stream(result["stream"], ctx, event)
        return result

    body = result["body"]
    result["body"] = make_botocore_streaming_body_traced_stream(body, ctx, event)
    return result


def _region_from_arn(arn):
    # arn:aws:bedrock:<region>:<account>:application-inference-profile/<id>
    parts = arn.split(":")
    return parts[3] if len(parts) > 4 and parts[3] else None


def _foundation_model_id_from_profile(response):
    """Return the model id backing this application inference profile, or None."""
    models = response.get("models") or []
    if not models:
        return None
    model_arn = models[0].get("modelArn") or ""
    return model_arn.rsplit("/", 1)[-1] or None


def _frozen_credentials(instance):
    """Snapshot the runtime client's credentials to reuse on the control-plane client.
    No public API exposes them, so fall through the private paths; None if absent.
    """
    get_credentials = getattr(instance, "_get_credentials", None)
    credentials = get_credentials() if callable(get_credentials) else None
    if credentials is None:
        credentials = getattr(getattr(instance, "_request_signer", None), "_credentials", None)
    return credentials.get_frozen_credentials() if credentials is not None else None


def _fetch_inference_profile_base_model(instance, profile_arn):
    """Resolve `profile_arn` to its base foundation-model id via ``bedrock:GetInferenceProfile``,
    reusing the runtime client's credentials and region, and cache it. Returns the id or None.

    Never raises into the caller: any failure backs the ARN off (retried later, never
    permanently) and is logged. Even credential lookup, which can trigger a signer/SSO
    refresh, runs in the guard.
    """
    try:
        import botocore.config
        import botocore.session

        frozen = _frozen_credentials(instance)
        if frozen is None:
            _note_resolve_failure(profile_arn, "no credentials on the client")
            return None
        # Bound this hidden call so a slow/hung GetInferenceProfile can't stall the caller's
        # request. No in-call retries: a failure backs off and a future request retries.
        resolve_config = botocore.config.Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
        base_config = getattr(instance, "_client_config", None)
        client_config = base_config.merge(resolve_config) if base_config is not None else resolve_config
        client = botocore.session.get_session().create_client(
            "bedrock",
            region_name=_region_from_arn(profile_arn) or instance.meta.region_name,
            aws_access_key_id=frozen.access_key,
            aws_secret_access_key=frozen.secret_key,
            aws_session_token=frozen.token,
            config=client_config,
        )
        token = _resolve_inference_profile_in_progress.set(True)
        try:
            response = client.get_inference_profile(inferenceProfileIdentifier=profile_arn)
        finally:
            _resolve_inference_profile_in_progress.reset(token)
        base_model_id = _foundation_model_id_from_profile(response)
    except Exception:
        _note_resolve_failure(profile_arn, "GetInferenceProfile call failed", exc_info=True)
        return None

    if not base_model_id:
        _note_resolve_failure(profile_arn, "no underlying foundation model in the profile")
        return None
    record_inference_profile(profile_arn, base_model_id)
    return base_model_id


def _note_resolve_failure(profile_arn, reason, exc_info=False) -> None:
    """Back off the profile after a failed resolution (retried later, never permanently) and
    log it: warn on the first failure, debug on repeats so a persistently unresolvable profile
    doesn't spam warnings.
    """
    delay, count = record_resolve_failure(profile_arn)
    if count <= 1:
        log.warning(
            "Bedrock inference profile %s could not be resolved (%s); skipping future resolution attempts for ~%ds",
            profile_arn,
            reason,
            int(delay),
            exc_info=exc_info,
        )
    else:
        log.debug(
            "Bedrock inference profile %s still unresolved (%s, attempt %d); "
            "skipping future resolution attempts for ~%ds",
            profile_arn,
            reason,
            count,
            int(delay),
        )


def _resolve_application_inference_profile(model_id, model_provider, model_name, instance=None, llmobs_enabled=False):
    """If model_id is an application-inference-profile ARN whose base model can be
    resolved, return (model_id, model_provider, model_name) with model_id replaced by
    the base model id instead of the opaque ARN. Otherwise return the inputs unchanged.

    The base model is taken from the cache (populated by the langchain integration) or,
    when ``DD_BOTOCORE_BEDROCK_RESOLVE_INFERENCE_PROFILE`` is enabled and LLM Obs is
    enabled for this call, resolved with an extra ``bedrock:GetInferenceProfile`` call
    and cached. The extra call is skipped for APM-only usage since it only benefits
    LLM Obs cost data - a cache hit still applies either way.

    Overriding model_id matters because the LLM Obs annotator reads the request's
    ``model_id`` first and only falls back to ``model_name``.
    """
    if not isinstance(model_id, str) or "application-inference-profile/" not in model_id:
        return model_id, model_provider, model_name
    base_model_id = lookup_inference_profile(model_id)
    if (
        not base_model_id
        and instance is not None
        and llmobs_enabled
        and config.botocore["bedrock_resolve_inference_profile"]
    ):
        # Single-flight + backoff gate: only one thread attempts a given ARN at a time, and
        # only once its backoff window has elapsed. Others keep the opaque id for this call.
        with begin_resolve(model_id) as claimed:
            if claimed:
                base_model_id = _fetch_inference_profile_base_model(instance, model_id)
    if not base_model_id:
        return model_id, model_provider, model_name
    new_provider, new_name = parse_model_id(base_model_id)
    return base_model_id, new_provider, new_name


def _request_model(model_id, instance):
    """The (model_id, model_provider, model_name) products record for a request sending ``model_id``."""
    model_provider, model_name = parse_model_id(model_id)
    return _resolve_application_inference_profile(
        model_id, model_provider, model_name, instance, llmobs_enabled=config._llmobs_enabled
    )


def _send(span, request, params, send_kwargs, instance, original_func, args, kwargs):
    """Issue one attempt of the call, sending send_kwargs["model"] and recording it as the request's model.

    A product taking part in sending (model A/B) may change the model between attempts. params is the dict
    botocore builds for this call, so it is ours to change.
    """
    model_id = send_kwargs["model"]
    if model_id != params.get("modelId"):
        params["modelId"] = model_id
        model_id, model_provider, model_name = _request_model(model_id, instance)
        request.update(model_id=model_id, model_name=model_name, model_provider=model_provider)
        span._set_attribute("bedrock.request.model_provider", model_provider)
        span._set_attribute("bedrock.request.model", model_name)
    return original_func(*args, **kwargs)


def _send_request(ctx, request, operation, params, instance, original_func, args, kwargs):
    """Send the request, letting a product that takes part in sending (model A/B) wrap the attempt."""
    span = span_from_context(ctx)
    send_kwargs = {"model": params.get("modelId")}
    send = lambda: _send(span, request, params, send_kwargs, instance, original_func, args, kwargs)  # noqa: E731
    if not core.has_listeners(LlmRequestSendEvent.event_name):
        return send()
    event = LlmRequestSendEvent(
        component=BEDROCK_COMPONENT,
        request_kwargs=send_kwargs,
        span=span,
        instance=instance,
        operation_id=operation,
    )
    core.dispatch_event(event)
    return event.invoke(send) if event.invoke is not None else send()


def patched_bedrock_api_call(original_func, instance, args, kwargs, function_vars):
    params = function_vars.get("params")
    operation = function_vars.get("operation")
    model_id, model_provider, model_name = _request_model(params.get("modelId"), instance)
    # What products read when the span finishes. The response handling adds the request parameters
    # ("request_params"), the token usage ("usage") and, for Converse, the "stop_reason".
    request: dict[str, Any] = {"model_id": model_id, "model_name": model_name, "model_provider": model_provider}
    event = LlmRequestEvent(
        component=BEDROCK_COMPONENT,
        integration_config=config.botocore,
        span_name=function_vars.get("trace_operation"),
        service=schematize_service_name(
            "{}.{}".format(ext_service(None, int_config=config.botocore), function_vars.get("endpoint_name"))
        ),
        resource=operation,
        # Bedrock runtime spans are not measured.
        measured=False,
        provider=model_provider,
        model=model_name,
        tags={"bedrock.request.model_provider": model_provider, "bedrock.request.model": model_name},
        # Embeddings are traced, but not submitted to products.
        submit_to_llmobs="embed" not in model_name,
        request_kwargs=request,
        # Products read the endpoint from the client to detect proxied requests.
        instance=instance,
        operation=operation,
    )
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        try:
            handle_bedrock_request(request, operation, params)
            result = _send_request(ctx, request, operation, params, instance, original_func, args, kwargs)
            return handle_bedrock_response(ctx, event, result)
        except Exception:
            _end_request(ctx, event, exc_info=sys.exc_info())
            raise
