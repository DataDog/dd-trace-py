"""Resolve a model A/B assignment from Datadog Feature Flags.

Each ML app has one JSON flag, ``__llmobs__.model.<ml_app>``. Every experiment on that flag is an
allocation targeted at one original model (the ``model`` evaluation attribute); its variants carry
``{"model": "<replacement>"}`` and the control variant carries ``{}``.

An assignment is identified by the pair (original_model, model): if the application changes the
model in its own code, the override no longer matches and stops applying.
"""

from typing import NamedTuple
from typing import Optional

from ddtrace.internal.settings import openfeature as ffe_settings
from ddtrace.trace import Span


try:
    from openfeature.evaluation_context import EvaluationContext
except ImportError:  # openfeature-sdk is optional; without it no flag can be evaluated.
    EvaluationContext = None  # type: ignore[assignment,misc]


FLAG_KEY_PREFIX = "__llmobs__.model."
FFE_DOMAIN = "datadog-llmobs-models"


class Assignment(NamedTuple):
    flag_key: str
    original_model: str
    model: str
    variant: Optional[str]
    allocation: Optional[str]

    @property
    def is_control(self) -> bool:
        """True when the variant deliberately keeps the original model."""
        return self.model == self.original_model


def flag_key_for_ml_app(ml_app: Optional[str]) -> Optional[str]:
    """Return the flag key for an ML app, or None when the app has no usable name.

    Must agree exactly with the key the web-ui toolkit builds, and must not map two distinct ML apps
    onto the same key - that would cross-assign two tenants' experiments. The name is used verbatim,
    as managed prompts does for its own key; any sanitising would make distinct names collide.
    """
    if not isinstance(ml_app, str) or not ml_app.strip():
        return None
    return FLAG_KEY_PREFIX + ml_app


def flags_available() -> bool:
    """True when Feature Flags can be evaluated in this process at all."""
    return (
        EvaluationContext is not None
        and ffe_settings.resolve_configuration_source(ffe_settings.config) != ffe_settings.DISABLED
    )


def resolve_assignment(span: Span, model: str) -> Optional[Assignment]:
    """Return the assignment for an LLM call about to use ``model``, or None to leave it alone.

    Returns None whenever the request must not be touched: no allocation targets this model, the
    flag is absent or disabled, the provider is not ready, or evaluation failed.

    The result is cached per trace and keyed on (ml_app, model), so that every call in a trace or
    session sees the same model and a sub-agent using a different ML app is still evaluated against
    its own flag.
    """
    raise NotImplementedError
