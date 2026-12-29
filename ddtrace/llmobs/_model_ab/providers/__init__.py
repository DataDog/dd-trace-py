"""What model A/B needs to know about each provider it can swap models for.

A provider is eligible only against its own official API: behind a proxy or a compatible endpoint we cannot
know which models are served, so a swapped-in model could break the call. Each provider also decides which of
its errors may come from the assigned model, so the call falls back to the original one only on those.
"""

from typing import Callable
from typing import NamedTuple
from typing import Optional

from ddtrace.llmobs._model_ab.providers import anthropic
from ddtrace.llmobs._model_ab.providers import bedrock
from ddtrace.llmobs._model_ab.providers import google
from ddtrace.llmobs._model_ab.providers import openai


OPENAI = "openai"
ANTHROPIC = "anthropic"
BEDROCK = "bedrock"
GOOGLE = "google"


class Provider(NamedTuple):
    # Whether a request sent to this base URL goes to the provider's official API.
    is_official_base_url: Callable[[str], bool]
    # False only when the error clearly was not caused by the swapped-in model.
    is_model_attributable_error: Callable[[BaseException], bool]
    # The short reason recorded as _dd.ab_error when the call falls back.
    error_reason: Callable[[BaseException], str]


PROVIDERS = {
    OPENAI: Provider(openai.is_official_base_url, openai.is_model_attributable_error, openai.error_reason),
    ANTHROPIC: Provider(anthropic.is_official_base_url, anthropic.is_model_attributable_error, anthropic.error_reason),
    BEDROCK: Provider(bedrock.is_official_base_url, bedrock.is_model_attributable_error, bedrock.error_reason),
    GOOGLE: Provider(google.is_official_base_url, google.is_model_attributable_error, google.error_reason),
}


def get_provider(name: str) -> Optional[Provider]:
    return PROVIDERS.get(name)
