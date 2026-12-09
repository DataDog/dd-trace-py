"""Whether an LLM call may have its model swapped.

A call is eligible for model A/B only if every criterion below holds. Eligibility is evaluated (and
tagged) even when no experiment exists, so the UI can tell which ML apps the one-click experience
can be offered for at all.
"""

from collections.abc import Mapping
from typing import Any
from typing import NamedTuple
from typing import Optional
from urllib.parse import urlparse

from ddtrace import config
from ddtrace.contrib.internal.openai._constants import BASE_URL as OPENAI_BASE_URL
from ddtrace.llmobs._constants import CACHED_LLMOBS_ROUTING_CTX_KEY
from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._model_ab import resolve
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import IN_OFFLINE_EXPERIMENT_EVALUATION
from ddtrace.llmobs._utils import _get_nearest_llmobs_ancestor


# Reasons a call is not eligible for model A/B, logged at debug level.
NO_MODEL = "no_model"
MODEL_IN_EXTRA_BODY = "model_in_extra_body"
UNKNOWN_PROVIDER = "unknown_provider"
OFFLINE_EXPERIMENT = "offline_experiment"
NO_ENV = "no_env"
FLAGS_UNAVAILABLE = "flags_unavailable"
ROUTED = "routed"

# OpenAI's API host; its regional data residency hosts (e.g. eu.api.openai.com) are subdomains of it.
# An OpenAI-compatible endpoint is not enough: we cannot know which models a proxy actually serves,
# so swapping one in could break the call. Azure is excluded for v1: its "model" is a deployment name,
# and a swapped-in deployment may not exist. Anthropic's OpenAI-compatible endpoint is excluded too:
# the fallback reads OpenAI's error responses.
OPENAI_API_HOST = "api.openai.com"

# Providers a call may come from; only these can be eligible.
OPENAI = "openai"


class Eligibility(NamedTuple):
    eligible: bool
    reason: Optional[str] = None


def check_eligibility(span: _LLMObsSpan, kwargs: dict[str, Any], provider: str) -> Eligibility:
    """Return whether this call may be overridden, and if not, which criterion rejected it.

    The provider is judged by the client's base URL, which the integration already recorded on the
    span when it started it - so nothing needs to thread it down here.
    """
    model = kwargs.get("model")
    if not isinstance(model, str) or not model.strip():
        return Eligibility(False, NO_MODEL)
    # Process-wide and cheap, and what rejects most calls, so checked before the per-call work below.
    if not config.env:
        return Eligibility(False, NO_ENV)
    # Agentless LLMObs never resolves managed flags (prompts skips them too), so no override can apply.
    if config._llmobs_agentless_enabled or not resolve.flags_available():
        return Eligibility(False, FLAGS_UNAVAILABLE)
    # The SDK merges extra_body over the request, so a model there is the one sent, whatever we swap.
    extra_body = kwargs.get("extra_body")
    if isinstance(extra_body, Mapping) and "model" in extra_body:
        return Eligibility(False, MODEL_IN_EXTRA_BODY)
    if not _is_eligible_provider(span, provider):
        return Eligibility(False, UNKNOWN_PROVIDER)
    if _in_offline_experiment(span):
        return Eligibility(False, OFFLINE_EXPERIMENT)
    # Flags and exposures are the default organization's; a call routed to another one must not use them.
    if span._get_ctx_item(CACHED_LLMOBS_ROUTING_CTX_KEY) is not None or get_routing_context() is not None:
        return Eligibility(False, ROUTED)
    return Eligibility(True)


def _is_eligible_provider(span: _LLMObsSpan, provider: str) -> bool:
    if provider == OPENAI:
        # The openai integration records the base URL of the requests it traces under its own key; spans
        # LLMObs starts itself carry REQUEST_BASE_URL.
        base_url = span._get_ctx_item(OPENAI_BASE_URL) or span._get_ctx_item(REQUEST_BASE_URL)
        return bool(base_url) and _is_openai_host(urlparse(str(base_url)).hostname)
    return False


def _is_openai_host(host: Optional[str]) -> bool:
    return host is not None and (host == OPENAI_API_HOST or host.endswith("." + OPENAI_API_HOST))


def _in_offline_experiment(span: _LLMObsSpan) -> bool:
    # Evaluators (e.g. an LLM judge) run after the experiment span closes, so they carry no experiment id.
    if IN_OFFLINE_EXPERIMENT_EVALUATION.get():
        return True
    # Offline experiments propagate their id as baggage; it can also sit on the span or an ancestor.
    if span.context.get_baggage_item(EXPERIMENT_ID_KEY):
        return True
    current: Optional[_LLMObsSpan] = span
    while current is not None:
        if current._get_ctx_item(EXPERIMENT_ID_KEY):
            return True
        current = _get_nearest_llmobs_ancestor(current)
    return False
