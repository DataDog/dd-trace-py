"""Translate a portable context binding into the Python OpenFeature model."""

from typing import Any
from typing import Optional
from typing import cast

from openfeature.evaluation_context import EvaluationContext

from ddtrace.internal.openfeature._configuration import FlagsConfiguration
from ddtrace.internal.utils.immutable import clone_json
from ddtrace.internal.utils.immutable import thaw


def get_precomputed_context(configuration: FlagsConfiguration) -> Optional[EvaluationContext]:
    """Return a detached context, or None for an unbound configuration.

    :param configuration: A parsed portable configuration.
    :returns: The context bound to its precomputed assignments, if present.
    """
    if not isinstance(configuration, FlagsConfiguration):
        raise TypeError("Expected a FlagsConfiguration")
    if configuration.precomputed is None or configuration.precomputed._context is None:
        return None
    context = thaw(configuration.precomputed._context)
    targeting_key = context.pop("targetingKey", None)
    return EvaluationContext(targeting_key=targeting_key, attributes=context)


def snapshot_context(context: EvaluationContext) -> dict[str, Any]:
    """Detach targeting data and discard the reserved assignment token."""
    if not isinstance(context, EvaluationContext) or type(context.attributes) is not dict:
        raise ValueError("Invalid evaluation context")
    if context.targeting_key is not None and not isinstance(context.targeting_key, str):
        raise ValueError("Invalid evaluation context")
    if context.targeting_key is None and "targetingKey" in context.attributes:
        raise ValueError("Use targeting_key for the reserved targeting key")
    value = clone_json({key: child for key, child in context.attributes.items() if key != "dd_assignment_token"})
    value.pop("targetingKey", None)
    if context.targeting_key is not None:
        value["targetingKey"] = context.targeting_key
    return cast(dict[str, Any], value)
