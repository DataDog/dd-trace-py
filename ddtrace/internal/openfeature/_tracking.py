"""Explicit ownership of optional provider-scoped event tracking."""

from collections.abc import Iterator
from collections.abc import Mapping
from copy import copy
from dataclasses import replace
import json
import os
from typing import Any

from openfeature.flag_evaluation import FlagEvaluationDetails
from openfeature.hook import Hook
from openfeature.hook import HookContext
from openfeature.hook import HookHints

from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger
from ddtrace.internal.openfeature._evp_transport import FeatureFlagEVPRouteSelector
from ddtrace.internal.openfeature._exposure import build_exposure_event
from ddtrace.internal.openfeature._exposure_cache import LRUCache
from ddtrace.internal.openfeature._exposure_decision import METADATA_EXPOSURE_CACHE_HIT
from ddtrace.internal.openfeature._exposure_decision import ExposureDecision
from ddtrace.internal.openfeature._exposure_decision import FlagMetadata
from ddtrace.internal.openfeature._exposure_decision import complete_exposure_decision
from ddtrace.internal.openfeature._flag_eval_evp_hook import FlagEvalEVPHook
from ddtrace.internal.openfeature._flageval_metrics import METADATA_ALLOCATION_KEY
from ddtrace.internal.openfeature._flagevaluation_writer import DRAIN_WORKER_JOIN_TIMEOUT
from ddtrace.internal.openfeature._flagevaluation_writer import METADATA_OBSERVE_FULL_EVALUATION_DATA
from ddtrace.internal.openfeature._flagevaluation_writer import FlagEvaluationWriter
from ddtrace.internal.openfeature._native import _native_attributes
from ddtrace.internal.openfeature._span_enrichment import METADATA_DO_LOG
from ddtrace.internal.openfeature._span_enrichment import METADATA_SERIAL_ID
from ddtrace.internal.openfeature._split_features import METADATA_EXPOSURE_FEATURE_PREFIX
from ddtrace.internal.openfeature._split_features import features_with_prefix
from ddtrace.internal.openfeature.writer import BUFFER_LIMIT
from ddtrace.internal.openfeature.writer import PAYLOAD_SIZE_LIMIT
from ddtrace.internal.openfeature.writer import ExposureEvent
from ddtrace.internal.openfeature.writer import ExposureWriter
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings.openfeature import REMOTE_CONFIG


_log = get_logger(__name__)


class _OwnedExposureWriter(ExposureWriter):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._owner_pid = os.getpid()
        self._autorestart = False

    def periodic(self) -> None:
        if os.getpid() == self._owner_pid:
            super().periodic()

    def enqueue(self, event: ExposureEvent) -> None:
        if os.getpid() != self._owner_pid:
            return
        size = len(json.dumps(event).encode("utf-8"))
        with self._lock:
            # Drop on overflow instead of the live writer's synchronous flush.
            if len(self._buffer) >= BUFFER_LIMIT or self._buffer_size + size > PAYLOAD_SIZE_LIMIT:
                return
            self._buffer.append(event)
            self._buffer_size += size

    def on_shutdown(self) -> None:  # type: ignore[override]
        # A child must not flush a parent's copied exposure buffer at interpreter exit.
        if os.getpid() == self._owner_pid:
            self._flush()


class DatadogTrackingHooks:
    """Own optional exposure/evaluation hooks and their writer lifecycle.

    Create this through :func:`create_datadog_tracking_hooks`. Call
    :meth:`initialize` in the worker process before evaluation and :meth:`shutdown`
    after removing the hooks. Do not reuse an initialized group after a fork.
    """

    def __init__(self, exposure_logging: bool, evaluation_logging: bool) -> None:
        if type(exposure_logging) is not bool or type(evaluation_logging) is not bool:
            raise TypeError("Tracking options must be booleans")
        self._lock = forksafe.RLock()
        self._cache_lock = forksafe.Lock()
        self._cache: LRUCache[Any, Any] = LRUCache(maxsize=65536)
        self._writers: list[Any] = []
        self._exposure_writer: Any = None
        self._evaluation_hook: Any = None
        self._exposure_logging = exposure_logging
        self._evaluation_logging = evaluation_logging
        self._active_pid = 0
        self._owner_pid = 0
        self._closed = False
        self._hooks: tuple[Hook, ...] = tuple(
            [_ExposureLoggingHook(self)] * int(exposure_logging)
            + [_EvaluationLoggingHook(self)] * int(evaluation_logging)
        )

    @property
    def hooks(self) -> tuple[Hook, ...]:
        """Provider-scoped OpenFeature hooks; registration remains caller-owned."""
        return self._hooks

    def initialize(self) -> None:
        """Start only this group's writers. This is idempotent until shutdown.

        :raises RuntimeError: If the group is closed or belongs to another process.
        """
        with self._lock:
            if self._closed or (self._owner_pid and self._owner_pid != os.getpid()):
                raise RuntimeError("Create a new tracking group after shutdown or fork")
            if self._active_pid:
                return
            # Claim ownership before construction/start so a fork cannot reuse partial state.
            self._owner_pid = os.getpid()
            writers: list[Any] = []
            try:
                route = FeatureFlagEVPRouteSelector(REMOTE_CONFIG, agent_config.trace_agent_url, None, "datadoghq.com")
                if self._exposure_logging:
                    self._exposure_writer = _OwnedExposureWriter(enabled=True, route_selector=route)
                    writers.append(self._exposure_writer)
                if self._evaluation_logging:
                    evaluation_writer = FlagEvaluationWriter(route_selector=route)
                    evaluation_writer._autorestart = False
                    self._evaluation_hook = FlagEvalEVPHook(evaluation_writer)
                    writers.append(evaluation_writer)
                for writer in writers:
                    self._writers.append(writer)
                    writer.start()
            except Exception:
                self._stop_writers()
                self._exposure_writer = None
                self._evaluation_hook = None
                self._owner_pid = 0
                raise
            self._active_pid = os.getpid()

    def shutdown(self) -> None:
        """Stop and bounded-join owned writers; never stop a live provider's writers."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            owner = self._owner_pid == os.getpid()
            self._active_pid = 0
        if owner:
            self._stop_writers()
        with self._cache_lock:
            self._cache.clear()
        self._exposure_writer = None
        self._evaluation_hook = None

    def _stop_writers(self) -> None:
        writers, self._writers = self._writers, []
        for writer in writers:
            try:
                writer.stop()
            except Exception:
                _log.debug("Could not stop an owned feature flag tracking writer")
            try:
                writer.join(timeout=DRAIN_WORKER_JOIN_TIMEOUT)
            except Exception:
                _log.debug("Could not join an owned feature flag tracking writer")

    def _active(self, context: HookContext) -> bool:
        metadata = context.provider_metadata
        return self._active_pid == os.getpid() and metadata is not None and metadata.name == "Datadog Core"


def _context(context: HookContext, details: FlagEvaluationDetails[Any]) -> Any:
    actual = getattr(details.flag_metadata, "_dd_evaluation_context", None)
    return actual if actual is not None else context.evaluation_context


class _ExposureLoggingHook(Hook):
    def __init__(self, owner: DatadogTrackingHooks) -> None:
        self._owner = owner

    def after(self, hook_context: HookContext, details: FlagEvaluationDetails[Any], hints: HookHints) -> None:
        try:
            self._stage(hook_context, details)
        except Exception:
            _log.debug("Could not prepare a feature flag exposure")

    def _stage(self, context: HookContext, details: FlagEvaluationDetails[Any]) -> None:
        if not self._owner._active(context) or details.error_code is not None:
            return
        metadata = details.flag_metadata
        if not isinstance(metadata, FlagMetadata) or metadata.get(METADATA_DO_LOG) is not True:
            return
        actual = _context(context, details)
        attributes = {
            key: value
            for key, value in _native_attributes(actual.attributes or {}).items()
            if key != "dd_assignment_token"
        }
        event = build_exposure_event(
            details.flag_key,
            details.variant,
            metadata.get(METADATA_ALLOCATION_KEY),
            actual,
            metadata.get(METADATA_SERIAL_ID),
            attributes=attributes,
        )
        if event is None:
            return
        features = features_with_prefix(metadata, METADATA_EXPOSURE_FEATURE_PREFIX)
        if features:
            event["features"] = features
        decision = ExposureDecision(
            self._owner._cache,
            self._owner._cache_lock,
            (details.flag_key, event["subject"]["id"]),
            (
                metadata.get(METADATA_ALLOCATION_KEY),
                details.variant,
                metadata.get(METADATA_SERIAL_ID),
                getattr(metadata, "_dd_configuration_identity", None) or "",
            ),
            event,
        )
        metadata._dd_exposure_decision = decision
        metadata[METADATA_EXPOSURE_CACHE_HIT] = decision.is_cache_hit()

    def finally_after(self, hook_context: HookContext, details: FlagEvaluationDetails[Any], hints: HookHints) -> None:
        if not self._owner._active(hook_context):
            return
        try:
            decision = complete_exposure_decision(details)
            if decision is not None and details.flag_metadata.get(METADATA_EXPOSURE_CACHE_HIT) is False:
                self._owner._exposure_writer.enqueue(decision.event)
        except Exception:
            _log.debug("Could not enqueue a feature flag exposure")


class _TelemetryAttributes(Mapping[str, Any]):
    """Exclude the reserved token without bypassing the writer's traversal limits."""

    def __init__(self, attributes: Mapping[str, Any]) -> None:
        self._attributes = attributes

    def __getitem__(self, key: str) -> Any:
        if key == "dd_assignment_token":
            raise KeyError(key)
        return self._attributes[key]

    def __iter__(self) -> Iterator[str]:
        return (key for key in self._attributes if key != "dd_assignment_token")

    def __len__(self) -> int:
        return len(self._attributes) - int("dd_assignment_token" in self._attributes)


class _EvaluationLoggingHook(Hook):
    def __init__(self, owner: DatadogTrackingHooks) -> None:
        self._owner = owner

    def finally_after(self, hook_context: HookContext, details: FlagEvaluationDetails[Any], hints: HookHints) -> None:
        try:
            self._track(hook_context, details, hints)
        except Exception:
            _log.debug("Could not enqueue a feature flag evaluation")

    def _track(self, context: HookContext, details: FlagEvaluationDetails[Any], hints: HookHints) -> None:
        if not self._owner._active(context):
            return
        actual = _context(context, details)
        metadata = details.flag_metadata or {}
        if metadata.get(METADATA_OBSERVE_FULL_EVALUATION_DATA) is True:
            actual = replace(
                actual,
                attributes=_TelemetryAttributes(actual.attributes if actual.attributes is not None else {}),
            )
        hook_context = copy(context)
        hook_context.evaluation_context = actual
        self._owner._evaluation_hook.finally_after(hook_context, details, hints)


def create_datadog_tracking_hooks(
    *, exposure_logging: bool = True, evaluation_logging: bool = True
) -> DatadogTrackingHooks:
    """Create optional tracking without starting writers or registering hooks.

    :param exposure_logging: Enable deduplicated exposure events (default true).
    :param evaluation_logging: Enable aggregated evaluation events (default true).
    :returns: A caller-owned group; initialize it, attach its hooks to one core
        provider, then remove the hooks and shut it down when finished.
    """
    return DatadogTrackingHooks(exposure_logging, evaluation_logging)
