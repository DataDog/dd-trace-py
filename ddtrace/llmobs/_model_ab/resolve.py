"""Resolve a model A/B assignment from Datadog Feature Flags.

Each ML app has one JSON flag, ``__llmobs__.model.<ml_app>``. Every experiment on that flag is an
allocation targeted at one original model (the ``model`` evaluation attribute); its variants carry
``{"model": "<replacement>"}`` and the control variant carries ``{}``.

A second STRING flag, ``__llmobs__.subject.<ml_app>``, names each experiment's subject type (e.g.
``"@usr.id"``), targeted at the same original model. It is evaluated first, without a targeting key,
because the subject is the targeting key the model flag is evaluated with.

An assignment is identified by the pair (original_model, model): if the application changes the
model in its own code, the override no longer matches and stops applying.
"""

import functools
import importlib.util
import re
from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace import config
from ddtrace.internal import feature_flags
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
_remote_config_enabled = False


FLAG_KEY_PREFIX = "__llmobs__.model."
SUBJECT_FLAG_KEY_PREFIX = "__llmobs__.subject."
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

    @property
    def experiment_id(self) -> Optional[str]:
        """Managed model experiments use experiment-<uuid>; other allocations can share the flag."""
        match = re.fullmatch(r"experiment-([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", self.allocation or "")
        return match[1] if match else None


def flag_key_for_ml_app(ml_app: Optional[str]) -> Optional[str]:
    """Return the flag key for an ML app, or None when the app has no usable name.

    Must agree exactly with the key the UI builds, and must not map two distinct ML apps
    onto the same key - that would cross-assign two tenants' experiments. The name is used verbatim,
    as managed prompts does for its own key; any sanitising would make distinct names collide.
    """
    if not isinstance(ml_app, str) or not ml_app.strip():
        return None
    return FLAG_KEY_PREFIX + ml_app


def subject_flag_key_for_ml_app(ml_app: Optional[str]) -> Optional[str]:
    """Return the key of the flag naming the subject type, built like ``flag_key_for_ml_app``."""
    if not isinstance(ml_app, str) or not ml_app.strip():
        return None
    return SUBJECT_FLAG_KEY_PREFIX + ml_app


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


def _client() -> Optional[Any]:
    """The OpenFeature client bound to our provider, or None. Never the application's default provider."""
    openfeature_api = _openfeature_api
    if openfeature_api is None or _evaluation_context is None or _provider is None:
        return None
    client = openfeature_api.get_client(FFE_DOMAIN)
    # An unbound domain falls back to the application's default provider, which must never decide our model.
    return client if client.provider is _provider else None


def flag_subject_type(span: _LLMObsSpan, model: str) -> Optional[str]:
    """The subject type the ML app's subject flag names for ``model``, or None if none is usable. Never raises."""
    try:
        if span is None or not flags_available():
            return None
        flag_key = subject_flag_key_for_ml_app(get_llmobs_ml_app(span))
        client = _client()
        if flag_key is None or client is None or _evaluation_context is None:
            return None
        details = client.get_string_details(flag_key, "", _evaluation_context(attributes={"model": model}))
        value = details.value
        if details.error_code is not None or not isinstance(value, str) or value not in subject.SUBJECT_TYPES:
            return None
        return value
    except Exception:
        log.debug("model A/B: could not evaluate the subject flag", exc_info=True)
        return None


def resolve_assignment(
    span: _LLMObsSpan, model: str, subject_: Optional[subject.Subject] = None
) -> Optional[Assignment]:
    """Return the assignment for an LLM call about to use ``model``, or None to leave it alone.

    Returns None whenever the request must not be touched: no allocation targets this model, the
    flag is absent or disabled, the provider is not ready, the variant is malformed, or evaluation
    failed. Never raises.

    ``subject_`` is the call's subject; without it, it is resolved from the subject flag. Evaluates on
    every call; the caller (apply_assignment) caches the result per trace and subject.
    """
    try:
        if span is None or not flags_available():
            return None
        flag_key = flag_key_for_ml_app(get_llmobs_ml_app(span))
        if flag_key is None:
            return None
        if subject_ is None:
            # A call without the subject the experiment is keyed on gets no evaluation and no exposure.
            subject_ = subject.resolve_subject(span, flag_subject_type(span, model))
        if subject_ is None:
            return None
        client = _client()
        if client is None or _evaluation_context is None:
            return None
        # Evaluating through the client (not the provider) keeps exposures and eval metrics.
        details = client.get_object_details(
            flag_key, {}, _evaluation_context(targeting_key=subject_.value, attributes={"model": model})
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
    """The model a variant asks for: {} keeps the original (control), {"model": name} swaps it.

    Any other key makes the variant malformed.
    """
    if not isinstance(value, dict) or set(value) - {"model"}:
        return None
    if not value:
        return model
    replacement = value.get("model")
    # A padded or blank name would be sent verbatim and rejected on every call in the arm.
    if isinstance(replacement, str) and replacement and replacement == replacement.strip():
        return replacement
    return None


def can_start() -> bool:
    """True when this process can run model A/B, so its provider is worth starting."""
    # Without DD_ENV every call is ineligible, so a provider would poll configuration for nothing.
    return bool(
        config._llmobs_model_ab_enabled and not config._llmobs_agentless_enabled and config.env and _flags_can_load()
    )


def start() -> None:
    """Create and bind the model A/B Feature Flags provider.

    Runs in the LLMObs product lifecycle, on the application's main thread: from LLMObs.enable when
    called directly, and from the product's post_preload under ddtrace-run, after module cloning has
    run (an openfeature imported before it would be dropped). Never on a ddtrace thread: it imports
    openfeature, which imports threading. Rebinds on every call, since shutting OpenFeature down
    unbinds the domain and the provider supports re-initialization.
    """
    global _provider, _openfeature_api, _evaluation_context, _remote_config_enabled
    if not can_start():
        return
    # Deliberately lazy: openfeature-sdk is optional, and importing it is not free at startup.
    from openfeature import api as openfeature_api
    from openfeature.evaluation_context import EvaluationContext

    if not _remote_config_enabled and (
        ffe_settings.resolve_configuration_source(ffe_settings.config) == ffe_settings.REMOTE_CONFIG
    ):
        feature_flags.enable_remote_config()
        _remote_config_enabled = True
    _openfeature_api, _evaluation_context = openfeature_api, EvaluationContext
    client = openfeature_api.get_client(FFE_DOMAIN)
    if _provider is None or client.provider is not _provider:
        # Our own domain leaves the application's default provider alone. The registration builds a new
        # provider, so it runs only when the domain is not bound to ours.
        feature_flags.set_domain_provider(FFE_DOMAIN)
        _provider = openfeature_api.get_client(FFE_DOMAIN).provider
