"""Resolve a model A/B assignment from Datadog Feature Flags.

Each ML app has one JSON flag, ``__llmobs__.model.<ml_app>``. Every experiment on that flag is an
allocation targeted at one original model (the ``model`` evaluation attribute); its variants carry
``{"model": "<replacement>"}`` and the control variant carries ``{}``.

An assignment is identified by the pair (original_model, model): if the application changes the
model in its own code, the override no longer matches and stops applying.
"""

import functools
import importlib.util
from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace import config
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import openfeature as ffe_settings
from ddtrace.llmobs._model_ab import subject
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import get_llmobs_ml_app


log = get_logger(__name__)

# The DataDogProvider model A/B evaluates with, and the openfeature.api module it was bound with.
# Evaluation goes through that same module: under ddtrace-run, module cloning can drop openfeature from
# sys.modules, and a fresh import would see an empty provider registry.
_provider: Optional[Any] = None
_openfeature_api: Optional[Any] = None
_evaluation_context: Optional[Any] = None


FLAG_KEY_PREFIX = "__llmobs__.model."
FFE_DOMAIN = "datadog-llmobs-models"


class Assignment(NamedTuple):
    flag_key: str
    original_model: str
    model: str
    variant: str
    allocation: Optional[str]

    @property
    def is_control(self) -> bool:
        """True when the variant deliberately keeps the original model."""
        return self.model == self.original_model


def flag_key_for_ml_app(ml_app: Optional[str]) -> Optional[str]:
    """Return the flag key for an ML app, or None when the app has no usable name.

    Must agree exactly with the key the UI builds, and must not map two distinct ML apps
    onto the same key - that would cross-assign two tenants' experiments. The name is used verbatim,
    as managed prompts does for its own key; any sanitising would make distinct names collide.
    """
    if not isinstance(ml_app, str) or not ml_app.strip():
        return None
    return FLAG_KEY_PREFIX + ml_app


def flags_available() -> bool:
    """True when this process evaluates model A/B flags, so a call may be offered model A/B."""
    return _provider is not None and _flags_can_load()


def _flags_can_load() -> bool:
    """True when a Feature Flags configuration source could load in this process.

    The provider only starts when this holds: starting one whose source cannot load (agentless with
    no API key or endpoint) would warn at every startup for customers who never set up Feature Flags.
    """
    if not _openfeature_installed():
        return False
    source = ffe_settings.resolve_configuration_source(ffe_settings.config)
    if source == ffe_settings.REMOTE_CONFIG:
        return True
    if source != ffe_settings.AGENTLESS:
        return False
    # The same condition the agentless source applies before it will start.
    base_url = ffe_settings.config.configuration_source_agentless_base_url
    api_key = config._dd_api_key
    return bool((base_url and base_url.strip()) or (api_key and api_key.strip()))


@functools.cache
def _openfeature_installed() -> bool:
    # openfeature-sdk is optional; it is imported only once a flag is actually evaluated, so patching
    # openai does not pull it into every process.
    return importlib.util.find_spec("openfeature") is not None


def flag_subject_type(span: _LLMObsSpan) -> Optional[str]:
    """The subject type the span's ML app flag names, or None if there is no usable flag. Never raises."""
    try:
        if span is None or not flags_available():
            return None
        flag_key = flag_key_for_ml_app(get_llmobs_ml_app(span))
        from ddtrace.internal.openfeature._config import _get_ffe_snapshot

        snapshot = _get_ffe_snapshot()
        if flag_key is None or snapshot is None:
            return None
        return subject.subject_type(snapshot.raw_flags.get(flag_key))
    except Exception:
        log.debug("model A/B: could not read the flag's subject type", exc_info=True)
        return None


def resolve_assignment(
    span: _LLMObsSpan, model: str, subject_: Optional[subject.Subject] = None
) -> Optional[Assignment]:
    """Return the assignment for an LLM call about to use ``model``, or None to leave it alone.

    Returns None whenever the request must not be touched: no allocation targets this model, the
    flag is absent or disabled, the provider is not ready, the variant is malformed, or evaluation
    failed. Never raises.

    ``subject_`` is the call's subject; without it, it is resolved from the flag. Evaluates on every
    call; the caller (apply_assignment) caches the result per trace and subject.
    """
    try:
        if span is None or not flags_available():
            return None
        flag_key = flag_key_for_ml_app(get_llmobs_ml_app(span))
        if flag_key is None:
            return None
        if subject_ is None:
            # The flag names the subject type; a call without that subject gets no evaluation and no exposure.
            subject_ = subject.resolve_subject(span, flag_subject_type(span))
        if subject_ is None:
            return None
        openfeature_api, evaluation_context = _openfeature_api, _evaluation_context
        if openfeature_api is None or evaluation_context is None:
            return None
        client = openfeature_api.get_client(FFE_DOMAIN)
        # An unbound domain falls back to the application's default provider, which must never decide
        # our model. Evaluating through the client (not the provider) keeps exposures and eval metrics.
        if _provider is None or client.provider is not _provider:
            return None
        details = client.get_object_details(
            flag_key, {}, evaluation_context(targeting_key=subject_.value, attributes={"model": model})
        )
        if details.error_code is not None or not details.variant:
            return None
        replacement = _replacement_model(details.value, model)
        if replacement is None:
            return None
        allocation = (details.flag_metadata or {}).get("allocation_key")
        allocation = allocation if isinstance(allocation, str) else None
        return Assignment(flag_key, model, replacement, details.variant, allocation)
    except Exception:
        log.debug("model A/B: flag evaluation failed", exc_info=True)
        return None


def _replacement_model(value: Any, model: str) -> Optional[str]:
    """The model a variant asks for: no "model" keeps the original (control), {"model": name} swaps it.

    Besides "model", a variant may only carry the subject type; any other key makes it malformed.
    """
    if not isinstance(value, dict):
        return None
    if not set(value) - {subject.SUBJECT_KEY}:
        return model
    replacement = value.get("model")
    # A padded or blank name would be sent verbatim and rejected on every call in the arm.
    if isinstance(replacement, str) and replacement and replacement == replacement.strip():
        return replacement
    return None


def start() -> None:
    """Create and bind the model A/B Feature Flags provider.

    Runs in the LLMObs product lifecycle, on the application's main thread: from LLMObs.enable when
    called directly, and from the product's post_preload under ddtrace-run, after module cloning has
    run (an openfeature imported before it would be dropped). Never on a ddtrace thread: it imports
    openfeature, which imports threading. Rebinds on every call, since shutting OpenFeature down
    unbinds the domain and the provider supports re-initialization.
    """
    global _provider, _openfeature_api, _evaluation_context
    if not config._llmobs_model_ab_enabled or config._llmobs_agentless_enabled or not _flags_can_load():
        return
    # Deliberately lazy: openfeature-sdk is optional, and importing it is not free at startup.
    from openfeature import api as openfeature_api
    from openfeature.evaluation_context import EvaluationContext

    from ddtrace.internal.openfeature._provider import DataDogProvider
    from ddtrace.internal.openfeature._remoteconfiguration import enable_featureflags_rc

    if _provider is None:
        if ffe_settings.resolve_configuration_source(ffe_settings.config) == ffe_settings.REMOTE_CONFIG:
            enable_featureflags_rc()
        _provider = DataDogProvider(initialization_timeout=0)
    _openfeature_api, _evaluation_context = openfeature_api, EvaluationContext
    if openfeature_api.get_client(FFE_DOMAIN).provider is not _provider:
        # Our own domain leaves the application's default provider alone.
        openfeature_api.set_provider(_provider, FFE_DOMAIN)
