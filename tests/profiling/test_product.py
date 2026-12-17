import sys
import threading
import types
import typing as t

import pytest

from ddtrace import config
from ddtrace.internal.profiling import lifecycle
from ddtrace.internal.profiling import remoteconfig
from ddtrace.internal.remoteconfig import ConfigMetadata
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.settings.profiling import config as profiling_config
from ddtrace.internal.settings.profiling import config_str
from ddtrace.profiling import bootstrap
from ddtrace.profiling import profiler as profiler_module


SERVICE: t.Final[str] = "my-service"
ENV: t.Final[str] = "prod"

STACK: t.Final[str] = "_stack_collector_enabled"
MEMORY: t.Final[str] = "_memory_collector_enabled"
LOCK: t.Final[str] = "_lock_collector_enabled"
EXCEPTION: t.Final[str] = "_exception_profiling_enabled"


def _payload(config_id: str, content: t.Optional[dict[str, t.Any]]) -> Payload:
    return Payload(
        metadata=ConfigMetadata(id=config_id, product_name="DEBUG", sha256_hash=None, length=None, tuf_version=1),
        path=f"datadog/2/DEBUG/{config_id}/config",
        content=content,
    )


def _profiling_content(
    target: t.Union[dict[str, t.Any], list[t.Any]],
    profilers: t.Optional[dict[str, t.Any]] = None,
    settings: t.Optional[dict[str, t.Any]] = None,
) -> dict[str, t.Any]:
    targets = target if isinstance(target, list) else [target]
    return {"targets": targets, "profilers": profilers or {}, "settings": settings or {}}


def _collectors(
    stack: bool = False, memory: bool = False, lock: bool = False, exception: bool = False
) -> dict[str, bool]:
    return {STACK: stack, MEMORY: memory, LOCK: lock, EXCEPTION: exception}


def _env_collectors() -> dict[str, bool]:
    return remoteconfig._wanted_collectors(remoteconfig._get_default_config()["profilers"])


class _Recorder:
    """Stands in for _restart_profiler and for the profiler it starts, which always starts."""

    def __init__(self) -> None:
        self.calls: list[dict[str, bool]] = []
        self.settings: list[dict[str, t.Any]] = []

    def __call__(
        self,
        wanted: dict[str, bool],
        settings: dict[str, t.Any],
        *,
        configs: t.Optional[list[dict[str, t.Any]]] = None,
    ) -> None:
        self.calls.append(dict(wanted))
        self.settings.append(dict(settings))

    # Before the first restart, the profiler runs with the configuration from the environment.
    def running(self) -> dict[str, bool]:
        return self.calls[-1] if self.calls else _env_collectors()

    def applied_settings(self) -> dict[str, t.Any]:
        return self.settings[-1] if self.settings else remoteconfig._settings_from_env()

    @property
    def last(self) -> dict[str, bool]:
        return self.calls[-1]


def _set_env_profilers(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    stack: bool = True,
    memory: bool = True,
    lock: bool = True,
    exception: bool = True,
) -> None:
    monkeypatch.setattr(profiling_config, "enabled", enabled)
    monkeypatch.setattr(profiling_config.stack, "enabled", stack)
    monkeypatch.setattr(profiling_config.memory, "enabled", memory)
    monkeypatch.setattr(profiling_config.lock, "enabled", lock)
    monkeypatch.setattr(profiling_config.exception, "enabled", exception)
    # The remoteconfig module reads the profilers from the environment when it is imported.
    monkeypatch.setattr(remoteconfig, "_PROFILERS_FROM_ENV", remoteconfig._profilers_from_env())


@pytest.fixture
def tracer_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "service", SERVICE)
    monkeypatch.setattr(config, "env", ENV)


@pytest.fixture
def restart_profiler(monkeypatch: pytest.MonkeyPatch, tracer_identity: None) -> _Recorder:
    _set_env_profilers(monkeypatch, enabled=False)
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    recorder = _Recorder()
    monkeypatch.setattr(remoteconfig, "_restart_profiler", recorder)
    monkeypatch.setattr(remoteconfig, "_running_collectors", recorder.running)
    monkeypatch.setattr(remoteconfig, "_applied_settings", recorder.applied_settings)
    return recorder


@pytest.mark.parametrize(
    "less_specific,more_specific",
    [
        # Each level wins over the less specific levels.
        ({}, {"tags": ["team:profiling"]}),
        ({"tags": ["team:profiling"]}, {"env": ENV}),
        ({"env": ENV}, {"service": SERVICE}),
        ({"service": SERVICE}, {"tags": ["kube_deployment:my-deployment"]}),
        ({"tags": ["kube_deployment:my-deployment"]}, {"tags": ["kube_container_name:my-container"]}),
        ({"tags": ["kube_container_name:my-container"]}, {"tags": ["pod_name:my-pod"]}),
        ({"tags": ["pod_name:my-pod"]}, {"tags": ["container_id:abc"]}),
        ({"tags": ["task_family:my-task"]}, {"tags": ["ecs_container_name:my-container"]}),
        ({"tags": ["ecs_container_name:my-container"]}, {"tags": ["task_arn:my-task"]}),
        # A level wins over any number of conditions of the less specific levels.
        ({"env": ENV, "tags": ["team:profiling", "team2:profiling"]}, {"service": SERVICE}),
        ({"service": SERVICE, "env": ENV, "tags": ["team:profiling"]}, {"tags": ["pod_name:my-pod"]}),
        # More conditions win within a level.
        ({"service": SERVICE}, {"service": SERVICE, "env": ENV}),
        ({"service": SERVICE}, {"service": SERVICE, "tags": ["kube_cluster_name:my-cluster"]}),
        ({"tags": ["pod_name:my-pod"]}, {"tags": ["pod_name:my-pod", "team:profiling"]}),
        # The service and env tags count as the service and env fields.
        ({"tags": ["team:profiling"]}, {"tags": ["env:" + ENV]}),
        ({"tags": ["env:" + ENV]}, {"tags": ["service:" + SERVICE]}),
        ({"service": SERVICE}, {"tags": ["service:" + SERVICE, "env:" + ENV]}),
    ],
)
def test_specificity_order(less_specific: dict[str, t.Any], more_specific: dict[str, t.Any]) -> None:
    assert remoteconfig._specificity(less_specific) < remoteconfig._specificity(more_specific)


@pytest.mark.parametrize(
    "target,same_as",
    [
        ({"service": "*", "env": "*"}, {}),
        ({"tags": ["service:*", "env:*"]}, {}),
        ({"tags": ["service:" + SERVICE]}, {"service": SERVICE}),
        ({"tags": ["env:" + ENV]}, {"env": ENV}),
        ({"tags": ["POD_NAME:my-pod"]}, {"tags": ["pod_name:my-pod"]}),
        ({"tags": ["team:profiling"]}, {"tags": ["kube_cluster_name:my-cluster"]}),
    ],
)
def test_specificity_equal(target: dict[str, t.Any], same_as: dict[str, t.Any]) -> None:
    assert remoteconfig._specificity(target) == remoteconfig._specificity(same_as)


@pytest.mark.parametrize(
    "target,local_env,matches",
    [
        ({}, ENV, True),
        ({"service": SERVICE}, ENV, True),
        ({"service": "*"}, ENV, True),
        ({"service": "other-service"}, ENV, False),
        ({"tags": ["service:" + SERVICE]}, ENV, True),
        ({"tags": ["service:other-service"]}, ENV, False),
        ({"service": SERVICE, "tags": ["service:other-service"]}, ENV, False),
        ({"env": ENV}, ENV, True),
        ({"env": "*"}, ENV, True),
        ({"env": "staging"}, ENV, False),
        ({"tags": ["env:staging"]}, ENV, False),
        # The Agent matches normalized values.
        ({"service": "My-Service"}, ENV, True),
        ({"env": "PROD"}, ENV, True),
        # The Agent may target configs using an environment configured only at the Agent level.
        ({"env": "staging"}, "", True),
        ({"env": "staging"}, None, True),
        # The other tags are not checked.
        ({"tags": ["pod_name:other-pod", "team:other-team"]}, ENV, True),
    ],
)
def test_target_matches(
    monkeypatch: pytest.MonkeyPatch, target: dict[str, t.Any], local_env: t.Optional[str], matches: bool
) -> None:
    monkeypatch.setattr(config, "service", SERVICE)
    monkeypatch.setattr(config, "env", local_env)
    assert remoteconfig._target_matches(target) is matches


def test_more_specific_config_disables_profiler(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("service", _profiling_content({"service": SERVICE}, {"cpuTime": False})),
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True, "locks": True})),
        ]
    )

    assert restart_profiler.last[STACK] is False
    assert restart_profiler.last[LOCK] is True


def test_more_specific_config_enables_profiler(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": False})),
            _payload("instance", _profiling_content({"tags": ["pod_name:my-pod"]}, {"cpuTime": True})),
        ]
    )

    assert restart_profiler.last[STACK] is True


def test_unset_profiler_is_a_no_op(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True, "locks": True})),
            _payload("service", _profiling_content({"service": SERVICE}, {"locks": False})),
        ]
    )

    assert restart_profiler.last[STACK] is True
    assert restart_profiler.last[LOCK] is False


def test_non_boolean_profiler_value_is_ignored(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True})),
            _payload("service", _profiling_content({"service": SERVICE}, {"cpuTime": None})),
        ]
    )

    assert restart_profiler.last[STACK] is True


def test_payload_order_does_not_change_precedence(restart_profiler: _Recorder) -> None:
    more_specific = _payload("service", _profiling_content({"service": SERVICE}, {"cpuTime": False}))
    less_specific = _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True, "locks": True}))

    remoteconfig.ProfilingRCCallback()([more_specific, less_specific])

    assert restart_profiler.last[STACK] is False


def test_greatest_config_id_wins_on_equal_specificity(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback(
        [
            _payload("b", _profiling_content({"service": SERVICE}, {"cpuTime": False})),
            _payload("a", _profiling_content({"service": SERVICE}, {"cpuTime": True, "locks": True})),
        ]
    )
    assert restart_profiler.last[STACK] is False

    # Updating a config does not change its precedence.
    callback([_payload("a", _profiling_content({"service": SERVICE}, {"cpuTime": True, "locks": False}))])
    assert restart_profiler.last[STACK] is False
    assert restart_profiler.last[LOCK] is False


def test_configs_are_kept_across_callbacks(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True}))])
    callback([_payload("service", _profiling_content({"service": SERVICE}, {"locks": True}))])

    assert restart_profiler.last[STACK] is True
    assert restart_profiler.last[LOCK] is True


def test_removed_config_reverts_to_less_specific_config(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback(
        [
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True, "locks": True})),
            _payload("service", _profiling_content({"service": SERVICE}, {"cpuTime": False})),
        ]
    )
    assert restart_profiler.last[STACK] is False

    callback([_payload("service", None)])

    # A fresh binding, so mypy does not keep the narrowed type of the earlier assert.
    restarted_with = restart_profiler.last
    assert restarted_with[STACK] is True
    assert set(remoteconfig.debug_configs) == {"env"}


def test_removing_all_configs_disables_profilers(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True}))])
    callback([_payload("env", None)])

    assert not any(restart_profiler.last.values())
    assert remoteconfig.debug_configs == {}


def test_config_retargeted_away_loses_its_specificity(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback(
        [
            _payload("a", _profiling_content({"service": SERVICE}, {"cpuTime": True})),
            _payload("b", _profiling_content({"env": ENV}, {"cpuTime": False})),
        ]
    )
    assert restart_profiler.last[STACK] is True

    callback([_payload("a", _profiling_content({"service": "other-service"}, {"cpuTime": True}))])

    # A fresh binding, so mypy does not keep the narrowed type of the earlier assert.
    restarted_with = restart_profiler.last
    assert restarted_with[STACK] is False
    assert set(remoteconfig.debug_configs) == {"a", "b"}


def test_config_for_other_service_has_the_lowest_specificity(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("mine", _profiling_content({"tags": ["team:profiling"]}, {"cpuTime": True})),
            _payload("other", _profiling_content({"tags": ["service:other-service"]}, {"cpuTime": False})),
        ]
    )

    assert restart_profiler.last[STACK] is True
    assert set(remoteconfig.debug_configs) == {"mine", "other"}


def test_config_for_other_service_applies_alone(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [_payload("other", _profiling_content({"service": "other-service"}, {"cpuTime": True}))]
    )

    assert restart_profiler.last[STACK] is True


def test_non_profiling_payload_is_ignored(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("probe", {"id": "probe", "type": "LOG_PROBE"}),
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True})),
        ]
    )

    assert restart_profiler.last[STACK] is True
    assert set(remoteconfig.debug_configs) == {"env"}


@pytest.mark.parametrize("tags", [1, {"env": ENV}, "env:prod", [1], ["env:prod", None]])
def test_payload_with_invalid_target_tags_is_ignored(restart_profiler: _Recorder, tags: t.Any) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("invalid", _profiling_content({"tags": tags}, {"cpuTime": False})),
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True})),
        ]
    )

    assert restart_profiler.last[STACK] is True
    assert set(remoteconfig.debug_configs) == {"env"}


def test_config_matching_one_of_its_targets_applies(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [_payload("multi", _profiling_content([{"service": "other-service"}, {"env": ENV}], {"cpuTime": True}))]
    )

    assert restart_profiler.last[STACK] is True
    assert remoteconfig.debug_configs["multi"]["targets"] == [{"service": "other-service"}, {"env": ENV}]


def test_config_matching_none_of_its_targets_is_least_specific(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True})),
            _payload(
                "other",
                _profiling_content(
                    [{"service": "other-service"}, {"env": "staging"}], {"cpuTime": False, "locks": True}
                ),
            ),
        ]
    )

    assert restart_profiler.last[STACK] is True
    assert restart_profiler.last[LOCK] is True
    assert set(remoteconfig.debug_configs) == {"env", "other"}


@pytest.mark.parametrize("content", [{"profilers": {"cpuTime": True}}, {"targets": [], "profilers": {"cpuTime": True}}])
def test_config_without_targets_targets_all_tracers(restart_profiler: _Recorder, content: dict[str, t.Any]) -> None:
    remoteconfig.ProfilingRCCallback()([_payload("all", content)])

    assert restart_profiler.last[STACK] is True
    assert remoteconfig.debug_configs["all"]["targets"] == []


def test_settings_only_payload_applies(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()([_payload("settings", {"settings": {"maxStackDepth": 32}})])

    assert restart_profiler.settings[-1]["maxStackDepth"] == 32


@pytest.mark.parametrize("targets", [{"env": ENV}, "env:prod", 1, [{"service": 1}], [{"env": False}]])
def test_config_with_invalid_targets_is_ignored(restart_profiler: _Recorder, targets: t.Any) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            _payload("invalid", {"targets": targets, "profilers": {"cpuTime": False}}),
            _payload("env", _profiling_content({"env": ENV}, {"cpuTime": True})),
        ]
    )

    assert restart_profiler.last[STACK] is True
    assert set(remoteconfig.debug_configs) == {"env"}


@pytest.mark.parametrize("invalid", [None, 1, "env:prod", ["env:prod"], {"tags": [1]}])
def test_invalid_target_is_skipped_and_valid_target_applies(restart_profiler: _Recorder, invalid: t.Any) -> None:
    remoteconfig.ProfilingRCCallback()(
        [_payload("multi", _profiling_content([invalid, {"service": SERVICE}], {"cpuTime": True}))]
    )

    assert restart_profiler.last[STACK] is True
    assert remoteconfig.debug_configs["multi"]["targets"] == [{"service": SERVICE}]


def test_config_specificity_comes_from_its_most_specific_matching_target(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            # Without its pod_name target, this config would be as specific as "service".
            _payload(
                "multi",
                _profiling_content([{"service": SERVICE}, {"tags": ["pod_name:my-pod"]}], {"cpuTime": True}),
            ),
            _payload("service", _profiling_content({"service": SERVICE}, {"cpuTime": False})),
        ]
    )

    assert restart_profiler.last[STACK] is True


def test_non_matching_target_does_not_raise_config_specificity(restart_profiler: _Recorder) -> None:
    remoteconfig.ProfilingRCCallback()(
        [
            # The instance target is for another service, so this config is only as specific as "env".
            _payload(
                "multi",
                _profiling_content(
                    [{"env": ENV}, {"service": "other-service", "tags": ["pod_name:my-pod"]}], {"cpuTime": False}
                ),
            ),
            _payload("service", _profiling_content({"service": SERVICE}, {"cpuTime": True})),
        ]
    )

    assert restart_profiler.last[STACK] is True


@pytest.mark.parametrize(
    "targets,specificity_as",
    [
        ([], {}),
        ([{}, {"env": ENV}], {"env": ENV}),
        ([{"service": SERVICE}, {"env": ENV}], {"service": SERVICE}),
        ([{"env": ENV}, {"tags": ["pod_name:my-pod"]}, {"service": SERVICE}], {"tags": ["pod_name:my-pod"]}),
    ],
)
def test_config_specificity(
    tracer_identity: None, targets: list[dict[str, t.Any]], specificity_as: dict[str, t.Any]
) -> None:
    assert remoteconfig._config_specificity({"targets": targets}) == remoteconfig._specificity(specificity_as)


def test_settings_are_merged_by_specificity(tracer_identity: None) -> None:
    merged = remoteconfig._merge_configs(
        [
            _profiling_content(
                {"service": SERVICE}, {"cpuTime": True}, {"maxStackDepth": 32, "pythonMemoryMemDomain": None}
            ),
            _profiling_content({"env": ENV}, {}, {"maxStackDepth": 16, "pythonMemoryMemDomain": True}),
        ]
    )

    assert merged["settings"] == {
        **remoteconfig._settings_from_env(),
        "maxStackDepth": 32,
        "pythonMemoryMemDomain": True,
    }


@pytest.mark.parametrize(
    "key,valid,invalid",
    [
        ("maxStackDepth", 16, True),
        ("maxStackDepth", 16, "32"),
        ("maxStackDepth", 16, -1),
        ("maxStackDepth", 16, 1.5),
        ("pythonMemoryMemDomain", False, 1),
        ("pythonMemoryMemDomain", False, "false"),
    ],
)
def test_invalid_setting_is_ignored(tracer_identity: None, key: str, valid: t.Any, invalid: t.Any) -> None:
    merged = remoteconfig._merge_configs(
        [
            _profiling_content({"env": ENV}, {}, {key: valid}),
            _profiling_content({"service": SERVICE}, {}, {key: invalid}),
        ]
    )

    assert merged["settings"][key] == valid


@pytest.mark.parametrize("key", ["adaptiveSampling", "uploadIntervalSeconds"])
def test_removed_setting_is_ignored(key: str) -> None:
    merged = remoteconfig._merge_configs([_profiling_content({"env": ENV}, {}, {key: 10})])

    assert merged["settings"] == remoteconfig._settings_from_env()


def test_unknown_setting_is_ignored() -> None:
    merged = remoteconfig._merge_configs([_profiling_content({"env": ENV}, {}, {"unknownSetting": 1})])

    assert merged["settings"] == remoteconfig._settings_from_env()


def test_settings_change_restarts_profiler(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True}))])

    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True}, {"maxStackDepth": 10}))])

    assert len(restart_profiler.calls) == 2
    assert restart_profiler.calls[0] == restart_profiler.calls[1]
    assert restart_profiler.settings[-1]["maxStackDepth"] == 10


def test_no_restart_when_merged_config_does_not_change(restart_profiler: _Recorder) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True}))])
    # A less specific config that changes nothing in the merged result.
    callback([_payload("all", _profiling_content({}, {"cpuTime": True}))])

    assert len(restart_profiler.calls) == 1


@pytest.mark.parametrize(
    "profilers,settings",
    [
        ({"cpuTime": True}, {"unknownSetting": 20}),
        ({"cpuTime": True}, {"rubySignalWorkaround": True}),
        ({"cpuTime": True}, {"maxStackDepth": profiling_config.parsed.max_frames}),
        # The stack collector produces both CPU and wall time profiles.
        ({"cpuTime": False, "wallTime": True}, None),
        ({"cpuTime": True, "unknown": True}, None),
    ],
)
def test_no_restart_when_running_profiler_has_the_wanted_configuration(
    restart_profiler: _Recorder, profilers: dict[str, t.Any], settings: t.Optional[dict[str, t.Any]]
) -> None:
    callback = remoteconfig.ProfilingRCCallback()
    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True}))])

    callback([_payload("env", _profiling_content({"env": ENV}, profilers, settings))])

    assert len(restart_profiler.calls) == 1


def test_default_config_comes_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env_profilers(monkeypatch, enabled=True, stack=True, memory=False, lock=True, exception=False)

    assert remoteconfig._get_default_config()["profilers"] == {
        "cpuTime": True,
        "wallTime": True,
        "heapObjects": False,
        "heapSize": False,
        "allocations": False,
        "exceptions": False,
        "locks": True,
    }


def test_default_settings_are_parsed_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profiling_config.parsed, "max_frames", 32)
    monkeypatch.setattr(profiling_config.memory.parsed, "mem_domain_enabled", True)
    # A value remote config applied is not the one from the environment.
    monkeypatch.setattr(profiling_config, "max_frames", 16)

    settings = remoteconfig._get_default_config()["settings"]

    assert settings["maxStackDepth"] == 32
    assert settings["pythonMemoryMemDomain"] is True


def test_default_config_is_disabled_when_profiling_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env_profilers(monkeypatch, enabled=False)

    assert not any(remoteconfig._get_default_config()["profilers"].values())


@pytest.mark.parametrize("env_enabled", [True, False])
def test_non_profiling_payload_does_not_restart_profiler(
    monkeypatch: pytest.MonkeyPatch, restart_profiler: _Recorder, env_enabled: bool
) -> None:
    _set_env_profilers(monkeypatch, enabled=env_enabled)

    remoteconfig.ProfilingRCCallback()([_payload("probe", {"id": "probe", "type": "LOG_PROBE"})])

    assert restart_profiler.calls == []


def test_config_matching_env_does_not_restart_profiler(
    monkeypatch: pytest.MonkeyPatch, restart_profiler: _Recorder
) -> None:
    _set_env_profilers(monkeypatch, enabled=True)

    remoteconfig.ProfilingRCCallback()(
        [_payload("env", _profiling_content({"env": ENV}, {"cpuTime": True, "locks": True}))]
    )

    assert restart_profiler.calls == []


def test_removing_all_configs_reverts_to_env_config(
    monkeypatch: pytest.MonkeyPatch, restart_profiler: _Recorder
) -> None:
    _set_env_profilers(monkeypatch, enabled=True, lock=False)
    callback = remoteconfig.ProfilingRCCallback()

    callback([_payload("env", _profiling_content({"env": ENV}, {"cpuTime": False, "wallTime": False, "locks": True}))])
    assert restart_profiler.last[STACK] is False
    assert restart_profiler.last[LOCK] is True

    callback([_payload("env", None)])
    assert restart_profiler.last == _env_collectors()


@pytest.fixture
def created_profilers(monkeypatch: pytest.MonkeyPatch) -> t.Iterator[list[dict[str, bool]]]:
    created: list[dict[str, bool]] = []

    class FakeProfiler:
        _active_instance: t.Optional["FakeProfiler"] = None

        def __init__(self, **kwargs: bool) -> None:
            created.append(kwargs)
            # Empty _collectors so _gc_bootstrap_profiler_running can scan a restarted fake
            # without AttributeError (real Profiler always has the list).
            self._profiler: types.SimpleNamespace = types.SimpleNamespace(
                status=ServiceStatus.STOPPED, _collectors=[], **kwargs
            )
            # The real Profiler reads the settings from profiling_config when it is built.
            self.settings: dict[str, t.Any] = remoteconfig._applied_settings()

        def start(self) -> None:
            self._profiler.status = ServiceStatus.RUNNING

        def stop(self, flush: bool = True) -> None:
            self._profiler.status = ServiceStatus.STOPPED

    monkeypatch.setattr(profiler_module, "Profiler", FakeProfiler)
    monkeypatch.delattr(bootstrap, "profiler", raising=False)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)
    # Restore the settings and collectors _restart_profiler applies to profiling_config.
    for path in [*(path for path, _ in remoteconfig._SETTINGS.values()), *remoteconfig._COLLECTOR_ARGUMENTS.values()]:
        owner, name = remoteconfig._setting_owner(path)
        monkeypatch.setattr(owner, name, getattr(owner, name))
    try:
        yield created
    finally:
        # _restart_profiler may set the module flag after monkeypatch; force-clear so a
        # later GC-only bootstrap test cannot see a leaked suppress under random order.
        remoteconfig._GC_BOOTSTRAP_SUPPRESSED = False
        remoteconfig._GC_RESUME_ON_WITHDRAWAL = False
        if hasattr(bootstrap, "profiler"):
            del bootstrap.profiler


def test_stop_profiler_stops_and_removes_profiler(created_profilers: list[dict[str, bool]]) -> None:
    started = profiler_module.Profiler()
    started.start()
    lifecycle.set_profiler(started)
    assert lifecycle.current_profiler() is started

    with lifecycle.lock:
        lifecycle.stop_profiler()

    assert started._profiler.status == ServiceStatus.STOPPED
    assert lifecycle.current_profiler() is None
    assert not hasattr(bootstrap, "profiler")


def test_stop_profiler_without_profiler_is_a_no_op(created_profilers: list[dict[str, bool]]) -> None:
    with lifecycle.lock:
        lifecycle.stop_profiler()

    assert lifecycle.current_profiler() is None


def test_start_profiler_replaces_profiler(created_profilers: list[dict[str, bool]]) -> None:
    # Importing sitecustomize starts a profiler, so it is imported once Profiler is replaced.
    from ddtrace.profiling.bootstrap import sitecustomize

    sitecustomize.start_profiler()
    first = bootstrap.profiler
    sitecustomize.start_profiler()

    assert first._profiler.status == ServiceStatus.STOPPED
    assert bootstrap.profiler is not first
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


@pytest.mark.parametrize(
    "profilers,expected",
    [
        ({"cpuTime": True}, _collectors(stack=True)),
        ({"wallTime": True}, _collectors(stack=True)),
        ({"heapObjects": True}, _collectors(memory=True)),
        ({"heapSize": True}, _collectors(memory=True)),
        ({"allocations": True}, _collectors(memory=True)),
        ({"locks": True}, _collectors(lock=True)),
        ({"exceptions": True}, _collectors(exception=True)),
        (
            {
                "cpuTime": True,
                "wallTime": False,
                "heapSize": False,
                "allocations": True,
                "locks": True,
                "exceptions": True,
            },
            _collectors(stack=True, memory=True, lock=True, exception=True),
        ),
        ({"unknown": True}, _collectors()),
    ],
)
def test_wanted_collectors_maps_profilers_to_collectors(
    monkeypatch: pytest.MonkeyPatch, profilers: dict[str, bool], expected: dict[str, bool]
) -> None:
    monkeypatch.setattr(remoteconfig, "stack_is_available", True)
    monkeypatch.setattr(remoteconfig, "exception_is_available", True)

    assert remoteconfig._wanted_collectors(profilers) == expected


def test_wanted_collectors_keeps_unavailable_collectors_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remoteconfig, "stack_is_available", False)
    monkeypatch.setattr(remoteconfig, "exception_is_available", False)

    profilers = {"cpuTime": True, "wallTime": True, "heapSize": True, "locks": True, "exceptions": True}
    assert remoteconfig._wanted_collectors(profilers) == _collectors(memory=True, lock=True)


def test_wanted_collectors_ignores_heap_when_sample_size_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remoteconfig, "stack_is_available", True)
    monkeypatch.setattr(remoteconfig, "exception_is_available", True)
    monkeypatch.setattr(profiling_config.heap, "sample_size", 0)

    profilers: dict[str, bool] = {"heapSize": True, "heapObjects": True, "allocations": True}
    assert remoteconfig._wanted_collectors(profilers) == _collectors()


def test_configs_set_profilers_ignores_unavailable_memory_views(monkeypatch: pytest.MonkeyPatch) -> None:
    # heap.sample_size == 0 means memory views cannot start; omitting them from an
    # all-off policy must still count as disabling every available view.
    monkeypatch.setattr(remoteconfig, "stack_is_available", True)
    monkeypatch.setattr(remoteconfig, "exception_is_available", True)
    monkeypatch.setattr(profiling_config.heap, "sample_size", 0)
    monkeypatch.setattr(
        remoteconfig,
        "_PROFILERS_FROM_ENV",
        {
            "cpuTime": True,
            "wallTime": True,
            "heapObjects": True,
            "heapSize": True,
            "allocations": True,
            "exceptions": True,
            "locks": True,
        },
    )
    # Disable every non-memory view; leave heap* / allocations unset.
    disabled: dict[str, bool] = {
        "cpuTime": False,
        "wallTime": False,
        "exceptions": False,
        "locks": False,
    }
    assert remoteconfig._configs_set_profilers([{"profilers": disabled}]) is True


def test_restart_profiler_starts_wanted_collectors(created_profilers: list[dict[str, bool]]) -> None:
    wanted = _collectors(stack=True, lock=True)

    remoteconfig._restart_profiler(wanted, remoteconfig._settings_from_env())

    assert created_profilers == [wanted]
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING
    assert remoteconfig._running_collectors() == wanted


def test_restart_profiler_without_enabled_collectors_stops_profiler(created_profilers: list[dict[str, bool]]) -> None:
    remoteconfig._restart_profiler(_collectors(stack=True), remoteconfig._settings_from_env())
    started = bootstrap.profiler

    remoteconfig._restart_profiler(_collectors(), remoteconfig._settings_from_env())

    assert len(created_profilers) == 1
    assert started._profiler.status == ServiceStatus.STOPPED
    assert not hasattr(bootstrap, "profiler")
    assert remoteconfig._running_collectors() == _collectors()


def test_restart_profiler_applies_settings_before_building_profiler(created_profilers: list[dict[str, bool]]) -> None:
    settings = {**remoteconfig._settings_from_env(), "maxStackDepth": 32, "pythonMemoryMemDomain": False}

    remoteconfig._restart_profiler(_collectors(stack=True), settings)

    assert profiling_config.max_frames == 32
    assert profiling_config.memory.mem_domain_enabled is False
    assert bootstrap.profiler.settings == settings


def test_restart_profiler_marks_wanted_collectors_enabled(created_profilers: list[dict[str, bool]]) -> None:
    remoteconfig._restart_profiler(_collectors(lock=True), remoteconfig._settings_from_env())

    assert profiling_config.stack.enabled is False
    assert profiling_config.lock.enabled is True
    # The profiler_config tag of the uploaded profiles reads them.
    assert "stack_v2" not in config_str(profiling_config)
    assert "lock" in config_str(profiling_config)


def test_restart_profiler_applies_settings_without_enabled_collectors(created_profilers: list[dict[str, bool]]) -> None:
    remoteconfig._restart_profiler(_collectors(), {**remoteconfig._settings_from_env(), "maxStackDepth": 10})

    assert created_profilers == []
    assert profiling_config.max_frames == 10


def test_start_profiler_waits_for_lifecycle_lock(created_profilers: list[dict[str, bool]]) -> None:
    # Importing sitecustomize starts a profiler, so it is imported once Profiler is replaced.
    from ddtrace.profiling.bootstrap import sitecustomize

    # Stop the profiler before starting the new one.
    with lifecycle.lock:
        lifecycle.stop_profiler()
        created_profilers.clear()

    # The remote config callback holds the lock while it swaps the profiler.
    with lifecycle.lock:
        thread = threading.Thread(target=sitecustomize.start_profiler)
        thread.start()
        thread.join(timeout=0.1)
        assert thread.is_alive()
        assert created_profilers == []

    thread.join()
    assert created_profilers == [{"_gc_collector_enabled": remoteconfig.gc_bootstrap_enabled()}]
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_start_profiler_after_remote_config_disabled_all_collectors(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]]
) -> None:
    # Importing sitecustomize starts a profiler, so it is imported once Profiler is replaced.
    from ddtrace.profiling.bootstrap import sitecustomize

    with lifecycle.lock:
        lifecycle.stop_profiler()
        created_profilers.clear()

    monkeypatch.setattr(profiling_config.pytorch, "enabled", False)
    monkeypatch.setattr(profiling_config.native_heap, "enabled", False)
    # GC Time is env-only; remote all-off suppresses bootstrap without clearing the opt-in.
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    # The remote config payload arrives before post_preload imports ddtrace.profiling.auto.
    with lifecycle.lock:
        remoteconfig._restart_profiler(
            _collectors(),
            remoteconfig._settings_from_env(),
            configs=[
                _profiling_content(
                    {"env": ENV},
                    dict.fromkeys(
                        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
                    ),
                )
            ],
        )

    assert profiling_config.gc_time.enabled is True
    assert remoteconfig.gc_bootstrap_enabled() is False
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False
    sitecustomize.start_profiler()

    assert created_profilers == []
    assert lifecycle.current_profiler() is None
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True


@pytest.mark.parametrize("only_enabled", ("native_heap", "gc_time"))
def test_start_profiler_with_only_native_heap_or_gc_enabled(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], only_enabled: str
) -> None:
    # Importing sitecustomize starts a profiler, so it is imported once Profiler is replaced.
    from ddtrace.profiling.bootstrap import sitecustomize

    with lifecycle.lock:
        lifecycle.stop_profiler()
        created_profilers.clear()

    for setting in (
        profiling_config.stack,
        profiling_config.memory,
        profiling_config.lock,
        profiling_config.exception,
        profiling_config.pytorch,
        profiling_config.native_heap,
        profiling_config.gc_time,
    ):
        monkeypatch.setattr(setting, "enabled", False)
    # Native heap profiling has no collector, but the Profiler arms it when it starts.
    monkeypatch.setattr(getattr(profiling_config, only_enabled), "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    if only_enabled == "gc_time":
        monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)

    sitecustomize.start_profiler()

    assert created_profilers == [{"_gc_collector_enabled": only_enabled == "gc_time"}]
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_product_activated_when_profiling_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from ddtrace.internal.profiling import product

    # profiling_config is imported at module level from its origin: product's own
    # import renames it, so accessing it through product is not an explicit re-export.
    monkeypatch.setattr(profiling_config, "enabled", False)
    assert not product.activated()

    monkeypatch.setattr(profiling_config, "enabled", True)
    assert product.activated()


@pytest.fixture
def callback(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]]
) -> remoteconfig.ProfilingRCCallback:
    monkeypatch.setattr(config, "service", SERVICE)
    monkeypatch.setattr(config, "env", ENV)
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    return remoteconfig.ProfilingRCCallback()


def _start_bootstrap_profiler(collectors: dict[str, bool]) -> None:
    bootstrap.profiler = profiler_module.Profiler(**collectors)
    bootstrap.profiler.start()


def test_reverting_config_after_failed_restart_restarts_profiler(
    monkeypatch: pytest.MonkeyPatch,
    callback: remoteconfig.ProfilingRCCallback,
    created_profilers: list[dict[str, bool]],
) -> None:
    _set_env_profilers(monkeypatch, enabled=True)
    _start_bootstrap_profiler(_env_collectors())
    env_profiler = bootstrap.profiler

    def fail_start(self: t.Any) -> None:
        raise RuntimeError("cannot start")

    with monkeypatch.context() as m:
        m.setattr(profiler_module.Profiler, "start", fail_start)
        callback([_payload("env", _profiling_content({"env": ENV}, {"locks": False}))])

    assert env_profiler._profiler.status == ServiceStatus.STOPPED
    assert not hasattr(bootstrap, "profiler")

    # The merged configuration is the one from the environment again, but no profiler runs.
    callback([_payload("env", None)])

    assert created_profilers[-1] == _env_collectors()
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_non_profiling_payload_keeps_auto_started_profiler(
    monkeypatch: pytest.MonkeyPatch, callback: remoteconfig.ProfilingRCCallback
) -> None:
    # ddtrace.profiling.auto starts a profiler even when profiling is disabled in the environment.
    _set_env_profilers(monkeypatch, enabled=False)
    _start_bootstrap_profiler(_collectors(stack=True, memory=True, lock=True, exception=True))
    auto_profiler = bootstrap.profiler

    callback([_payload("probe", {"id": "probe", "type": "LOG_PROBE"})])

    assert bootstrap.profiler is auto_profiler
    assert auto_profiler._profiler.status == ServiceStatus.RUNNING


def test_removing_config_restores_env_collectors(
    monkeypatch: pytest.MonkeyPatch, callback: remoteconfig.ProfilingRCCallback
) -> None:
    _set_env_profilers(monkeypatch, enabled=True, lock=False)
    _start_bootstrap_profiler(_env_collectors())

    callback([_payload("env", _profiling_content({"env": ENV}, {"locks": True}))])
    # A fresh binding: asserting directly on the member expression would narrow it
    # for the rest of the function, making the False assert below statically
    # unreachable to mypy.
    lock_enabled = profiling_config.lock.enabled
    assert lock_enabled is True

    # The configuration from the environment still has the lock collector disabled.
    callback([_payload("env", None)])

    assert profiling_config.lock.enabled is False
    assert remoteconfig._running_collectors() == _env_collectors()


def test_removing_config_restores_env_settings(
    monkeypatch: pytest.MonkeyPatch, callback: remoteconfig.ProfilingRCCallback
) -> None:
    _set_env_profilers(monkeypatch, enabled=True)
    _start_bootstrap_profiler(_env_collectors())

    callback([_payload("env", _profiling_content({"env": ENV}, {}, {"maxStackDepth": 32}))])

    # Only a setting changed, so the profiler is rebuilt with the same collectors.
    assert remoteconfig._running_collectors() == _env_collectors()
    assert bootstrap.profiler.settings["maxStackDepth"] == 32
    assert profiling_config.max_frames == 32

    callback([_payload("env", None)])

    assert bootstrap.profiler.settings == remoteconfig._settings_from_env()
    assert profiling_config.max_frames == profiling_config.parsed.max_frames


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_ENABLED": "true",
        "DD_PROFILING_GC_TIME_ENABLED": "true",
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_remote_config_profiling_off_stops_gc_collector",
    },
    err=None,
)
def test_remote_config_profiling_off_stops_gc_collector() -> None:
    # Remote config turning every profiler off stops the GC collector too, instead of leaving a GC-only profiler.
    from typing import Optional

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
    from ddtrace.internal.profiling import lifecycle
    from ddtrace.internal.profiling import remoteconfig
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.service import ServiceStatus
    import ddtrace.profiling.auto  # noqa: F401
    from ddtrace.profiling.collector.gc import GCCollector
    from ddtrace.profiling.profiler import Profiler

    started: Optional[Profiler] = lifecycle.current_profiler()
    assert started is not None
    gc_collectors: list[GCCollector] = [c for c in started._profiler._collectors if isinstance(c, GCCollector)]
    assert len(gc_collectors) == 1
    assert _gc_pause._state()["installed"] == 1

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    payload: Payload = Payload(
        metadata=ConfigMetadata(id="off", product_name="DEBUG", sha256_hash=None, length=None, tuf_version=1),
        path="datadog/2/DEBUG/off/config",
        content={"profilers": profilers_off},
    )
    remoteconfig.ProfilingRCCallback()([payload])

    assert lifecycle.current_profiler() is None
    assert gc_collectors[0].status is ServiceStatus.STOPPED
    assert _gc_pause._state()["installed"] == 0


def test_handle_profiling_configs_all_off_restarts_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # GC is not in _COLLECTOR_ARGUMENTS, so a GC-only profiler looks like all-false
    # collectors. An explicit all-off payload must still call _restart_profiler.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)

    calls: list[dict[str, bool]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])

    assert calls == [_collectors()]


def test_handle_profiling_configs_settings_noop_keeps_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # Same all-false match as the all-off case, but a settings-only payload that
    # repeats the applied settings must not fall through and stop GC-only.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)

    calls: list[dict[str, bool]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    applied: dict[str, t.Any] = remoteconfig._settings_from_env()
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([{"settings": {"maxStackDepth": applied["maxStackDepth"]}}])

    assert calls == []


def test_handle_profiling_configs_settings_change_restarts_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # A settings-only payload that *changes* a setting must restart so the new value
    # applies, without treating the all-false collectors as a stop of GC-only.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)

    calls: list[dict[str, bool]] = []
    settings_seen: list[dict[str, t.Any]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))
        settings_seen.append(dict(settings))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    applied: dict[str, t.Any] = remoteconfig._settings_from_env()
    new_depth: int = int(applied["maxStackDepth"]) + 1
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([{"settings": {"maxStackDepth": new_depth}}])

    assert calls == [_collectors()]
    assert settings_seen[-1]["maxStackDepth"] == new_depth


def test_restart_profiler_settings_change_keeps_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]]
) -> None:
    # _restart_profiler always stops first. When a GC-only profiler was running and the
    # payload is settings-only (not an explicit all-off), rebuild so GC stays on.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    settings: dict[str, t.Any] = {**remoteconfig._settings_from_env(), "maxStackDepth": 32}
    remoteconfig._restart_profiler(_collectors(), settings, configs=[{"settings": {"maxStackDepth": 32}}])

    assert len(created_profilers) == 1
    assert profiling_config.max_frames == 32
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_restart_profiler_all_off_does_not_restart_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # Explicit all-off must still stop GC-only without starting it again.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, profilers_off)],
    )

    assert created_profilers == []
    assert remoteconfig._GC_BOOTSTRAP_SUPPRESSED is True
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True


def test_restart_profiler_unavailable_heap_does_not_start_gc_only(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # heap.sample_size == 0 means heapSize cannot run. A heapSize-only RC enable must
    # not start a profiler just to carry the env GC opt-in.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(profiling_config.heap, "sample_size", 0)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)

    wanted: dict[str, bool] = remoteconfig._wanted_collectors({"heapSize": True})
    assert wanted == _collectors()
    remoteconfig._restart_profiler(
        wanted,
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {"heapSize": True})],
    )

    assert created_profilers == []
    assert remoteconfig.gc_bootstrap_enabled() is True


def test_restart_profiler_withdraw_temporary_enable_keeps_gc(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # Local GC-only, then a temporary RC cpuTime enable, then withdraw. Withdrawal must
    # restart GC-only because local GC was running before the policy.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())

    remoteconfig._restart_profiler(
        _collectors(stack=True),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {"cpuTime": True})],
    )
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
    created_profilers.clear()

    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors(stack=True))
    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {})],
    )

    assert len(created_profilers) == 1
    assert created_profilers[0] == _collectors()
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False


def test_restart_profiler_settings_change_preserves_gc_resume_marker(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # Local GC-only → temporary cpuTime → maxStackDepth change must keep the resume
    # marker so withdrawal still restores GC-only.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())

    remoteconfig._restart_profiler(
        _collectors(stack=True),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {"cpuTime": True})],
    )
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
    created_profilers.clear()

    # Mixed RC+GC is now running; a settings-only restart still has RC collectors.
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors(stack=True))
    settings: dict[str, t.Any] = {**remoteconfig._settings_from_env(), "maxStackDepth": 48}
    remoteconfig._restart_profiler(
        _collectors(stack=True),
        settings,
        configs=[_profiling_content({"env": ENV}, {"cpuTime": True}, {"maxStackDepth": 48})],
    )
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
    assert profiling_config.max_frames == 48
    created_profilers.clear()

    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors(stack=True))
    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {})],
    )

    assert len(created_profilers) == 1
    assert created_profilers[0] == _collectors()
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False


def test_restart_profiler_withdraw_rc_started_profiler_stops_side_effect_gc(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # Auto profiling off: nothing local was running. RC starts CPU (Profiler also arms env
    # GC). Withdrawing that policy must stop everything — GC was only a side-effect.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())

    remoteconfig._restart_profiler(
        _collectors(stack=True),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {"cpuTime": True})],
    )
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False
    created_profilers.clear()

    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors(stack=True))
    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {})],
    )

    assert created_profilers == []
    assert lifecycle.current_profiler() is None
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False


def test_restart_profiler_all_off_after_rc_start_does_not_arm_gc_resume(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # RC starts CPU (side-effect GC), then a higher-priority all-off. Resume must stay false so
    # withdrawing all-off does not leave GC running alone.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())

    remoteconfig._restart_profiler(
        _collectors(stack=True),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {"cpuTime": True})],
    )
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False
    created_profilers.clear()

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors(stack=True))
    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, profilers_off)],
    )
    assert created_profilers == []
    assert remoteconfig._GC_BOOTSTRAP_SUPPRESSED is True
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False

    # Withdraw all-off: suppress clears, but GC must not restart alone.
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {})],
    )
    assert created_profilers == []
    assert lifecycle.current_profiler() is None
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False


def test_restart_profiler_keeps_resume_flag_when_manual_profiler_blocks(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # Pending resume must survive a blocked start so a later eligible update can retry.
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", True)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)

    blocker: profiler_module.Profiler = profiler_module.Profiler()
    blocker.start()
    profiler_module.Profiler._active_instance = blocker
    before_count: int = len(created_profilers)

    try:
        remoteconfig._restart_profiler(
            _collectors(),
            remoteconfig._settings_from_env(),
            configs=[_profiling_content({"env": ENV}, {})],
        )
    finally:
        profiler_module.Profiler._active_instance = None

    # Blocked path returns before constructing a replacement Profiler.
    assert len(created_profilers) == before_count
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
    assert lifecycle.current_profiler() is None


def test_restart_profiler_keeps_resume_flag_when_start_fails(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", True)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)

    def fail_start(self: t.Any) -> None:
        raise RuntimeError("cannot start")

    monkeypatch.setattr(profiler_module.Profiler, "start", fail_start)

    remoteconfig._restart_profiler(
        _collectors(),
        remoteconfig._settings_from_env(),
        configs=[_profiling_content({"env": ENV}, {})],
    )

    assert len(created_profilers) == 1
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
    assert lifecycle.current_profiler() is None


def test_handle_profiling_configs_unknown_profiler_keeps_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # Unknown profiler keys are ignored by _wanted_collectors; they must not count
    # as an explicit profilers request that stops a GC-only profiler.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)

    calls: list[dict[str, bool]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {"unknown": True, "gcTime": True})])

    assert calls == []


def test_handle_profiling_configs_all_off_keeps_non_gc_bootstrap_profiler(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # PyTorch-only (or any non-GC) bootstrap also reports all-false RC collectors.
    # An unchanged all-off payload must not fall through and stop it.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)
    # GC disabled: pending GC bootstrap must not look like this non-GC case.
    monkeypatch.setattr(profiling_config.gc_time, "enabled", False)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", False)

    calls: list[dict[str, bool]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)
    # A running non-GC bootstrap: not None, so gc_bootstrap_pending stays false.
    monkeypatch.setattr(lifecycle, "current_profiler", lambda: object())

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])

    assert calls == []


def test_handle_profiling_configs_all_off_before_gc_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # All-off before post_preload with settings unchanged must suppress GC bootstrap
    # without clearing the env opt-in or rewriting other collector defaults.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=True, memory=True, lock=True, exception=True)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)

    calls: list[dict[str, bool]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(lifecycle, "current_profiler", lambda: None)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])

    assert calls == []
    assert profiling_config.gc_time.enabled is True
    assert remoteconfig.gc_bootstrap_enabled() is False
    assert profiling_config.stack.enabled is True
    assert profiling_config.memory.enabled is True
    assert profiling_config.lock.enabled is True
    assert profiling_config.exception.enabled is True


def test_handle_profiling_configs_withdraw_all_off_restores_gc_before_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # All-off before bootstrap suppresses GC; withdrawing that payload (including a
    # settings change that forces _restart_profiler) must lift suppress so bootstrap
    # can still honor the env opt-in.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)

    restarts: list[tuple[dict[str, bool], bool]] = []

    def capture(
        wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Optional[list[dict[str, t.Any]]] = None
    ) -> None:
        suppress: bool = not any(wanted.values()) and (
            configs is not None and remoteconfig._configs_set_profilers(configs)
        )
        remoteconfig._apply_collectors(wanted, suppress_gc_bootstrap=suppress)
        restarts.append((dict(wanted), remoteconfig._GC_BOOTSTRAP_SUPPRESSED))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(lifecycle, "current_profiler", lambda: None)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])
        assert profiling_config.gc_time.enabled is True
        assert remoteconfig.gc_bootstrap_enabled() is False
        # Unchanged-settings withdrawal.
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {})])
        assert remoteconfig.gc_bootstrap_enabled() is True
        # Re-suppress, then withdraw via a settings change that forces restart.
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])
        assert remoteconfig.gc_bootstrap_enabled() is False
        monkeypatch.setattr(
            remoteconfig,
            "_applied_settings",
            lambda: {**remoteconfig._settings_from_env(), "maxStackDepth": 999},
        )
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {})])

    assert profiling_config.gc_time.enabled is True
    assert remoteconfig.gc_bootstrap_enabled() is True
    assert restarts[-1][1] is False


def test_withdraw_all_off_resumes_gc_after_bootstrap_skipped_under_suppress(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # All-off before bootstrap suppresses GC. If sitecustomize then skips, withdrawal
    # must resume GC-only: clearing suppress alone cannot re-run bootstrap.
    # start_profiler takes lifecycle.lock itself, so call it outside the with-block.
    from ddtrace.profiling.bootstrap import sitecustomize

    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)
    monkeypatch.setattr(profiling_config.pytorch, "enabled", False)
    monkeypatch.setattr(profiling_config.native_heap, "enabled", False)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        lifecycle.stop_profiler()
        created_profilers.clear()
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])
        assert remoteconfig.gc_bootstrap_enabled() is False
        assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False

    sitecustomize.start_profiler()
    assert created_profilers == []
    assert lifecycle.current_profiler() is None
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True

    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {})])

    assert remoteconfig._GC_BOOTSTRAP_SUPPRESSED is False
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False
    assert len(created_profilers) == 1
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_withdraw_all_off_resumes_gc_after_pytorch_bootstrap_under_suppress(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # All-off suppresses GC, but PyTorch still starts a non-GC bootstrap. Withdrawal must
    # replace that instance with a GC-inclusive one; resume must not require profiler is None.
    from ddtrace.profiling.bootstrap import sitecustomize

    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)
    monkeypatch.setattr(profiling_config.pytorch, "enabled", True)
    monkeypatch.setattr(profiling_config.native_heap, "enabled", False)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        lifecycle.stop_profiler()
        created_profilers.clear()
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])
        assert remoteconfig.gc_bootstrap_enabled() is False
        assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False

    sitecustomize.start_profiler()
    assert len(created_profilers) == 1
    assert created_profilers[0] == {"_gc_collector_enabled": False}
    assert lifecycle.current_profiler() is not None
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
    created_profilers.clear()

    with lifecycle.lock:
        monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)
        monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
        monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {})])

    assert remoteconfig._GC_BOOTSTRAP_SUPPRESSED is False
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False
    assert len(created_profilers) == 1
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_handle_profiling_configs_withdraw_all_off_resumes_stopped_gc_only(
    monkeypatch: pytest.MonkeyPatch, created_profilers: list[dict[str, bool]], tracer_identity: None
) -> None:
    # After bootstrap, remote all-off stops a GC-only profiler. Withdrawal must
    # restart it: clearing _GC_BOOTSTRAP_SUPPRESSED alone is too late for sitecustomize.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)
    monkeypatch.setattr(profiling_config.gc_time, "enabled", True)
    monkeypatch.setattr(remoteconfig, "_GC_TIME_FROM_ENV", True)
    monkeypatch.setattr(remoteconfig, "_GC_BOOTSTRAP_SUPPRESSED", False)
    monkeypatch.setattr(remoteconfig, "_GC_RESUME_ON_WITHDRAWAL", False)

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        # Simulate a running GC-only bootstrap profiler (all RC collectors false).
        _start_bootstrap_profiler(_collectors())
        monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, profilers_off)])
        assert lifecycle.current_profiler() is None
        assert remoteconfig._GC_BOOTSTRAP_SUPPRESSED is True
        assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is True
        created_profilers.clear()

        monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: False)
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {})])

    assert remoteconfig._GC_BOOTSTRAP_SUPPRESSED is False
    assert remoteconfig._GC_RESUME_ON_WITHDRAWAL is False
    assert len(created_profilers) == 1
    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING


def test_handle_profiling_configs_unavailable_profiler_keeps_gc_only_profiler(
    monkeypatch: pytest.MonkeyPatch, tracer_identity: None
) -> None:
    # Enabling an unavailable profiler (exceptions before 3.12) leaves wanted
    # collectors unchanged and must not stop a GC-only profiler.
    monkeypatch.setattr(remoteconfig, "debug_configs", {})
    _set_env_profilers(monkeypatch, enabled=False, stack=False, memory=False, lock=False, exception=False)
    monkeypatch.setattr(remoteconfig, "exception_is_available", False)

    calls: list[dict[str, bool]] = []

    def capture(wanted: dict[str, bool], settings: dict[str, t.Any], configs: t.Any = None) -> None:
        calls.append(dict(wanted))

    monkeypatch.setattr(remoteconfig, "_restart_profiler", capture)
    monkeypatch.setattr(remoteconfig, "_running_collectors", lambda: _collectors())
    monkeypatch.setattr(remoteconfig, "_applied_settings", remoteconfig._settings_from_env)
    monkeypatch.setattr(remoteconfig, "_gc_bootstrap_profiler_running", lambda: True)

    callback: remoteconfig.ProfilingRCCallback = remoteconfig.ProfilingRCCallback()
    with lifecycle.lock:
        callback.handle_profiling_configs([_profiling_content({"env": ENV}, {"exceptions": True})])

    assert calls == []


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_ENABLED": "true",
        "DD_PROFILING_STACK_ENABLED": "false",
        "DD_PROFILING_MEMORY_ENABLED": "false",
        "DD_PROFILING_LOCK_ENABLED": "false",
        "DD_PROFILING_EXCEPTION_ENABLED": "false",
        "DD_PROFILING_PYTORCH_ENABLED": "false",
        "DD_PROFILING_GC_TIME_ENABLED": "true",
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_remote_config_all_off_stops_gc_only_profiler",
    },
    err=None,
)
def test_remote_config_all_off_stops_gc_only_profiler() -> None:
    # A GC-only profiler reports all False from _running_collectors. An explicit
    # all-off payload must still stop it, not skip as "already configured."
    from typing import Optional

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
    from ddtrace.internal.profiling import lifecycle
    from ddtrace.internal.profiling import remoteconfig
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.service import ServiceStatus
    import ddtrace.profiling.auto  # noqa: F401
    from ddtrace.profiling.collector.gc import GCCollector
    from ddtrace.profiling.profiler import Profiler

    started: Optional[Profiler] = lifecycle.current_profiler()
    assert started is not None
    assert remoteconfig._running_collectors() == dict.fromkeys(remoteconfig._COLLECTOR_ARGUMENTS, False)
    gc_collectors: list[GCCollector] = [c for c in started._profiler._collectors if isinstance(c, GCCollector)]
    assert len(gc_collectors) == 1
    assert _gc_pause._state()["installed"] == 1

    profilers_off: dict[str, bool] = dict.fromkeys(
        ("cpuTime", "wallTime", "heapObjects", "heapSize", "allocations", "exceptions", "locks"), False
    )
    payload: Payload = Payload(
        metadata=ConfigMetadata(id="off", product_name="DEBUG", sha256_hash=None, length=None, tuf_version=1),
        path="datadog/2/DEBUG/off/config",
        content={"profilers": profilers_off},
    )
    remoteconfig.ProfilingRCCallback()([payload])

    assert lifecycle.current_profiler() is None
    assert gc_collectors[0].status is ServiceStatus.STOPPED
    assert _gc_pause._state()["installed"] == 0


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_ENABLED": "false",
        "DD_PROFILING_GC_TIME_ENABLED": "true",
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_remote_config_settings_do_not_start_gc_only_profiler",
    },
    err=None,
)
def test_remote_config_settings_do_not_start_gc_only_profiler() -> None:
    # With profiling disabled and only the GC flag on, a settings-only update must not start a GC-only profiler.
    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
    from ddtrace.internal.profiling import lifecycle
    from ddtrace.internal.profiling import remoteconfig
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.settings.profiling import config as profiling_config

    payload: Payload = Payload(
        metadata=ConfigMetadata(id="settings", product_name="DEBUG", sha256_hash=None, length=None, tuf_version=1),
        path="datadog/2/DEBUG/settings/config",
        content={"settings": {"maxStackDepth": 32}},
    )
    remoteconfig.ProfilingRCCallback()([payload])

    # The setting is applied, so the update did reach the restart.
    assert profiling_config.max_frames == 32
    assert lifecycle.current_profiler() is None
    # No GC collector started outside a profiler either: nothing times GC pauses.
    assert _gc_pause._state()["installed"] == 0


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM not supported on Windows")
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_ENABLED": None,
        "DD_REMOTE_CONFIGURATION_ENABLED": "true",
        "_DD_PROFILING_REMOTE_CONFIG_EXPERIMENT": "true",
    },
    status=-15,
    out=lambda s: s.count("flushed") == 1,
    err=None,
)
def test_profiler_started_off_main_thread_flushes_on_sigterm() -> None:
    # Remote Config starts the profiler from its own thread, where signal handlers cannot be installed.
    import os
    import signal
    import threading
    from unittest import mock

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.profiling import product
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
    from ddtrace.profiling import profiler

    with (
        mock.patch.object(remoteconfig_poller, "register_callback"),
        mock.patch.object(remoteconfig_poller, "enable_product"),
    ):
        product.start()

    with mock.patch.object(ddup, "upload", lambda *a, **kw: print("flushed", flush=True)):
        p = profiler.Profiler()
        thread = threading.Thread(target=p.start)
        thread.start()
        thread.join()

        os.kill(os.getpid(), signal.SIGTERM)

        # (unreachable: the exit handler re-raises SIGTERM with SIG_DFL, killing the process)


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_ENABLED": None,
        "DD_REMOTE_CONFIGURATION_ENABLED": "true",
        "_DD_PROFILING_REMOTE_CONFIG_EXPERIMENT": "true",
    },
    err=None,
)
def test_product_subscribes_to_apm_profiling() -> None:
    from unittest import mock

    from ddtrace.internal.native import RemoteConfigProduct
    from ddtrace.internal.profiling import product
    from ddtrace.internal.profiling import remoteconfig
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller

    products = [RemoteConfigProduct.ApmProfiling]

    with (
        mock.patch.object(remoteconfig_poller, "register_callback") as register_callback,
        mock.patch.object(remoteconfig_poller, "enable_product") as enable_product,
    ):
        product.start()

    assert [c.args[0] for c in register_callback.call_args_list] == products
    assert isinstance(register_callback.call_args_list[0].args[1], remoteconfig.ProfilingRCCallback)
    assert [c.args[0] for c in enable_product.call_args_list] == products

    with (
        mock.patch.object(remoteconfig_poller, "unregister_callback") as unregister_callback,
        mock.patch.object(remoteconfig_poller, "disable_product") as disable_product,
    ):
        product.stop()

    assert [c.args[0] for c in unregister_callback.call_args_list] == products
    assert [c.args[0] for c in disable_product.call_args_list] == products


@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_PROFILING_ENABLED": "true",
        "DD_REMOTE_CONFIGURATION_ENABLED": "false",
        "_DD_PROFILING_REMOTE_CONFIG_EXPERIMENT": "true",
    },
    out="OK\n",
    err=None,
)
def test_profiler_starts_with_remote_config_disabled() -> None:
    from ddtrace.internal.native import RemoteConfigProduct
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
    from ddtrace.internal.service import ServiceStatus
    from ddtrace.profiling import bootstrap

    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING
    assert remoteconfig_poller.get_registered(RemoteConfigProduct.ApmProfiling) is None

    print("OK")


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_ENABLED": "true",
        "DD_REMOTE_CONFIGURATION_ENABLED": "true",
        "_DD_PROFILING_REMOTE_CONFIG_EXPERIMENT": "true",
    },
    out="OK\n",
    err=None,
)
def test_profiler_starts_when_remote_config_fails_to_start() -> None:
    from ddtrace.internal.remoteconfig.products import client

    def fail_start() -> None:
        raise RuntimeError("remote configuration failed to start")

    client.start = fail_start

    import ddtrace.auto  # noqa: F401
    from ddtrace.internal.native import RemoteConfigProduct
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
    from ddtrace.internal.service import ServiceStatus
    from ddtrace.profiling import bootstrap

    assert bootstrap.profiler._profiler.status == ServiceStatus.RUNNING
    # The profiling product depends on remote-configuration, so it does not subscribe to Remote Config.
    assert remoteconfig_poller.get_registered(RemoteConfigProduct.ApmProfiling) is None

    print("OK")


@pytest.mark.subprocess(env={"DD_PROFILING_ENABLED": "false"})
def test_loading_product_does_not_import_profiler() -> None:
    # The product manager loads every product, so this runs in every process, with profiling enabled or not.
    # Importing ddtrace.profiling would load the whole profiler and install its asyncio hooks.
    import sys

    from ddtrace.internal.products import get_product_entry_points

    (entry_point,) = [ep for ep, _ in get_product_entry_points() if ep.name == "profiler"]
    entry_point.load()

    assert "ddtrace.profiling" not in sys.modules
