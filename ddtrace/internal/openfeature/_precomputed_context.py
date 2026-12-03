"""Translate a portable context binding into the Python OpenFeature model."""

from typing import Optional

from openfeature.evaluation_context import EvaluationContext

from ddtrace.internal.openfeature._configuration import FlagsConfiguration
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
