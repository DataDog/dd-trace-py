"""Remote Config callback that reconfigures and restarts the profiler."""

from collections.abc import Sequence
import re
import typing as t

from ddtrace.internal.logger import get_logger
from ddtrace.internal.profiling import lifecycle
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.remoteconfig import RCCallback
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.settings._config import config as global_config
from ddtrace.internal.settings.profiling import config as profiling_config
from ddtrace.internal.settings.profiling import exception_is_available
from ddtrace.internal.settings.profiling import stack_is_available


if t.TYPE_CHECKING:
    from ddtrace.profiling.profiler import Profiler


log = get_logger(__name__)

# All the profiling configurations delivered to the current tracer through Remote Config that target it.
# - The key is the Remote Config id of the configuration
# - The value is the payload content, with only its valid targets
# Between configurations of the same specificity, the one with the greatest id wins, so delivery order does not matter.
debug_configs: dict[str, dict[str, t.Any]] = {}

# Specificity levels of a target, from least to most specific:
#   other tags < env < service < workload < container name < pod < container ID.
# The infrastructure levels are recognized by the tag names the Datadog Agent assigns.
_LEVEL_OTHER_TAGS: t.Final[int] = 1
_LEVEL_ENV: t.Final[int] = 2
_LEVEL_SERVICE: t.Final[int] = 3
_LEVEL_BY_TAG_NAME: dict[str, int] = {
    **dict.fromkeys(
        (
            "kube_deployment",
            "kube_replica_set",
            "kube_stateful_set",
            "kube_daemon_set",
            "kube_job",
            "kube_cronjob",
            "kube_argo_rollout",
            "oshift_deployment",
            "task_family",
        ),
        4,
    ),
    **dict.fromkeys(("kube_container_name", "container_name", "ecs_container_name"), 5),
    **dict.fromkeys(("pod_name", "task_arn"), 6),
    "container_id": 7,
}
# A level outranks any number of conditions, which only break ties within a level.
_CONDITIONS_PER_LEVEL: t.Final[int] = 1000
_MAX_SERVICE_LENGTH: t.Final[int] = 100

# The Profiler arguments that remote config controls, and the dotted name of the profiling_config setting that enables
# each collector. With the settings in _SETTINGS, they are all a restart can change, so the running profiler is
# compared with the merged configuration on these only.
_COLLECTOR_ARGUMENTS: dict[str, str] = {
    "_stack_collector_enabled": "stack.enabled",
    "_memory_collector_enabled": "memory.enabled",
    "_lock_collector_enabled": "lock.enabled",
    "_exception_profiling_enabled": "exception.enabled",
}

# The settings remote config can change: the name in the payload, the dotted name in profiling_config, and the JSON
# type of the payload value. The Profiler and its collectors read each of them when they are built or started, so a
# restart applies the new value, and applies the value from the environment again once no configuration sets it.
_SETTINGS: dict[str, tuple[str, type]] = {
    # Note: this is currently imperfect, as existing Sample objects have a predefined value for max frames.
    # Changing the max stack depth will only affect new Samples.
    "maxStackDepth": ("max_frames", int),
    "pythonMemoryMemDomain": ("memory.mem_domain_enabled", bool),
}

# The settings of the schema that only apply to the tracers of other languages.
_OTHER_LANGUAGE_SETTINGS: frozenset[str] = frozenset(("rubySignalWorkaround",))

# The profiling_config variables by dotted name, to validate remote config values like the environment variables.
_SETTING_VARIABLES: dict[str, t.Any] = dict(type(profiling_config).items(recursive=True))


def _profilers_from_env() -> dict[str, bool]:
    """Return the remote config profilers that the environment enables."""
    enabled = bool(profiling_config.enabled)
    stack = enabled and bool(profiling_config.stack.enabled)
    memory = enabled and bool(profiling_config.memory.enabled)
    return {
        "cpuTime": stack,
        "wallTime": stack,
        "heapObjects": memory,
        "heapSize": memory,
        "allocations": memory,
        "exceptions": enabled and bool(profiling_config.exception.enabled),
        "locks": enabled and bool(profiling_config.lock.enabled),
    }


# _restart_profiler writes the collectors remote config wants in profiling_config, so the ones from the environment are
# read once, when this module is imported. profiling_config.parsed cannot be used instead: it holds the values from
# before ddtrace.internal.settings.profiling turned off the collectors that are not available.
_PROFILERS_FROM_ENV: dict[str, bool] = _profilers_from_env()
# GC Time is env-only (not supported in remote config). Snapshot it so bootstrap and
# manual Profiler() keep the env opt-in visible; remote all-off sets
# _GC_BOOTSTRAP_SUPPRESSED instead of clearing profiling_config.gc_time.enabled.
_GC_TIME_FROM_ENV: bool = profiling_config.gc_time.enabled
# When True, sitecustomize must not start a GC-only (or GC-inclusive) bootstrap from the env opt-in after remote
# all-off. Manual Profiler() still reads profiling_config.gc_time.enabled unchanged.
_GC_BOOTSTRAP_SUPPRESSED: bool = False
# When True, withdrawal must resume GC-only because bootstrap will not run again: either remote
# stopped a running GC profiler, or sitecustomize already skipped under suppress. Pure pre-bootstrap
# suppress (before sitecustomize) leaves this False so clearing suppress alone is enough.
_GC_RESUME_ON_WITHDRAWAL: bool = False


def _get_default_config() -> dict[str, t.Any]:
    """Return the configuration from the environment, which applies to the values no remote configuration sets."""
    return {"profilers": dict(_PROFILERS_FROM_ENV), "settings": _settings_from_env()}


def _setting_owner(path: str) -> tuple[t.Any, str]:
    """Return the profiling_config object that holds the setting at the dotted path, and the setting name in it."""
    *parents, name = path.split(".")
    owner: t.Any = profiling_config
    for parent in parents:
        owner = getattr(owner, parent)
    return owner, name


def _parse_setting(key: str, value: t.Any) -> t.Any:
    """Convert a payload setting to its profiling_config value. Raise TypeError or ValueError if it is invalid."""
    path, json_type = _SETTINGS[key]
    # bool is a subclass of int, but JSON booleans are not integers.
    if not isinstance(value, json_type) or (json_type is int and isinstance(value, bool)):
        raise TypeError(f"expected {json_type.__name__}, got {type(value).__name__}")

    variable = _SETTING_VARIABLES[path]
    parsed = variable.parser(str(value)) if variable.parser is not None else variable.type(value)
    if variable.validator is not None:
        variable.validator(parsed)

    return parsed


def _settings_from_env() -> dict[str, t.Any]:
    """Return the settings parsed from the environment, before remote config changed any of them."""
    settings: dict[str, t.Any] = {}
    for key, (path, _) in _SETTINGS.items():
        owner, name = _setting_owner(path)
        settings[key] = getattr(owner.parsed, name)

    return settings


def _applied_settings() -> dict[str, t.Any]:
    """Return the settings in profiling_config, which the running profiler was built with."""
    return {key: getattr(*_setting_owner(path)) for key, (path, _) in _SETTINGS.items()}


def _apply_settings(settings: dict[str, t.Any]) -> None:
    for key, value in settings.items():
        setattr(*_setting_owner(_SETTINGS[key][0]), value)


def _apply_collectors(wanted: dict[str, bool], *, suppress_gc_bootstrap: bool = False) -> None:
    """Mark the wanted collectors enabled in profiling_config, and the others disabled.

    The profiler_config tag and the settings uploaded with each profile read the collectors from profiling_config, so
    they describe the profiler remote config started instead of the configuration from the environment.
    """
    global _GC_BOOTSTRAP_SUPPRESSED

    for argument, enabled in wanted.items():
        setattr(*_setting_owner(_COLLECTOR_ARGUMENTS[argument]), enabled)

    # Remote config has no GC key. Keep the env opt-in on profiling_config for manual Profiler(); gate auto
    # bootstrap with _GC_BOOTSTRAP_SUPPRESSED when an explicit all-off asked for it.
    profiling_config.gc_time.enabled = bool(_GC_TIME_FROM_ENV)
    if any(wanted.values()):
        _GC_BOOTSTRAP_SUPPRESSED = False
    else:
        _GC_BOOTSTRAP_SUPPRESSED = bool(suppress_gc_bootstrap) and bool(_GC_TIME_FROM_ENV)


def gc_bootstrap_enabled() -> bool:
    """True when bootstrap may start GC from the env opt-in (not suppressed by remote all-off)."""
    return bool(profiling_config.gc_time.enabled) and not _GC_BOOTSTRAP_SUPPRESSED


def note_gc_bootstrap_skipped_due_to_suppress() -> None:
    """Record that sitecustomize already skipped GC under remote suppress.

    Withdrawal must resume GC: clearing _GC_BOOTSTRAP_SUPPRESSED alone is too late once
    bootstrap has returned without GC, whether or not another collector started.
    """
    global _GC_RESUME_ON_WITHDRAWAL

    if _GC_TIME_FROM_ENV and _GC_BOOTSTRAP_SUPPRESSED:
        _GC_RESUME_ON_WITHDRAWAL = True


def _normalize(name: t.Optional[str]) -> t.Optional[str]:
    """Normalize a service or env name like the Agent, which matches the targets against normalized values."""
    if not name:
        return None

    normalized = re.sub(r"^[^a-z0-9]+", "", re.sub(r"[^a-z0-9_:./-]", "_", name.lower()))
    return normalized[:_MAX_SERVICE_LENGTH]


def _is_valid_target(target: t.Any) -> bool:
    if not isinstance(target, dict):
        return False

    if any(target.get(key) is not None and not isinstance(target[key], str) for key in ("service", "env")):
        return False

    tags = target.get("tags")
    return tags is None or (isinstance(tags, list) and all(isinstance(tag, str) for tag in tags))


def _parse_target(target: dict[str, t.Any]) -> tuple[list[str], list[str], list[str]]:
    """Returns the targeted services and environments, and the names of the other tags of the target."""
    services: list[str] = [target["service"]] if target.get("service") is not None else []
    environments: list[str] = [target["env"]] if target.get("env") is not None else []
    tag_names: list[str] = []

    for tag in target.get("tags") or []:
        key, _, value = tag.partition(":")
        key = key.lower()
        if key == "service":
            services.append(value)
        elif key == "env":
            environments.append(value)
        else:
            tag_names.append(key)

    return services, environments, tag_names


def _target_matches(target: dict[str, t.Any]) -> bool:
    """Whether the target is consistent with the service and env of the current tracer."""
    services, environments, _ = _parse_target(target)
    service = _normalize(global_config.service)
    if any(s != "*" and _normalize(s) != service for s in services):
        return False

    # The Agent may target configs using an environment configured only at the Agent level.
    env = _normalize(global_config.env)
    if env and any(e != "*" and _normalize(e) != env for e in environments):
        return False

    return True


def _specificity(target: dict[str, t.Any]) -> int:
    """Return how specific the target is: a configuration with a higher value has precedence.

    A target ranks by its most specific condition (see _LEVEL_BY_TAG_NAME), then by its number of conditions.
    """
    services, environments, tag_names = _parse_target(target)
    service_conditions = sum(service != "*" for service in services)
    env_conditions = sum(env != "*" for env in environments)

    level = _LEVEL_SERVICE if service_conditions else _LEVEL_ENV if env_conditions else 0
    for name in tag_names:
        level = max(level, _LEVEL_BY_TAG_NAME.get(name, _LEVEL_OTHER_TAGS))

    return level * _CONDITIONS_PER_LEVEL + service_conditions + env_conditions + len(tag_names)


def _config_specificity(config: dict[str, t.Any]) -> int:
    """Return the specificity of the most specific target consistent with the current tracer, 0 if there is none.

    Remote Config only delivers the configurations that apply to the tracer, so the targets only rank them. The tag
    conditions are assumed to hold: the Agent matched them, and the tracer does not know all its tags.
    """
    return max((_specificity(target) for target in config.get("targets") or [] if _target_matches(target)), default=0)


class ProfilingRCCallback(RCCallback):
    def __call__(self, payloads: Sequence[Payload]) -> None:
        """Called by Remote Config client when it receives a batch of updated configurations.

        Note: Not every configuration that applies to the current tracer is sent in payloads, so the
        callback should have its own mechanism to track the unchanged configurations (that are not passed
        in payloads here).
        """
        log.debug("[profiling-remote-config] Received %d DEBUG RC payloads %s", len(payloads), payloads)

        changed = False
        for raw_payload in payloads:
            config_id = raw_payload.metadata.id
            content: t.Any = raw_payload.content

            # A removed configuration has no content. An updated configuration can also become invalid.
            if debug_configs.pop(config_id, None) is not None:
                changed = True
                log.debug("[profiling-remote-config] Removed the previous version of config %s", config_id)

            if content is None:
                continue

            if not isinstance(content, dict):
                log.warning("[profiling-remote-config] Skipping invalid payload %s", content)
                continue

            if "profilers" not in content and "settings" not in content:
                log.debug("[profiling-remote-config] Skipping non-profiling payload %s", content)
                continue

            # A payload without targets targets all the tracers.
            all_targets: t.Union[list[t.Any], t.Any] = content.get("targets")
            if all_targets is None:
                all_targets = []
            if not isinstance(all_targets, list):
                log.warning("[profiling-remote-config] Skipping payload with invalid targets %s", content)
                continue

            valid_targets: list[dict[str, t.Any]] = []
            for target in all_targets:
                if not _is_valid_target(target):
                    log.warning("[profiling-remote-config] Skipping invalid target %s", target)
                    continue

                valid_targets.append(target)

            # A list of only invalid targets is rejected rather than treated as untargeted.
            if all_targets and not valid_targets:
                log.warning("[profiling-remote-config] Skipping payload with no valid targets %s", content)
                continue

            debug_configs[config_id] = {**content, "targets": valid_targets}
            changed = True

        # A profiler started by importing ddtrace.profiling.auto can run without matching the configuration from the
        # environment, so reconciling on other payloads would stop it.
        if not changed:
            log.debug("[profiling-remote-config] No changes in the Profiling-related DEBUG RC configs, skipping.")
            return

        if debug_configs:
            log.debug("[profiling-remote-config] Profiling-related DEBUG RC configs: %s", debug_configs)
        else:
            log.debug(
                "[profiling-remote-config] No Profiling-related DEBUG RC configs, falling back to default settings."
            )

        with lifecycle.lock:
            self.handle_profiling_configs([debug_configs[config_id] for config_id in sorted(debug_configs)])

    def handle_profiling_configs(self, configs: list[dict[str, t.Any]]) -> None:
        """Restart the Profiler if the merged configurations differ from its collectors or the applied settings."""
        merged_config = _merge_configs(configs)
        wanted = _wanted_collectors(merged_config["profilers"])
        settings: dict[str, t.Any] = merged_config["settings"]
        if wanted == _running_collectors() and settings == _applied_settings():
            # GC is not in _COLLECTOR_ARGUMENTS. An all-false match may still leave a
            # GC-only profiler running, or a pending GC-only bootstrap with no profiler
            # yet. Fall through only when a GC collector is already running and a
            # payload disables an available profiler. Pending bootstrap only sets
            # _GC_BOOTSTRAP_SUPPRESSED so manual Profiler() keeps the env GC opt-in.
            # Unknown-only keys, unavailable profilers, settings-only updates, and
            # non-GC bootstraps (for example PyTorch-only) must not fall through.
            # Withdrawal after remote stopped a running GC-only profiler, or after
            # sitecustomize skipped under suppress, must resume: clearing suppress
            # alone is not enough once bootstrap has already completed.
            global _GC_BOOTSTRAP_SUPPRESSED

            gc_running: bool = _gc_bootstrap_profiler_running()
            gc_bootstrap_pending: bool = (
                lifecycle.current_profiler() is None and gc_bootstrap_enabled() and not any(wanted.values())
            )
            profilers_disabled: bool = _configs_set_profilers(configs)
            if any(wanted.values()) or not (gc_bootstrap_pending or gc_running) or not profilers_disabled:
                resume_gc_only: bool = False
                # Withdrawal of all-off (no explicit disable in this payload) lifts suppress
                # so a later bootstrap can honor the env GC opt-in again. If remote had
                # already stopped a running GC-only profiler, fall through to resume it.
                if not profilers_disabled:
                    _GC_BOOTSTRAP_SUPPRESSED = False
                    # Resume when nothing is running, or when a non-GC bootstrap
                    # (PyTorch / native heap) started under suppress and still lacks GC.
                    resume_gc_only = bool(
                        _GC_RESUME_ON_WITHDRAWAL and not gc_running and _GC_TIME_FROM_ENV and not any(wanted.values())
                    )
                if not resume_gc_only:
                    log.debug(
                        "[profiling-remote-config] The running Profiler already has the wanted configuration, skipping."
                    )
                    return
            elif gc_bootstrap_pending and not gc_running:
                _GC_BOOTSTRAP_SUPPRESSED = True
                log.debug("[profiling-remote-config] Suppressing pending GC-only bootstrap after remote all-off.")
                return

        log.debug("[profiling-remote-config] Restarting the Profiler with the new settings: %s", merged_config)
        _restart_profiler(wanted, settings, configs=configs)


def _merge_configs(configs: list[dict[str, t.Any]]) -> dict[str, t.Any]:
    """Merge all the Remote Config files that were sent to the Tracer over the configuration from the environment."""
    merged_config: dict[str, t.Any] = _get_default_config()

    # Configurations are merged from "least specific scope" to "most specific scope" (see _specificity). Between
    # configurations of the same specificity, the last one in configs wins.
    # - A target ranks by its most specific condition, then by its number of conditions: service + env is more
    #   specific than service alone, and kube_cluster_name + service too.
    # - The service and env tags count as the service and env fields.
    # - A target that is not consistent with the service and env of the tracer does not rank the configuration.
    #
    # Precedence is defined as follows (from least to most specific):
    # - tags (except for tags mentioned elsewhere in the order)
    # - environment and env tag
    # - service and service tag
    # - workload (e.g. kube_deployment, task_family)
    # - container name (e.g. kube_container_name)
    # - pod (pod_name, task_arn)
    # - container_id
    #
    # For profilers:
    # - If a profiler is enabled in a more specific configuration, it overrides the previous configuration.
    # - If a profiler is disabled in a more specific configuration, it overrides the previous configuration.
    # - If a profiler is unset (field omitted) in a more specific configuration, it is a no-op.
    # For settings:
    # - If a setting is set in a more specific configuration, it overrides the previous configuration.
    # - If a setting is unset (field omitted) in a more specific configuration, it is a no-op.
    # A configuration with more than one target has the specificity of its most specific target.
    ordered = sorted(enumerate(configs), key=lambda ic: (_config_specificity(ic[1]), ic[0]))
    for _, config in ordered:
        profilers = config.get("profilers") or {}
        if not isinstance(profilers, dict):
            log.warning("[profiling-remote-config] Skipping non-profiling payload %s", config)
            continue

        for name, enabled in profilers.items():
            if isinstance(enabled, bool):
                merged_config["profilers"][name] = enabled

        settings = config.get("settings") or {}
        if not isinstance(settings, dict):
            log.warning("[profiling-remote-config] Skipping non-profiling payload %s", config)
            continue

        for name, value in settings.items():
            if value is None or name in _OTHER_LANGUAGE_SETTINGS:
                continue

            if name not in _SETTINGS:
                log.warning("[profiling-remote-config] Ignoring unknown setting %s", name)
                continue

            # An invalid setting is ignored like an unset one, so the less specific configurations still apply.
            try:
                merged_config["settings"][name] = _parse_setting(name, value)
            except (TypeError, ValueError, OverflowError) as e:
                log.warning("[profiling-remote-config] Ignoring setting %s with invalid value %r: %s", name, value, e)

    return merged_config


def _wanted_collectors(profilers: dict[str, bool]) -> dict[str, bool]:
    """Map the remote config profilers to the Profiler arguments in _COLLECTOR_ARGUMENTS.

    The stack collector produces both CPU and wall time profiles, and the memory collector the heap live objects, heap
    live size and allocation profiles, so the profiles of a collector can only be enabled together.

    Unavailable collectors are ignored. Heap views with sample_size 0 cannot start, so they must not
    count as an effective enable that would start a GC-only profiler from the env opt-in alone.
    """
    memory_wanted: bool = bool(
        profilers.get("heapObjects") or profilers.get("heapSize") or profilers.get("allocations")
    )
    # TODO: DD_PROFILING_HEAP_ENABLED=false leaves heap.sample_size at 0. Remote config can request
    # heapSize or allocations, but cannot raise sample_size, so those enables are ignored here
    # rather than marking the memory collector enabled when it still cannot start.
    if profiling_config.heap.sample_size <= 0:
        memory_wanted = False
    return {
        "_stack_collector_enabled": stack_is_available and bool(profilers.get("cpuTime") or profilers.get("wallTime")),
        "_memory_collector_enabled": memory_wanted,
        "_lock_collector_enabled": bool(profilers.get("locks")),
        "_exception_profiling_enabled": exception_is_available and bool(profilers.get("exceptions")),
    }


def _configs_set_profilers(configs: list[dict[str, t.Any]]) -> bool:
    """Check that matching policies explicitly disable every available profiler view.

    A view that cannot start on this process (for example heap views when
    heap.sample_size is 0) is not required in the disable set.
    """
    available: set[str] = set()
    for name in _PROFILERS_FROM_ENV:
        collectors: dict[str, bool] = _wanted_collectors({name: True})
        # DD_PROFILING_HEAP_ENABLED=false leaves sample_size at 0; memory views
        # cannot start, so they must not block an otherwise complete all-off.
        if profiling_config.heap.sample_size <= 0:
            collectors["_memory_collector_enabled"] = False
        if any(collectors.values()):
            available.add(name)
    explicitly_disabled: set[str] = set()
    for config in configs:
        profilers: t.Any = config.get("profilers")
        if isinstance(profilers, dict):
            explicitly_disabled.update(name for name, enabled in profilers.items() if enabled is False)
    # Both callers also require all merged collector values to be off, so a
    # higher-priority enable prevents a shutdown even if a weaker policy sets false.
    return available <= explicitly_disabled


def _gc_bootstrap_profiler_running() -> bool:
    """True when the running bootstrap profiler has an active GC collector."""
    current: t.Optional[Profiler] = lifecycle.current_profiler()
    if current is None or current._profiler.status != ServiceStatus.RUNNING:
        return False

    from ddtrace.profiling.collector.gc import GCCollector

    return any(
        isinstance(col, GCCollector) and col.status == ServiceStatus.RUNNING for col in current._profiler._collectors
    )


def _running_collectors() -> dict[str, bool]:
    """Return the Profiler arguments of the running bootstrap profiler, all False if none is running."""
    current = lifecycle.current_profiler()
    if current is None or current._profiler.status != ServiceStatus.RUNNING:
        return dict.fromkeys(_COLLECTOR_ARGUMENTS, False)

    return {name: bool(getattr(current._profiler, name)) for name in _COLLECTOR_ARGUMENTS}


def _restart_profiler(
    wanted: dict[str, bool],
    settings: dict[str, t.Any],
    *,
    configs: t.Optional[list[dict[str, t.Any]]] = None,
) -> None:
    """Replace the bootstrap profiler with one built from wanted and settings.

    On failure no bootstrap profiler runs, which _running_collectors reports, so the next change retries.
    The caller must hold lifecycle.lock.

    configs, when provided from handle_profiling_configs, decides whether an explicit all-off
    suppresses GC bootstrap without clearing profiling_config.gc_time.enabled.
    """
    global _GC_RESUME_ON_WITHDRAWAL

    # TODO: This runs in the remote config thread, and stopping the profiler uploads the last profile
    #   synchronously. That delays the other remote config products, and forks too, since the before-fork
    #   hook joins the remote config thread. Move the restart off the remote config thread.
    # Capture before stop. GC may be alone (local GC-only) or mixed with RC collectors. Only local
    # GC-only counts as a reason to restore GC after a temporary RC enable; GC that first appeared
    # as a side-effect of Profiler() reading the env opt-in under an RC-started collector must not.
    already_pending_resume: bool = _GC_RESUME_ON_WITHDRAWAL
    gc_was_running: bool = _gc_bootstrap_profiler_running()
    had_rc_collectors: bool = any(_running_collectors().values())
    lifecycle.stop_profiler()

    # Applied even when no profiler starts, so that a profiler started later uses the settings too, and profiling_config
    # does not report collectors that no longer run. Explicit all-off (configs disable available profilers)
    # suppresses GC bootstrap without clearing the env opt-in used by manual Profiler().
    _apply_settings(settings)
    suppress_gc_bootstrap: bool = bool(
        configs is not None and _configs_set_profilers(configs) and not any(wanted.values()) and _GC_TIME_FROM_ENV
    )
    _apply_collectors(wanted, suppress_gc_bootstrap=suppress_gc_bootstrap)
    if suppress_gc_bootstrap and gc_was_running and not had_rc_collectors:
        # Local GC-only was running; withdrawal must restart it rather than only clearing suppress.
        _GC_RESUME_ON_WITHDRAWAL = True
    elif suppress_gc_bootstrap and had_rc_collectors and not already_pending_resume:
        # RC-started profiler (GC may only be a side-effect of the env opt-in). Do not invent a
        # local restore — withdrawing all-off must not leave GC running alone afterward.
        _GC_RESUME_ON_WITHDRAWAL = False
    elif any(wanted.values()) and gc_was_running and not had_rc_collectors:
        # RC is adding collectors over a local GC-only profiler; remember to restore GC-only on withdraw.
        _GC_RESUME_ON_WITHDRAWAL = True
    elif already_pending_resume and any(wanted.values()):
        # Settings or collector tweaks on a temporary override must keep the pending restore.
        _GC_RESUME_ON_WITHDRAWAL = True

    # This will ignore the PyTorch profiler being enabled locally on its own. It's an edge case
    # that I'm OK with for the time being.
    # Note: this does not check for Native Heap, but Native Heap is never uninstalled/stopped,
    #   so it does not need to be checked here.
    # GC is not in wanted. Explicit all-off stops without restart (suppress flags bootstrap).
    # A settings-only update must not *start* a GC-only profiler from nothing, but must
    # *restart* one that was already running so the new settings apply. Withdrawal after
    # remote stopped GC-only, or after RC temporarily overrode local GC-only, resumes via
    # _GC_RESUME_ON_WITHDRAWAL. Mixed RC+GC without that flag stops on withdraw.
    restart_gc_only: bool = bool(
        not any(wanted.values())
        and not suppress_gc_bootstrap
        and _GC_TIME_FROM_ENV
        and (_GC_RESUME_ON_WITHDRAWAL or (gc_was_running and not had_rc_collectors))
    )
    if not any(wanted.values()) and not restart_gc_only:
        return

    from ddtrace.profiling.profiler import Profiler

    active: t.Optional[Profiler] = Profiler._active_instance
    if active is not None and active._profiler.status == ServiceStatus.RUNNING:
        log.warning("[profiling-remote-config] A profiler not owned by remote config is running, not starting one.")
        return

    try:
        # restart_gc_only: Profiler() reads profiling_config.gc_time.enabled (kept from env).
        new_profiler = Profiler(**wanted)
        new_profiler.start()
    except Exception:
        log.exception("[profiling-remote-config] Failed to start the Profiler")
        return

    # Profiler.start returns without an error when another profiler won the race to become active.
    if new_profiler._profiler.status != ServiceStatus.RUNNING:
        log.warning("[profiling-remote-config] The Profiler did not start.")
        return

    lifecycle.set_profiler(new_profiler)
    # Clear pending resume only after a successful GC-only restore. Keep it across temporary
    # RC overrides and later settings restarts of that override so withdrawal still restores GC.
    if restart_gc_only:
        _GC_RESUME_ON_WITHDRAWAL = False
