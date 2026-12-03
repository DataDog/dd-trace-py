"""Experimental Remote Configuration sampling for the upstream OTel SDK."""

from collections import Counter
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
import math
from threading import Lock
from typing import Any
from typing import Optional

from opentelemetry.context import Context
from opentelemetry.sdk.trace.sampling import Decision
from opentelemetry.sdk.trace.sampling import ParentBased
from opentelemetry.sdk.trace.sampling import Sampler
from opentelemetry.sdk.trace.sampling import SamplingResult
from opentelemetry.sdk.trace.sampling import TraceIdRatioBased
from opentelemetry.trace import Link
from opentelemetry.trace import SpanKind
from opentelemetry.trace import TraceState

from ddtrace.internal.core import on
from ddtrace.internal.core import reset_listeners
from ddtrace.internal.glob_matching import GlobMatcher
from ddtrace.internal.native import RemoteConfigCapabilities
from ddtrace.internal.native import RemoteConfigProduct
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.remoteconfig.products.apm_tracing import APMTracingCallback
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller


_PROVENANCE_ORDER = {"customer": 0, "dynamic": 1, "default": 2}


def _rate(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("sample_rate must be a number")
    rate = float(value)
    if not math.isfinite(rate) or not 0 <= rate <= 1:
        raise ValueError("sample_rate must be between zero and one")
    return rate


@dataclass(frozen=True)
class _Rule:
    matchers: tuple[tuple[str, GlobMatcher], ...]
    sampler: TraceIdRatioBased

    def matches(self, values: Mapping[str, Any]) -> bool:
        return all(key in values and matcher.match(str(values[key])) for key, matcher in self.matchers)


@dataclass(frozen=True)
class _Policy:
    revision: int
    rules: tuple[_Rule, ...]
    fallback: TraceIdRatioBased
    source: str


def _compile_rule(raw: Mapping[str, Any]) -> _Rule:
    if raw.get("discard"):
        raise ValueError("discard rules need a separate statistics contract")
    matchers = []
    for key in ("service", "name", "resource"):
        if raw.get(key) is not None:
            if not isinstance(raw[key], str):
                raise ValueError("rule patterns must be strings")
            matchers.append((key, GlobMatcher(raw[key])))
    tags = raw.get("tags") or {}
    if isinstance(tags, list):
        tags = {tag["key"]: tag["value_glob"] for tag in tags}
    if not isinstance(tags, dict) or not all(isinstance(key, str) for key in tags):
        raise ValueError("rule tags must have string keys")
    matchers.extend(("tag:" + key, GlobMatcher(str(value))) for key, value in tags.items())
    return _Rule(tuple(matchers), TraceIdRatioBased(_rate(raw["sample_rate"])))


class _RootSampler(Sampler):
    def __init__(self, service: str, local_rate: float) -> None:
        self.service = service
        self.local_rate = _rate(local_rate)
        self._lock = Lock()
        self.policy = _Policy(0, (), TraceIdRatioBased(self.local_rate), "local")
        self.decisions: Counter[tuple[int, str, bool]] = Counter()
        self.last_error: Optional[str] = None

    def update(self, lib_config: Mapping[str, Any], dd_config: Any) -> None:
        try:
            raw_rules = lib_config.get("tracing_sampling_rules")
            if raw_rules is None:
                raw_rules = []
            if not isinstance(raw_rules, list) or not all(isinstance(rule, dict) for rule in raw_rules):
                raise ValueError("tracing_sampling_rules must be a list of objects")
            if any(rule.get("provenance", "default") not in _PROVENANCE_ORDER for rule in raw_rules):
                raise ValueError("unknown sampling rule provenance")
            ordered = sorted(raw_rules, key=lambda rule: _PROVENANCE_ORDER[rule.get("provenance", "default")])
            rules = tuple(_compile_rule(rule) for rule in ordered)
            configured_rate = lib_config.get("tracing_sampling_rate")
            fallback = TraceIdRatioBased(self.local_rate if configured_rate is None else _rate(configured_rate))
            source = "remote" if rules or configured_rate is not None else "local"
        except (KeyError, TypeError, ValueError) as exc:
            self.last_error = str(exc)
            return
        with self._lock:
            self.policy = _Policy(self.policy.revision + 1, rules, fallback, source)
            self.last_error = None

    def should_sample(
        self,
        parent_context: Optional[Context],
        trace_id: int,
        name: str,
        kind: Optional[SpanKind] = None,
        attributes: Optional[Mapping[str, Any]] = None,
        links: Optional[Sequence[Link]] = None,
        trace_state: Optional[TraceState] = None,
    ) -> SamplingResult:
        attributes = attributes or {}
        route = attributes.get("http.route")
        method = attributes.get("http.request.method", attributes.get("http.method"))
        resource = f"{method} {route}" if method and route else name
        values = {"service": self.service, "name": name, "resource": resource}
        values.update({"tag:" + key: value for key, value in attributes.items()})
        with self._lock:
            policy = self.policy
        sampler = next((rule.sampler for rule in policy.rules if rule.matches(values)), policy.fallback)
        result = sampler.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)
        with self._lock:
            self.decisions[(policy.revision, resource, result.decision == Decision.RECORD_AND_SAMPLE)] += 1
        return result

    def get_description(self) -> str:
        return "DatadogRemotePolicyPrototype"


class _SamplingCallback(APMTracingCallback):
    def __init__(self, root_sampler: _RootSampler) -> None:
        super().__init__()
        self.root_sampler = root_sampler

    def __call__(self, payloads: Sequence[Payload]) -> None:
        super().__call__(payloads)
        if self.root_sampler.last_error is not None:
            for payload in payloads:
                if payload.content is not None:
                    remoteconfig_poller._client.ensure_native().set_config_state(
                        payload.path, self.root_sampler.last_error
                    )


class RemoteConfigSampler(ParentBased):
    """Use ddtrace RC policy for new traces and OTel parent-based decisions for children."""

    def __init__(self, service: str, local_rate: float = 1.0) -> None:
        self.root_sampler = _RootSampler(service, local_rate)
        super().__init__(root=self.root_sampler)
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        if remoteconfig_poller._client._enabled_products:
            raise RuntimeError("prototype requires exclusive ownership of the ddtrace RC poller")
        on("apm-tracing.rc", self.root_sampler.update, "otel-adaptive-sampling")
        remoteconfig_poller.register_callback(
            RemoteConfigProduct.ApmTracing,
            _SamplingCallback(self.root_sampler),
            capabilities=[
                RemoteConfigCapabilities.ApmTracingMulticonfig,
                RemoteConfigCapabilities.ApmTracingSampleRate,
                RemoteConfigCapabilities.ApmTracingSampleRules,
            ],
        )
        remoteconfig_poller.enable_product(RemoteConfigProduct.ApmTracing)
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        remoteconfig_poller.disable(join=True)
        reset_listeners("apm-tracing.rc", self.root_sampler.update)
        self._started = False
