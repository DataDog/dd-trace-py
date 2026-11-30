"""One-shot protobuf rules fetching, independent of provider and source lifecycle."""

import logging
import time
from typing import Any
from typing import Optional
from typing import TypedDict
from urllib.parse import quote
from urllib.parse import urlencode

from ddtrace.internal.http_client import HTTPClient
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import TimedOutError
from ddtrace.internal.openfeature._configuration import FlagsConfiguration
from ddtrace.internal.openfeature._configuration import _configuration_from_binary
from ddtrace.version import __version__


_log = get_logger(__name__)
_SITES = frozenset(
    (
        "datadoghq.com",
        "us3.datadoghq.com",
        "us5.datadoghq.com",
        "ap1.datadoghq.com",
        "ap2.datadoghq.com",
        "uk1.datadoghq.com",
        "datadoghq.eu",
        "datad0g.com",
    )
)
_WHITE_SPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


class FlagSelection(TypedDict, total=False):
    """Select the union of flags matching tags or wildcard key patterns."""

    tags: list[str]
    key_patterns: list[str]


class ConfigurationFetchError(Exception):
    """A sanitized configuration-loading failure, not an evaluation error."""

    def __init__(self, code: str, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _invalid(option: str) -> ConfigurationFetchError:
    return ConfigurationFetchError("invalid_options", "Invalid configuration fetch options: " + option)


def _diagnostic(logger: Any, reason: str) -> None:
    logger.warning("Feature Flags: flag_selection was not applied (%s); loading the full configuration", reason)


def _selection(selection: Any, logger: Any) -> list[tuple[str, str]]:
    if selection is None:
        return []
    try:
        if not isinstance(selection, dict):
            raise ValueError()
        lists = []
        for name in ("tags", "key_patterns"):
            values = selection.get(name)
            if values is None:
                values = []
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError()
            normalized = sorted(
                {value.strip(_WHITE_SPACE) for value in values} - {""}, key=lambda value: value.encode("utf-8")
            )
            if len(normalized) > 31 or any(len(value.encode("utf-8")) > 200 for value in normalized):
                raise ValueError()
            lists.append(normalized)
        return [("selected_flag_tags", value) for value in lists[0]] + [
            ("selected_flag_key_patterns", value) for value in lists[1]
        ]
    except Exception:
        _diagnostic(logger, "invalid_or_over_limit_selection")
        return []


def fetch_rules_configuration(
    *,
    env: str,
    distribution_channel: str = "server",
    api_key: Optional[str] = None,
    client_token: Optional[str] = None,
    site: str = "datadoghq.com",
    flag_selection: Optional[FlagSelection] = None,
    timeout_ms: int = 5000,
    logger: Optional[logging.Logger] = None,
) -> FlagsConfiguration:
    """Fetch and parse context-independent rules without initializing a provider.

    :param env: Datadog environment name.
    :param distribution_channel: ``server`` (default) or ``client``. Only client
        rules are suitable for forwarding to a browser or mobile client.
    :param api_key: Server credential; must not accompany client distribution.
    :param client_token: Client credential; must not accompany server distribution.
    :param site: Datadog site, default ``datadoghq.com``.
    :param flag_selection: Optional tags and key patterns. Invalid or over-limit
        selections are not sent; diagnostics report that the full set is loaded.
    :param timeout_ms: Request and body deadline, default 5000 milliseconds.
    :param logger: Selection diagnostic logger; defaults to the SDK logger.
    :raises ConfigurationFetchError: On invalid options, HTTP, timeout, transport,
        response validation, or protobuf decoding failure.
    """
    if distribution_channel not in ("server", "client"):
        raise _invalid("distribution_channel")
    if (distribution_channel == "server" and client_token is not None) or (
        distribution_channel == "client" and api_key is not None
    ):
        raise _invalid("credentials")
    credential = api_key if distribution_channel == "server" else client_token
    if (
        not isinstance(credential, str)
        or not credential.strip()
        or any(ord(value) < 32 or ord(value) == 127 for value in credential)
    ):
        raise _invalid("credentials")
    if not isinstance(env, str) or not env.strip():
        raise _invalid("env")
    invalid_env = False
    try:
        env.encode("utf-8")
    except UnicodeError:
        invalid_env = True
    if invalid_env:
        raise _invalid("env")
    if not isinstance(site, str) or site not in _SITES:
        raise _invalid("site")
    if type(timeout_ms) is not int or not 0 < timeout_ms <= 2147483647:
        raise _invalid("timeout_ms")
    logger = logger if logger is not None else _log
    query = [("dd_env", env)]
    selected = _selection(flag_selection, logger)
    path = "/api/v2/feature-flagging/config/rules-based/" + distribution_channel
    origin = "https://ufc-" + distribution_channel + ".ff-cdn." + site
    request_path = path + "?" + urlencode(query + selected, quote_via=quote, safe="")
    if len((origin + request_path).encode("ascii")) > 8192 and selected:
        _diagnostic(logger, "url_too_long")
        selected = []
        request_path = path + "?" + urlencode(query, quote_via=quote, safe="")
    headers = [
        ("Accept", "application/protobuf"),
        ("dd-api-key" if distribution_channel == "server" else "dd-client-token", credential),
        ("DD-Client-Library-Language", "python"),
        ("DD-Client-Library-Version", __version__),
    ]
    fetched_at = time.time() * 1000
    failure = None
    response = None
    try:
        # The native client bounds the full request/body, does not follow redirects,
        # and performs no automatic retry with max_retries=0.
        client = HTTPClient(origin, timeout_ms=timeout_ms, max_retries=0, treat_http_errors_as_errors=False)
        response = client.get(request_path, headers=headers)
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
    content_type = response.header("content-type") or ""
    if content_type.split(";")[0].strip().lower() != "application/protobuf":
        raise ConfigurationFetchError("invalid_response", "Expected a protobuf configuration response")
    body = response.body()
    if not body:
        raise ConfigurationFetchError("invalid_response", "Configuration response was empty")
    configuration = None
    try:
        configuration = _configuration_from_binary(body, fetched_at, response.header("etag"))
    except (TypeError, ValueError):
        failure = ConfigurationFetchError("decode", "Configuration protobuf could not be decoded")
    if failure is not None:
        raise failure
    if configuration is None:
        raise ConfigurationFetchError("decode", "Configuration protobuf could not be decoded")
    return configuration
