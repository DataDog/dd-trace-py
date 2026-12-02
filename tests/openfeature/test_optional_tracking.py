from collections.abc import Mapping
from dataclasses import replace
import json
import os
from pathlib import Path
from unittest.mock import Mock

from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode
from openfeature.flag_evaluation import FlagEvaluationDetails
from openfeature.flag_evaluation import FlagType
from openfeature.hook import HookContext
import pytest

from ddtrace.internal.openfeature import _flagevaluation_writer
from ddtrace.internal.openfeature import _tracking
from ddtrace.internal.openfeature._flag_eval_evp_hook import FlagEvalEVPHook
from ddtrace.internal.openfeature._flagevaluation_writer import METADATA_OBSERVE_FULL_EVALUATION_DATA
from ddtrace.internal.openfeature._flagevaluation_writer import FlagEvaluationWriter
from ddtrace.internal.periodic import PeriodicService
from ddtrace.openfeature import DatadogCoreProvider
from ddtrace.openfeature import configuration_from_string
from ddtrace.openfeature import create_datadog_tracking_hooks


@pytest.fixture
def writers(monkeypatch):
    exposure, evaluation = Mock(), Mock()
    monkeypatch.setattr(_tracking, "_OwnedExposureWriter", exposure)
    monkeypatch.setattr(_tracking, "FlagEvaluationWriter", evaluation)
    return exposure, evaluation


def provider(hooks):
    wire = json.loads((Path(__file__).parent / "fixtures" / "portable-rules.json").read_text())["initial"]
    return DatadogCoreProvider(configuration_from_string(json.dumps(wire)), hooks=hooks)


def test_tracking_creation_and_lifecycle_are_explicit(writers):
    exposure, evaluation = writers
    tracking = create_datadog_tracking_hooks()
    exposure.assert_not_called()
    evaluation.assert_not_called()
    tracking.initialize()
    tracking.initialize()
    exposure.return_value.start.assert_called_once()
    evaluation.return_value.start.assert_called_once()
    value = provider(tracking.hooks)
    value.shutdown()
    exposure.return_value.stop.assert_not_called()
    evaluation.return_value.stop.assert_not_called()
    tracking.shutdown()
    tracking.shutdown()
    for factory in writers:
        factory.return_value.stop.assert_called_once()
        factory.return_value.join.assert_called_once_with(timeout=5.0)
    with pytest.raises(RuntimeError):
        tracking.initialize()


def test_real_client_deduplicates_exposures_but_records_every_evaluation(writers):
    exposure, evaluation = writers
    tracking = create_datadog_tracking_hooks()
    tracking.initialize()
    value = provider(tracking.hooks)
    register = getattr(api, "set_provider_and_wait", api.set_provider)
    register(value, domain="portable-tracking")
    context = EvaluationContext(targeting_key="subject", attributes={"country": "US", "dd_assignment_token": "private"})
    try:
        client = api.get_client("portable-tracking")
        assert [client.get_boolean_value("test-flag", False, context) for _ in range(10)] == [True] * 10
        exposure.return_value.enqueue.assert_called_once()
        event = exposure.return_value.enqueue.call_args.args[0]
        assert "dd_assignment_token" not in event["subject"]["attributes"]
        assert evaluation.return_value.enqueue.call_count == 10
        snapshot = evaluation.return_value.enqueue.call_args.args[0]
        assert snapshot.observe_full_evaluation_data is False
        assert snapshot.attrs == {}
    finally:
        api.shutdown()
        tracking.shutdown()


def test_failed_start_rolls_back_every_owned_writer(writers):
    exposure, evaluation = writers
    evaluation.return_value.start.side_effect = RuntimeError("startup failed")
    tracking = create_datadog_tracking_hooks()
    with pytest.raises(RuntimeError):
        tracking.initialize()
    exposure.return_value.stop.assert_called_once()
    evaluation.return_value.stop.assert_called_once()


@pytest.mark.parametrize("exposures,evaluations", [(True, False), (False, True), (False, False)])
def test_modes_are_independent(writers, exposures, evaluations):
    exposure, evaluation = writers
    tracking = create_datadog_tracking_hooks(exposure_logging=exposures, evaluation_logging=evaluations)
    assert len(tracking.hooks) == int(exposures) + int(evaluations)
    tracking.initialize()
    try:
        assert exposure.called is exposures
        assert evaluation.called is evaluations
    finally:
        tracking.shutdown()


def test_inherited_tracking_group_is_not_reused(writers, monkeypatch):
    tracking = create_datadog_tracking_hooks()
    tracking.initialize()
    monkeypatch.setattr(_tracking.os, "getpid", lambda: -1)
    with pytest.raises(RuntimeError):
        tracking.initialize()
    tracking.shutdown()
    for factory in writers:
        factory.return_value.stop.assert_not_called()


def test_exposure_overflow_never_flushes_synchronously(monkeypatch):
    writer = _tracking._OwnedExposureWriter(enabled=True, route_selector=Mock())
    flush = Mock()
    monkeypatch.setattr(writer, "periodic", flush)
    monkeypatch.setattr(_tracking, "PAYLOAD_SIZE_LIMIT", 4)
    writer.enqueue({"flag": {"key": "too-large"}})
    assert writer._buffer == []
    flush.assert_not_called()


@pytest.mark.subprocess()
def test_tracking_fork_requires_fresh_child_writers():
    import select
    from unittest.mock import patch

    from ddtrace.openfeature import create_datadog_tracking_hooks

    with patch("ddtrace.internal.openfeature._tracking._OwnedExposureWriter") as factory:
        tracking = create_datadog_tracking_hooks(evaluation_logging=False)
        tracking.initialize()
        read_fd, write_fd = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(read_fd)
            try:
                try:
                    tracking.initialize()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("Inherited tracking group was reused")
                tracking.shutdown()
                factory.return_value.stop.assert_not_called()
                fresh = create_datadog_tracking_hooks(evaluation_logging=False)
                fresh.initialize()
                fresh.shutdown()
                os.write(write_fd, b"ok")
            finally:
                os._exit(0)
        os.close(write_fd)
        try:
            readable, _, _ = select.select([read_fd], [], [], 3.0)
            assert readable, "Child tracking lifecycle blocked"
            assert os.read(read_fd, 16) == b"ok"
            factory.return_value.stop.assert_not_called()
        finally:
            os.close(read_fd)
            if os.waitpid(child, os.WNOHANG)[0] == 0:
                os.kill(child, 9)
                os.waitpid(child, 0)
            tracking.shutdown()


def test_late_error_does_not_consume_an_exposure(writers):
    exposure, _ = writers
    tracking = create_datadog_tracking_hooks(exposure_logging=True, evaluation_logging=False)
    tracking.initialize()
    value = provider(tracking.hooks)
    context = EvaluationContext(targeting_key="subject", attributes={"country": "US"})
    hook_context = HookContext(
        flag_key="test-flag",
        flag_type=FlagType.BOOLEAN,
        default_value=False,
        evaluation_context=context,
        client_metadata=Mock(),
        provider_metadata=value.get_metadata(),
    )
    hook = tracking.hooks[0]

    def details():
        resolution = value.resolve_boolean_details("test-flag", False, context)
        return FlagEvaluationDetails(
            flag_key="test-flag",
            value=resolution.value,
            reason=resolution.reason,
            variant=resolution.variant,
            flag_metadata=resolution.flag_metadata,
        )

    try:
        failed = details()
        hook.after(hook_context=hook_context, details=failed, hints={})
        failed.error_code = ErrorCode.GENERAL
        hook.finally_after(hook_context=hook_context, details=failed, hints={})
        exposure.return_value.enqueue.assert_not_called()
        success = details()
        hook.after(hook_context=hook_context, details=success, hints={})
        hook.finally_after(hook_context=hook_context, details=success, hints={})
        exposure.return_value.enqueue.assert_called_once()
    finally:
        tracking.shutdown()


@pytest.mark.parametrize("foreign", [False, True])
def test_owned_exposure_writer_guards_every_entry_point(monkeypatch, foreign):
    writer = _tracking._OwnedExposureWriter(enabled=True, route_selector=Mock())
    flush = Mock()
    monkeypatch.setattr(writer, "_flush", flush)
    pid = writer._owner_pid + int(foreign)
    monkeypatch.setattr(_tracking.os, "getpid", lambda: pid)
    writer.enqueue({"flag": {"key": "test"}})
    writer.periodic()
    writer.on_shutdown()
    assert len(writer._buffer) == (0 if foreign else 1)
    assert flush.call_count == (0 if foreign else 2)
    assert writer._autorestart is False


@pytest.mark.parametrize("autorestart", [False, True])
def test_evaluation_drain_worker_inherits_owner_restart_policy(monkeypatch, autorestart):
    worker = Mock()
    monkeypatch.setattr(_flagevaluation_writer, "PeriodicThread", Mock(return_value=worker))
    monkeypatch.setattr(PeriodicService, "_start_service", Mock())
    writer = FlagEvaluationWriter(route_selector=Mock())
    assert writer._autorestart is True
    writer._autorestart = autorestart
    writer._start_service()
    assert worker.__autorestart__ is autorestart
    worker.start.assert_called_once()


@pytest.mark.parametrize("full_queue", [False, True])
def test_full_data_filtering_preserves_writer_work_limits(monkeypatch, full_queue):
    class Attributes(Mapping):
        visits = 0

        def __iter__(self):
            self.visits += 1
            yield "dd_assignment_token"
            for index in range(10000):
                self.visits += 1
                yield "attribute-" + str(index)

        def __len__(self):
            return 10001

        def __getitem__(self, key):
            return "private-token" if key == "dd_assignment_token" else 1

    attributes = Attributes()
    actual = EvaluationContext(targeting_key="subject", attributes=attributes)
    value = provider([])
    metadata = value.resolve_boolean_details("test-flag", False, EvaluationContext()).flag_metadata
    metadata._dd_evaluation_context = actual
    metadata[METADATA_OBSERVE_FULL_EVALUATION_DATA] = True
    details = FlagEvaluationDetails(flag_key="test-flag", value=True, variant="on", flag_metadata=metadata)
    context = HookContext("test-flag", FlagType.BOOLEAN, False, actual, provider_metadata=value.get_metadata())
    writer = FlagEvaluationWriter(route_selector=Mock())
    monkeypatch.setattr(writer._queue, "full", lambda: full_queue)
    tracking = create_datadog_tracking_hooks(exposure_logging=False)
    tracking._active_pid = _tracking.os.getpid()
    tracking._evaluation_hook = FlagEvalEVPHook(writer)
    tracking.hooks[0].finally_after(hook_context=context, details=details, hints={})
    if full_queue:
        assert attributes.visits == 0
        assert writer._queue.empty()
    else:
        event = writer._queue.get_nowait()
        assert "dd_assignment_token" not in event.attrs
        assert 0 < attributes.visits < 1000


def test_configuration_identity_controls_exposure_deduplication(writers):
    exposure, _ = writers
    tracking = create_datadog_tracking_hooks(evaluation_logging=False)
    tracking.initialize()
    value = provider(tracking.hooks)
    register = getattr(api, "set_provider_and_wait", api.set_provider)
    register(value, domain="portable-config-identity")
    context = EvaluationContext(targeting_key="subject", attributes={"country": "US"})
    try:
        client = api.get_client("portable-config-identity")
        assert client.get_boolean_value("test-flag", False, context) is True
        original = value.get_configuration()
        refreshed = replace(original, rules=replace(original.rules, etag="new-etag", fetched_at=999))
        value.set_configuration(refreshed)
        assert client.get_boolean_value("test-flag", False, context) is True
        exposure.return_value.enqueue.assert_called_once()
        with pytest.raises(ValueError):
            value.set_configuration(configuration_from_string("private-invalid"))
        assert value.get_configuration() is refreshed
        assert client.get_boolean_value("test-flag", False, context) is True
        exposure.return_value.enqueue.assert_called_once()
        changed = replace(original, rules=replace(original.rules, _identity="different-semantic-rules"))
        value.set_configuration(changed)
        assert client.get_boolean_value("test-flag", False, context) is True
        assert exposure.return_value.enqueue.call_count == 2
        value.set_configuration(original)
        assert client.get_boolean_value("test-flag", False, context) is True
        assert exposure.return_value.enqueue.call_count == 3
    finally:
        api.shutdown()
        tracking.shutdown()


@pytest.mark.subprocess()
def test_fork_during_tracking_start_cannot_reuse_partial_writers():
    import os
    import select
    from unittest.mock import patch

    from ddtrace.openfeature import create_datadog_tracking_hooks

    with patch("ddtrace.internal.openfeature._tracking._OwnedExposureWriter") as factory:
        tracking = create_datadog_tracking_hooks(evaluation_logging=False)

        def fork_on_start():
            read_fd, write_fd = os.pipe()
            child = os.fork()
            if child == 0:
                os.close(read_fd)
                factory.return_value.start.side_effect = None
                try:
                    try:
                        tracking.initialize()
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError("Partially initialized group was reused")
                    tracking.shutdown()
                    factory.return_value.stop.assert_not_called()
                    os.write(write_fd, b"ok")
                finally:
                    os._exit(0)
            os.close(write_fd)
            try:
                readable, _, _ = select.select([read_fd], [], [], 3.0)
                assert readable, "Child startup blocked"
                assert os.read(read_fd, 16) == b"ok"
            finally:
                os.close(read_fd)
                if os.waitpid(child, os.WNOHANG)[0] == 0:
                    os.kill(child, 9)
                    os.waitpid(child, 0)

        factory.return_value.start.side_effect = fork_on_start
        tracking.initialize()
        tracking.shutdown()
