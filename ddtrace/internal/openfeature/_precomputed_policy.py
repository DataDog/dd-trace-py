"""Opt-out acknowledgement checks for context-bound precomputed responses."""

from typing import Any
from typing import Optional

from ddtrace.internal.utils.iso8601 import parse_iso8601_instant


def requested_policy(context: dict[str, Any], mode: str) -> Optional[tuple[str, tuple[int, str]]]:
    if mode not in ("disabled", "immediate", "future_experiments_only"):
        raise ValueError("Invalid experimentation opt-out mode")
    if mode == "disabled" or "dd_experimentation_opt_out_at" not in context:
        return None
    instant = parse_iso8601_instant(context["dd_experimentation_opt_out_at"])
    if instant is None:
        raise ValueError("Invalid experimentation opt-out timestamp")
    return mode, instant


def acknowledges_policy(attributes: Any, policy: Optional[tuple[str, tuple[int, str]]]) -> bool:
    acknowledgement = attributes.get("evaluation_options", {})
    mode = acknowledgement.get("experimentation_opt_out_mode")
    if policy is None:
        return acknowledgement.get("experimentation_opt_out") is not True and mode not in (
            "immediate",
            "future_experiments_only",
        )
    if policy[0] == "immediate":
        return acknowledgement.get("experimentation_opt_out") is True and (
            "experimentation_opt_out_mode" not in acknowledgement or mode == "immediate"
        )
    return bool(
        mode == policy[0] and parse_iso8601_instant(acknowledgement.get("dd_experimentation_opt_out_at")) == policy[1]
    )
