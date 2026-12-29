"""OpenAI's API and Azure OpenAI, reached through the openai SDK (directly or through LangChain)."""

from typing import Optional
from urllib.parse import urlparse


# OpenAI's API host; its regional data residency hosts (e.g. eu.api.openai.com) are subdomains of it.
# An OpenAI-compatible endpoint is not enough: we cannot know which models a proxy actually serves.
# Anthropic's OpenAI-compatible endpoint is excluded too: the fallback reads OpenAI's error responses.
OPENAI_API_HOST = "api.openai.com"
# Azure OpenAI resource hosts, <resource>.openai.azure.com and <resource>.cognitiveservices.azure.com.
AZURE_OPENAI_HOST_SUFFIXES = (".openai.azure.com", ".cognitiveservices.azure.com")

# 429 codes for account-wide credit and spend limits, which no other model avoids (rate limits, by
# contrast, are per model). https://developers.openai.com/api/docs/guides/error-codes
_ACCOUNT_LIMIT_CODES = frozenset(
    {
        "insufficient_quota",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
    }
)


def is_official_base_url(base_url: str) -> bool:
    url = urlparse(base_url)
    if _is_openai_host(url.hostname):
        return True
    # Azure routes by the deployment in the URL. With none there, the SDK puts the body's model in the URL, so
    # the swap selects the deployment; with one there, a swapped model would be ignored but still recorded.
    return _is_azure_host(url.hostname) and "/deployments/" not in url.path + "/"


def _is_openai_host(host: Optional[str]) -> bool:
    return host is not None and (host == OPENAI_API_HOST or host.endswith("." + OPENAI_API_HOST))


def _is_azure_host(host: Optional[str]) -> bool:
    return host is not None and host.endswith(AZURE_OPENAI_HOST_SUFFIXES)


def is_model_attributable_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int) or status < 400:
        # No error response: a connection failure or timeout (the request may have run, and been billed),
        # or an exception raised before sending. Nothing points at the model.
        return False
    if status == 401:  # the API key, the same for every model
        return False
    if getattr(exc, "code", None) in _ACCOUNT_LIMIT_CODES or getattr(exc, "type", None) == "insufficient_quota":
        return False
    return True


def error_reason(exc: BaseException) -> str:
    return getattr(exc, "code", None) or type(exc).__name__
