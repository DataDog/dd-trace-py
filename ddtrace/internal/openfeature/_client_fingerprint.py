"""Read target-client wire support without treating SDK identity as authority."""

import json
from typing import Optional

from ddtrace.internal.openfeature._precomputed_configuration import _reject_constant


_FLAG_KEY_SHA256_CAPABILITY = "assignment-encoding-flag-key-256-v1"


def read_client_capabilities(fingerprint: Optional[str]) -> frozenset[str]:
    if fingerprint is None:
        return frozenset()
    if not isinstance(fingerprint, str):
        raise ValueError("Invalid client fingerprint")
    value = json.loads(fingerprint, parse_constant=_reject_constant)
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError("Invalid client fingerprint")
    sdk = value.get("sdk")
    capabilities = value.get("capabilities")
    if (
        not isinstance(sdk, dict)
        or not isinstance(sdk.get("name"), str)
        or not sdk["name"]
        or not isinstance(sdk.get("version"), str)
        or not sdk["version"]
        or not isinstance(capabilities, list)
        or any(not isinstance(capability, str) for capability in capabilities)
    ):
        raise ValueError("Invalid client fingerprint")
    return frozenset(capability for capability in capabilities if capability == _FLAG_KEY_SHA256_CAPABILITY)
