"""Whether an LLM call may have its model swapped.

A call is eligible for model A/B only if every criterion below holds. Eligibility is evaluated (and
tagged) even when no experiment exists, so the UI can tell which ML apps the one-click experience
can be offered for at all.
"""

from collections.abc import Mapping
from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace import config
from ddtrace.contrib.internal.openai._constants import BASE_URL as OPENAI_BASE_URL
from ddtrace.llmobs._constants import CACHED_LLMOBS_ROUTING_CTX_KEY
from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._model_ab import resolve
from ddtrace.llmobs._model_ab.providers import OPENAI
from ddtrace.llmobs._model_ab.providers import get_provider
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
    rules = get_provider(provider)
    if rules is None:
        return False
    # Integrations record the base URL of the request on the span under REQUEST_BASE_URL; the openai integration
    # records it under its own key.
    base_url = span._get_ctx_item(REQUEST_BASE_URL)
    if not base_url and provider == OPENAI:
        base_url = span._get_ctx_item(OPENAI_BASE_URL)
    return bool(base_url) and rules.is_official_base_url(str(base_url))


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
