"""Deprecated location for the AI Guard public SDK.

AI Guard has moved to the top-level ``ddtrace.aiguard`` package. This module
re-exports the public symbols from their new home and emits a
``DDTraceDeprecationWarning`` on first access. It will be removed in 5.0.0.
"""

import typing

import ddtrace.aiguard as _aiguard
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate


# The public package loads SDK symbols lazily, so reading its export list
# keeps the client stack unloaded until a symbol is accessed.
_PUBLIC = frozenset(_aiguard.__all__)

# Load the Strands integration only when one of its classes is accessed.
_STRANDS = frozenset({"AIGuardStrandsPlugin", "AIGuardStrandsHookProvider"})


def __getattr__(name: str) -> typing.Any:
    if name in _PUBLIC or name in _STRANDS:
        deprecate(
            prefix="ddtrace.appsec.ai_guard is deprecated",
            message="Import from ddtrace.aiguard instead.",
            removal_version="5.0.0",
            category=DDTraceDeprecationWarning,
        )
        if name in _STRANDS:
            from ddtrace.aiguard.integrations import strands

            attr = getattr(strands, name)
        else:
            attr = getattr(_aiguard, name)

        globals()[name] = attr  # cache so we warn at most once per symbol
        return attr
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Computed (not a literal) so the lazily-resolved names don't trip ruff's F822.
__all__ = sorted(_PUBLIC | _STRANDS)
