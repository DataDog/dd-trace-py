"""Amazon Bedrock's runtime API, reached through botocore (directly or through a framework such as LangChain)."""

import re
from urllib.parse import urlparse


# The public bedrock-runtime endpoints, FIPS and China regions included. A custom endpoint_url, a VPC endpoint
# or a gateway is not enough: we cannot know which models it serves or how it maps model ids.
_OFFICIAL_HOST = re.compile(r"bedrock-runtime(-fips)?\.[a-z0-9-]+\.amazonaws\.com(\.cn)?")

# Error codes for the caller's credentials or request signature, the same for every model.
# https://docs.aws.amazon.com/bedrock/latest/APIReference/CommonErrors.html
_AUTH_ERROR_CODES = frozenset(
    code.lower()
    for code in (
        "UnrecognizedClientException",
        "InvalidSignatureException",
        "IncompleteSignature",
        "MissingAuthenticationToken",
        "MissingAuthenticationTokenException",
        "InvalidClientTokenId",
        "ExpiredToken",
        "ExpiredTokenException",
        "RequestExpired",
        "SignatureDoesNotMatch",
        "OptInRequired",
    )
)


def is_official_base_url(base_url: str) -> bool:
    # botocore records the client's endpoint URL; a bare host is accepted too.
    host = urlparse(base_url).hostname if "//" in base_url else base_url
    return host is not None and _OFFICIAL_HOST.fullmatch(host.lower()) is not None


def _error_code(exc: BaseException) -> str:
    # botocore's ClientError carries the parsed error response; anything else raised has none.
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    code = error.get("Code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else ""


def is_model_attributable_error(exc: BaseException) -> bool:
    # No error response: a connection failure, a timeout, a parameter validation error or missing credentials,
    # raised before or without an answer from Bedrock. Nothing points at the model.
    code = _error_code(exc)
    if not code:
        return False
    # Everything else may come from the model: access and quotas are granted per model and region on Bedrock.
    return code.lower() not in _AUTH_ERROR_CODES


def error_reason(exc: BaseException) -> str:
    return _error_code(exc) or type(exc).__name__
