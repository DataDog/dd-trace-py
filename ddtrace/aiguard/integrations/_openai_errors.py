"""OpenAI-compatible AI Guard abort errors.

.. warning::

    **MANDATORY: import this module LAZILY (inside a function body), NEVER at
    module top level.** It imports the optional ``openai`` SDK eagerly at import
    time. A top-level import from any module that participates in OpenAI
    instrumentation setup (listeners, patch hooks, ``ddtrace.contrib`` glue)
    forces ``openai`` to load before our monkey-patches are in place and BREAKS
    OpenAI instrumentation -- spans go missing and AI Guard before/after hooks
    silently no-op.

    The only supported entry point is :func:`_wrap_abort_error` in
    ``_openai.py``, which performs the import inside a ``try`` block at call
    time. Do not bypass it.
"""

from typing import Any

import openai

from ddtrace.aiguard._api_client import AIGuardAbortError
from ddtrace.aiguard._common import _init_sdk_abort_error


class OpenAIAIGuardAbortError(openai.UnprocessableEntityError, AIGuardAbortError):  # type: ignore[misc]
    """AI Guard block error that also satisfies the OpenAI SDK hierarchy.

    Catchability is asymmetric versus plain ``AIGuardAbortError``.
    ``AIGuardAbortError`` derives from ``DDBlockException(BaseException)`` so a
    generic ``except Exception:`` does NOT catch it. This subclass also inherits
    from OpenAI's ``UnprocessableEntityError``, which is ``Exception``-derived,
    so it IS catchable by ``except Exception:``. That asymmetry is intentional:
    OpenAI users' existing ``except openai.APIError`` blocks should keep working.
    Code that wants uniform block detection should branch on
    ``isinstance(e, AIGuardAbortError)``.
    """

    def __init__(
        self,
        action: str,
        reason: str,
        tags: Any = None,
        sds: Any = None,
        tag_probs: Any = None,
    ) -> None:
        _init_sdk_abort_error(self, action, reason, tags, sds, tag_probs)


# Preserve historical span ``error.type`` values after moving the concrete class
# out of ``_openai.py``.
OpenAIAIGuardAbortError.__module__ = "ddtrace.aiguard.integrations.openai"


__all__ = ["OpenAIAIGuardAbortError"]
