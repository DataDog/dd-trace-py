"""Delivery and reporting of the tracing budget.

Policy: the ``tracing_budget`` key of the ``lib_config`` of an APM_TRACING remote config, so the existing
service/env targeting, precedence and removal handling apply. Removing the config reverts to full detail.
Libdatadog has no product or capability bit of its own for this key yet, so none is advertised.

Reporting: per-integration counters as ``tracers`` telemetry metrics named ``budget.*``, and the policy
version and apply state as the ``budget.policy`` gauge.
"""

import time
import typing as t

from ddtrace.internal import agent
from ddtrace.internal import core
from ddtrace.internal.budget.policy import Policy
from ddtrace.internal.budget.processor import SLOT_NAMES
from ddtrace.internal.budget.processor import get_processor
from ddtrace.internal.logger import get_logger
from ddtrace.internal.periodic import PeriodicService
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings.budget import config as budget_config
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE


log = get_logger(__name__)

requires = ["tracer", "remote-configuration"]
APMCapabilities: tuple = ()

_state: dict[str, t.Any] = {"state": "none", "version": "", "error": ""}
_reporter: t.Optional["BudgetReporter"] = None
_RC_KEY = "tracing_budget"


def local_policy() -> t.Optional[Policy]:
    """The policy set by plain configuration (``DD_TRACE_BUDGET_LEVEL``), in force whenever Remote Configuration has
    delivered none. None when the level is full or the settings are invalid.
    """
    if budget_config.level == "full":
        return None
    try:
        return Policy.from_dict(
            {
                "version": "local",
                "level": budget_config.level,
                "route": budget_config.route,
                "whole_trace_share": budget_config.whole_trace_share,
            }
        )
    except ValueError as e:
        log.warning("ignoring invalid DD_TRACE_BUDGET_* settings: %s", e)
        return None


def apply_policy(doc: t.Any) -> bool:
    """Apply a ``tracing_budget`` document. When ``doc`` is None, go back to the level set by plain configuration, or
    to full detail when there is none. Returns success.
    """
    processor = get_processor()
    if doc is None:
        local = local_policy()
        processor.set_policy(local)
        _state.update(state="none", version=local.version if local else "", error="")
        return True
    try:
        policy = Policy.from_dict(doc)
    except ValueError as e:
        # keep what is in force; the error is reported, not applied
        _state.update(state="error", error=str(e)[:200])
        log.warning("ignoring invalid tracing_budget policy: %s", e)
        return False
    processor.set_policy(policy)
    _state.update(state="applied", version=policy.version, error="")
    return True


def apm_tracing_rc(lib_config: t.Any, _config: t.Any) -> None:
    if not budget_config.enabled:
        return
    apply_policy(lib_config.get(_RC_KEY))


def report_rc_state(payloads: t.Sequence[t.Any]) -> None:
    """Tell the Remote Configuration client whether a config carrying a policy was applied."""
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller

    native = getattr(getattr(remoteconfig_poller, "_client", None), "_native", None)
    if native is None:  # forked child: the master process reports
        return
    for p in payloads:
        if p.content is not None and _RC_KEY in (p.content.get("lib_config") or {}):
            native.set_config_state(p.path, _state["error"] or None)


_STATS_CHECK_S = 60.0


def stats_are_client_side() -> bool:
    """Whether a span removed here is still counted: this process computes trace stats, and the agent it talks to
    says it accepts client-computed stats and client-side drops. Anything else (an older agent, no agent, an agent
    that cannot be reached) means the agent would count only what it receives, so nothing may be removed.
    """
    from ddtrace.internal.settings._config import config

    if not config._trace_compute_stats:
        return False
    try:
        info = agent.info()
    except Exception:
        return False
    return bool(info and info.get("client_drop_p0s"))


class BudgetReporter(PeriodicService):
    def __init__(self, interval: float) -> None:
        super().__init__(interval=interval)
        self._last: dict[t.Any, list[int]] = {}
        self._last_req: dict[t.Any, list[int]] = {}
        self._stats_checked = 0.0

    def periodic(self) -> None:
        now = time.monotonic()
        if not self._stats_checked or now - self._stats_checked >= _STATS_CHECK_S:
            self._stats_checked = now
            ok = stats_are_client_side()
            processor = get_processor()
            if ok != processor.client_side_stats:
                processor.client_side_stats = ok
                if not ok:
                    log.warning(
                        "tracing budget is observe-only: client-side stats are off or the agent does not accept "
                        "them, so removing spans would change request metrics"
                    )
        try:
            self.report()
        except Exception:
            log.debug("budget report failed", exc_info=True)

    def report(self) -> None:
        counters, req = get_processor().snapshot()
        tw = telemetry_writer
        ns = TELEMETRY_NAMESPACE.TRACERS
        for (comp, name), vals in counters.items():
            prev = self._last.get((comp, name)) or [0] * len(vals)
            tags = (("integration", comp), ("operation", name))
            for i, slot in enumerate(SLOT_NAMES):
                if vals[i] != prev[i]:
                    tw.add_count_metric(ns, "budget." + slot, vals[i] - prev[i], tags)
            self._last[(comp, name)] = vals
        for (service, name), vals in req.items():
            prev = self._last_req.get((service, name)) or [0, 0, 0]
            tags = (("span_service", service), ("operation", name))
            for i, metric in enumerate(("budget.request_hits", "budget.request_errors", "budget.request_duration_ns")):
                if vals[i] != prev[i]:
                    tw.add_count_metric(ns, metric, vals[i] - prev[i], tags)
            self._last_req[(service, name)] = vals
        state = _state["state"]
        if state == "applied" and not get_processor().client_side_stats:
            state = "observe_only"  # a policy is set but nothing is removed
        tw.add_gauge_metric(
            ns, "budget.policy", 1, (("version", _state["version"]), ("state", state), ("error", _state["error"]))
        )


def post_preload() -> None:
    pass


def enabled() -> bool:
    return budget_config.enabled


def start() -> None:
    global _reporter
    processor = get_processor()
    processor.observe = True
    # nothing is removed until the reporter has confirmed, and keeps confirming, that removed spans are counted
    processor.client_side_stats = False
    processor.otlp_export = bool(agent_config.trace_otlp_export_enabled)
    if processor.policy is None:
        processor.set_policy(local_policy())
    _reporter = BudgetReporter(budget_config.report_interval)
    _reporter.start()


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    global _reporter
    if _reporter is not None:
        _reporter.stop()
        if join:
            _reporter.join()
        _reporter = None


def _on_applied(payloads: t.Sequence[t.Any]) -> None:
    try:
        report_rc_state(payloads)
    except Exception:
        log.debug("could not report the apply state of the tracing budget", exc_info=True)


core.on("apm-tracing.rc.applied", _on_applied, "budget")
