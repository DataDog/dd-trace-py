"""One-shot fetching of target-client precomputed assignments."""

import json
import logging
import time
from typing import Any
from typing import Literal
from typing import Optional
from urllib.parse import urlencode

from openfeature.evaluation_context import EvaluationContext

from ddtrace.internal.http_client import HTTPClient
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import TimedOutError
from ddtrace.internal.openfeature._client_fingerprint import _FLAG_KEY_SHA256_CAPABILITY
from ddtrace.internal.openfeature._client_fingerprint import read_client_capabilities
from ddtrace.internal.openfeature._configuration import FlagsConfiguration
from ddtrace.internal.openfeature._fetch_rules import _SITES
from ddtrace.internal.openfeature._fetch_rules import ConfigurationFetchError
from ddtrace.internal.openfeature._fetch_rules import FlagSelection
from ddtrace.internal.openfeature._fetch_rules import _diagnostic
from ddtrace.internal.openfeature._fetch_rules import _invalid as invalid_option
from ddtrace.internal.openfeature._fetch_rules import _selection
from ddtrace.internal.openfeature._precomputed_configuration import _decode_precomputed
from ddtrace.internal.openfeature._precomputed_context import snapshot_context
from ddtrace.internal.openfeature._precomputed_policy import acknowledges_policy
from ddtrace.internal.openfeature._precomputed_policy import requested_policy
from ddtrace.version import __version__


_log = get_logger(__name__)


def fetch_precomputed_configuration(
    *,
    distribution_channel: Literal["client"],
    client_token: str,
    env: str,
    context: EvaluationContext,
    site: str = "datadoghq.com",
    application_id: Optional[str] = None,
    client_fingerprint: Optional[str] = None,
    flag_selection: Optional[FlagSelection] = None,
    experimentation_opt_out_mode: str = "disabled",
    timeout_ms: int = 5000,
    logger: Optional[logging.Logger] = None,
    api_key: Optional[str] = None,
) -> FlagsConfiguration:
    """Fetch context-bound client assignments without a provider, polling, or tracking.

    :param distribution_channel: Required; only ``client`` is supported.
    :param client_token: Client-distribution credential. API keys are not accepted.
    :param env: Datadog environment.
    :param context: OpenFeature context containing plain JSON attributes.
    :param client_fingerprint: Opaque target-client fingerprint used to validate
        response compatibility. Unknown capabilities are ignored.
    :param flag_selection: Optional tags/key patterns; invalid selections are dropped with diagnostics.
    :param experimentation_opt_out_mode: ``disabled`` (default), ``immediate``, or ``future_experiments_only``.
    :param timeout_ms: Full request and body deadline, default 5000 milliseconds.
    :raises ConfigurationFetchError: Sanitized validation, request, or decoding failure.
    """
    if distribution_channel != "client" or api_key is not None:
        raise invalid_option("distribution_channel or credentials")
    for name, value in (("client_token", client_token), ("application_id", application_id)):
        if value is None and name == "application_id":
            continue
        if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise invalid_option(name)
    if not isinstance(site, str) or site not in _SITES:
        raise invalid_option("site")
    if not isinstance(env, str) or not env.strip():
        raise invalid_option("env")
    if type(timeout_ms) is not int or not 0 < timeout_ms <= 2147483647:
        raise invalid_option("timeout_ms")
    failure = None
    try:
        query = urlencode({"dd_env": env})
        capabilities = read_client_capabilities(client_fingerprint)
    except (ValueError, TypeError, RecursionError):
        failure = invalid_option("env or client_fingerprint")
    if failure is not None:
        raise failure
    try:
        bound_context = snapshot_context(context)
        policy = requested_policy(bound_context, experimentation_opt_out_mode)
    except (ValueError, TypeError, OverflowError, RecursionError):
        failure = invalid_option("context or experimentation_opt_out_mode (plain JSON values required)")
    if failure is not None:
        raise failure
    logger = logger if logger is not None else _log
    selected = _selection(flag_selection, logger)
    attributes: dict[str, Any] = {
        "env": {"dd_env": env},
        "source": {"sdk_name": "python", "sdk_version": __version__},
        "subject": {
            "targeting_key": bound_context.get("targetingKey") or "",
            "targeting_attributes": {
                key: value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), allow_nan=False)
                for key, value in bound_context.items()
            },
        },
    }
    if selected:
        attributes["flag_selection"] = {
            "tags": [value for key, value in selected if key == "selected_flag_tags"],
            "key_patterns": [value for key, value in selected if key == "selected_flag_key_patterns"],
        }
    if policy is not None:
        attributes["evaluation_options"] = {"experimentation_opt_out_mode": policy[0]}
    headers = [
        ("Accept", "application/vnd.api+json"),
        ("Content-Type", "application/vnd.api+json"),
        ("dd-client-token", client_token),
    ]
    if application_id is not None:
        headers.append(("dd-application-id", application_id))
    body = json.dumps(
        {"data": {"type": "precompute-assignments-request", "attributes": attributes}},
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    fetched_at = time.time() * 1000
    response = None
    try:
        client = HTTPClient(
            "https://preview.ff-cdn." + site, timeout_ms=timeout_ms, max_retries=0, treat_http_errors_as_errors=False
        )
        response = client.post("/precompute-assignments?" + query, headers=headers, body=body)
    except TimedOutError:
        failure = ConfigurationFetchError("timeout", "Configuration fetch timed out")
    except Exception:
        failure = ConfigurationFetchError("transport", "Configuration request failed")
    if failure is not None:
        raise failure
    if response is None:
        raise ConfigurationFetchError("transport", "Configuration request failed")
    if response.status_code != 200:
        raise ConfigurationFetchError(
            "http", "Configuration fetch returned an unsuccessful HTTP status", response.status_code
        )
    if selected and response.header("DD-Flag-Selection-Ignored"):
        _diagnostic(logger, "server_ignored_selection")
    content_type = (response.header("content-type") or "").split(";")[0].strip().lower()
    if content_type not in ("application/json", "application/vnd.api+json"):
        raise ConfigurationFetchError("invalid_response", "Expected a JSON configuration response")
    raw = b""
    try:
        raw = response.body()
    except TimedOutError:
        failure = ConfigurationFetchError("timeout", "Configuration fetch timed out")
    except Exception:
        failure = ConfigurationFetchError("transport", "Configuration response could not be read")
    if failure is not None:
        raise failure
    result = None
    try:
        result = _decode_precomputed(
            {
                "response": raw.decode("utf-8"),
                "context": bound_context,
                "fetchedAt": fetched_at,
                **({"etag": response.header("etag")} if response.header("etag") is not None else {}),
            }
        )
    except (ValueError, TypeError, RecursionError, OverflowError):
        failure = ConfigurationFetchError("decode", "Invalid precomputed configuration response")
    if failure is not None:
        raise failure
    if result is None:
        raise ConfigurationFetchError("decode", "Invalid precomputed configuration response")
    if not acknowledges_policy(result._attributes, policy):
        raise ConfigurationFetchError("decode", "The assignment response did not acknowledge experimentation opt-out")
    if result._salt is not None and _FLAG_KEY_SHA256_CAPABILITY not in capabilities:
        raise ConfigurationFetchError("decode", "Configuration encoding was not advertised by the target client")
    return FlagsConfiguration(precomputed=result)
