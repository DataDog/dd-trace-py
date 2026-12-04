"""LLM Observability writers around a MicroVM snapshot: no send while paused, and a clone drops older events."""

import pytest


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_paused_writer_does_not_flush_on_its_timer_or_at_shutdown():
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.llmobs._writer import LLMObsSpanWriter

    sent = []
    writer = LLMObsSpanWriter(interval=3600, timeout=1, is_agentless=False)
    writer._flush_batch = lambda events, target=None: sent.append(list(events))

    writer._enqueue({"name": "before"}, 10)
    writer.periodic()
    assert sent == [[{"name": "before"}]], "an unpaused writer flushes"

    sent.clear()
    writer._enqueue({"name": "buffered_before_ready"}, 10)
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()

    writer.periodic()
    writer.on_shutdown()
    assert sent == [], "a flush while paused sends what the snapshot would carry"


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_clone_does_not_resend_events_buffered_before_the_snapshot():
    from ddtrace.internal import runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.llmobs._writer import LLMObsSpanWriter
    from ddtrace.llmobs._writer import _TenantBuffer

    sent = []
    writer = LLMObsSpanWriter(interval=3600, timeout=1, is_agentless=False)
    writer._flush_batch = lambda events, target=None: sent.append(list(events))
    writer.start()
    try:
        writer._enqueue({"name": "pre_snapshot"}, 10)
        # A routed batch for another org is pre-snapshot data too.
        routed = _TenantBuffer(target=None)
        routed.events.append({"name": "pre_snapshot_routed"})
        writer._tenant_buffers["tenant"] = routed

        lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
        runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
        assert not lifecycle.sends_paused()

        writer.periodic()
        assert sent == [], "the clone sent events captured before the snapshot"

        writer._enqueue({"name": "post_run"}, 10)
        writer.periodic()
        assert sent == [[{"name": "post_run"}]], "the clone's own events are sent"
    finally:
        writer.stop()


@pytest.mark.subprocess()
def test_a_writer_outside_a_microvm_keeps_its_buffer_across_an_identity_refresh():
    from ddtrace.internal import runtime
    from ddtrace.llmobs._writer import LLMObsSpanWriter

    sent = []
    writer = LLMObsSpanWriter(interval=3600, timeout=1, is_agentless=False)
    writer._flush_batch = lambda events, target=None: sent.append(list(events))
    writer.start()
    try:
        writer._enqueue({"name": "buffered"}, 10)
        runtime.refresh_identity()
        writer.periodic()
        assert sent == [[{"name": "buffered"}]], "only a MicroVM drops the buffer on a refresh"
    finally:
        writer.stop()


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_child_forked_while_paused_does_not_resend_its_parents_events():
    import os

    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.llmobs._writer import LLMObsSpanWriter

    writer = LLMObsSpanWriter(interval=3600, timeout=1, is_agentless=False)
    writer.start()
    try:
        writer._enqueue({"name": "parent_event"}, 10)
        lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)

        reader, pipe = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.write(pipe, b"empty" if not writer._buffer else b"inherited")
            finally:
                os._exit(0)
        os.close(pipe)
        with os.fdopen(reader, "rb") as stream:
            report = stream.read()
        os.waitpid(pid, 0)
        assert report == b"empty", "the child would send the parent's event a second time"
        assert writer._buffer == [{"name": "parent_event"}], "the parent keeps its own events"
    finally:
        writer.stop()


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_stopped_writer_no_longer_reacts_to_a_refresh_or_a_fork():
    from ddtrace.internal import forksafe
    from ddtrace.internal import runtime
    from ddtrace.internal._runtime_id import _ON_RUNTIME_IDENTITY_REFRESH
    from ddtrace.llmobs._writer import LLMObsSpanWriter

    writer = LLMObsSpanWriter(interval=3600, timeout=1, is_agentless=False)
    writer.start()
    assert writer._discard_buffered_events in _ON_RUNTIME_IDENTITY_REFRESH
    assert writer._discard_inherited_events in forksafe._registry
    writer.stop()
    assert writer._discard_buffered_events not in _ON_RUNTIME_IDENTITY_REFRESH
    assert writer._discard_inherited_events not in forksafe._registry
    # The thread flushes once more as it exits, which would empty the buffer under the assertion below.
    writer.join()

    writer._enqueue({"name": "kept"}, 10)
    runtime.refresh_identity()
    assert writer._buffer == [{"name": "kept"}], "a stopped writer was still cleared by the refresh"


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_the_evaluation_metric_writer_is_gated_and_cleared_like_the_span_writer():
    from ddtrace.internal import runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.llmobs._writer import LLMObsEvalMetricWriter
    from ddtrace.llmobs._writer import _TenantBuffer

    sent = []
    writer = LLMObsEvalMetricWriter(interval=3600, timeout=1, is_agentless=False)
    writer._flush_batch = lambda events, target=None: sent.append(list(events))
    writer.start()
    try:
        writer._enqueue({"label": "pre_snapshot"}, 10)
        routed = _TenantBuffer(target=None)
        routed.events.append({"label": "pre_snapshot_routed"})
        writer._tenant_buffers["tenant"] = routed

        lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
        writer.periodic()
        assert sent == [], "a paused evaluation writer flushed, including its routed buffer"
        assert writer._buffer and routed.events, "pausing must not drop anything: the snapshot just must not send it"

        runtime.maybe_refresh_identity(MICROVM_RUN_HOOK_METHOD, MICROVM_RUN_HOOK_PATH)
        writer.periodic()
        assert sent == [], "the clone sent evaluations recorded before the snapshot"
    finally:
        writer.stop()


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_child_forked_while_paused_drops_routed_events_too():
    import os

    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.llmobs._writer import LLMObsSpanWriter
    from ddtrace.llmobs._writer import _TenantBuffer

    writer = LLMObsSpanWriter(interval=3600, timeout=1, is_agentless=False)
    writer.start()
    try:
        routed = _TenantBuffer(target=None)
        routed.events.append({"name": "parent_routed"})
        writer._tenant_buffers["tenant"] = routed
        lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)

        reader, pipe = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                left = sum(len(b.events) for b in writer._tenant_buffers.values())
                os.write(pipe, b"empty" if left == 0 else b"inherited")
            finally:
                os._exit(0)
        os.close(pipe)
        with os.fdopen(reader, "rb") as stream:
            report = stream.read()
        os.waitpid(pid, 0)
        assert report == b"empty", "the child would send the parent's routed events a second time"
        assert routed.events == [{"name": "parent_routed"}], "the parent keeps its own routed events"
    finally:
        writer.stop()
