"""Shared AI Guard helpers for OpenAI SDK integrations.

The Chat Completions and Responses API integrations share this abort-error
wrapper. The OpenAI-compatible abort class lives in
``_openai_errors.py`` so importing this module does not eagerly import the
optional OpenAI SDK.
"""

from ddtrace.aiguard._api_client import AIGuardAbortError
from ddtrace.aiguard._common import wrap_abort_error
import ddtrace.internal.logger as ddlogger


logger = ddlogger.get_logger(__name__)


__all__ = ["_wrap_abort_error"]


def _wrap_abort_error(cause: AIGuardAbortError) -> AIGuardAbortError:
    """Make the abort catchable as ``openai.UnprocessableEntityError`` when available."""

    def load_error_class() -> type[AIGuardAbortError]:
        from ddtrace.aiguard.integrations._openai_errors import OpenAIAIGuardAbortError

        return OpenAIAIGuardAbortError

    return wrap_abort_error(cause, load_error_class, logger=logger, sdk_name="OpenAI", sdk_package="openai")
