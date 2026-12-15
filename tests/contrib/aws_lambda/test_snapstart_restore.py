"""Behavior of ddtrace in processes restored from one AWS Lambda SnapStart snapshot.

Each test starts ddtrace with ddtrace.auto, as a SnapStart function would before its snapshot,
then restores several copies of the process with tests.snapstart.restore_copies() and compares
what the copies observe. See that module for how the copies differ from real restores.
"""

import os

import pytest

from tests.snapstart import SUPPORTED
from tests.snapstart import UNSUPPORTED_REASON


pytestmark = pytest.mark.skipif(not SUPPORTED, reason=UNSUPPORTED_REASON)

SNAPSTART_ENV = {
    "AWS_LAMBDA_INITIALIZATION_TYPE": "snap-start",
    "AWS_LAMBDA_MICROVM_IMAGE_ARN": None,
    # Set, as in a real function, so ddtrace takes its Lambda code paths. Without the Datadog
    # Lambda extension, ddtrace in Lambda writes traces to logs unless an agent address is set.
    # The test runner sets DD_TRACE_AGENT_URL, which takes precedence over DD_AGENT_HOST. A
    # DD_AGENT_HOST from the environment is kept, and localhost covers runs that set no agent
    # address.
    "AWS_LAMBDA_FUNCTION_NAME": "snapstart-restore",
    "DD_AGENT_HOST": os.environ.get("DD_AGENT_HOST") or "localhost",
    #
    # A runtime identity refresh stops the native telemetry worker, which waits for the worker's
    # thread. That thread does not exist in a copy, so the refresh would hang. Telemetry's
    # behavior after a restore is therefore not covered here.
    "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
}


@pytest.mark.subprocess(env=SNAPSTART_ENV, err=None)
def test_snapstart_restores_do_not_share_trace_or_span_ids():
    """Spans created in different restored environments must not share trace or span IDs.

    Shared IDs merge unrelated invocations into one trace. Regression test for #21050.
    """
    from tests.snapstart import install_snapshot_restore_py
    from tests.snapstart import restore_copies

    # The Lambda runtime provides snapshot_restore_py before application code runs, so the
    # stand-in goes in before ddtrace starts and can register its after-restore hooks.
    install_snapshot_restore_py()

    import ddtrace.auto  # noqa: F401

    # isort: split
    from ddtrace import tracer
    from ddtrace.bootstrap import sitecustomize

    # ddtrace.auto logs startup errors instead of raising them, and stderr is not checked here.
    assert sitecustomize.loaded, "ddtrace.auto failed to start; see stderr"

    # Draw IDs before the snapshot, so the RNG state the copies inherit is initialized.
    with tracer.trace("init"):
        pass

    def handle_invocation():
        with tracer.trace("handler") as root:
            with tracer.trace("child") as child:
                pass
        return [root.trace_id, root.span_id, child.span_id]

    copies = restore_copies(3, handle_invocation)

    trace_ids = [trace_id for trace_id, _, _ in copies]
    span_ids = [span_id for _, root_id, child_id in copies for span_id in (root_id, child_id)]
    assert len(set(trace_ids)) == len(trace_ids), copies
    assert len(set(span_ids)) == len(span_ids), copies


@pytest.mark.subprocess(env=SNAPSTART_ENV, err=None)
def test_snapstart_restores_get_their_own_runtime_id():
    """Each restored environment must report its own runtime ID, not the snapshot's.

    A shared runtime ID merges the runtime metrics and telemetry of every environment restored
    from the same snapshot.
    """
    from tests.snapstart import install_snapshot_restore_py
    from tests.snapstart import restore_copies

    # The Lambda runtime provides snapshot_restore_py before application code runs, so the
    # stand-in goes in before ddtrace starts and can register its after-restore hooks.
    install_snapshot_restore_py()

    import ddtrace.auto  # noqa: F401

    # isort: split
    from ddtrace import tracer
    from ddtrace.bootstrap import sitecustomize
    import ddtrace.internal.runtime as runtime

    # ddtrace.auto logs startup errors instead of raising them, and stderr is not checked here.
    assert sitecustomize.loaded, "ddtrace.auto failed to start; see stderr"

    with tracer.trace("init"):
        pass
    snapshot_runtime_id = runtime.get_runtime_id()
    # The test runner may already have propagated a parent runtime ID to this process.
    snapshot_parent_runtime_id = runtime.get_parent_runtime_id()
    # Holding a reference keeps the object alive in every copy, so a new writer cannot reuse it.
    snapshot_writer = tracer._span_aggregator.writer

    def handle_invocation():
        with tracer.trace("handler") as span:
            pass
        return {
            "runtime_id": runtime.get_runtime_id(),
            "parent_runtime_id": runtime.get_parent_runtime_id(),
            "span_runtime_id": span.get_tag("runtime-id"),
            "writer_replaced": tracer._span_aggregator.writer is not snapshot_writer,
        }

    copies = restore_copies(3, handle_invocation)

    for copy in copies:
        # Under SnapStart a span's runtime-id tag is read from get_runtime_id(), so this holds even
        # if the tracer ignores the refresh.
        assert copy["span_runtime_id"] == copy["runtime_id"], copy
        # The tracer's own refresh replaces the trace writer, whose exporter reports the runtime ID
        # it was built with, so the snapshot's writer would keep reporting the snapshot's ID.
        assert copy["writer_replaced"], copy
        # A restore is not a fork, so the snapshot's runtime ID is not recorded as a parent.
        assert copy["parent_runtime_id"] == snapshot_parent_runtime_id, copy

    runtime_ids = [copy["runtime_id"] for copy in copies]
    assert snapshot_runtime_id not in runtime_ids, copies
    assert len(set(runtime_ids)) == len(runtime_ids), copies


# The tests below check tests.snapstart itself, so a broken harness cannot make the tests above
# pass or hide what they check.


@pytest.mark.subprocess(err=None)
def test_harness_runs_after_restore_hooks_in_every_copy():
    """Every copy runs each registered after-restore hook, with its arguments, before the callback."""
    from tests.snapstart import install_snapshot_restore_py
    from tests.snapstart import restore_copies

    install_snapshot_restore_py()

    from snapshot_restore_py import register_after_restore

    calls = []

    def hook(*args, **kwargs):
        calls.append([list(args), kwargs])

    register_after_restore(hook, 1, key="value")

    # A copy of the list, so the result shows what the callback saw rather than what hooks
    # appended after it returned.
    copies = restore_copies(3, lambda: list(calls))

    assert copies == [[[[1], {"key": "value"}]]] * 3, copies
    # Hooks run only in the copies.
    assert calls == []


@pytest.mark.subprocess(err=None)
def test_harness_reports_a_failing_hook():
    """A hook that raises fails restore_copies with a message naming the hook."""
    from tests.snapstart import install_snapshot_restore_py
    from tests.snapstart import restore_copies

    install_snapshot_restore_py()

    from snapshot_restore_py import register_after_restore

    def hook():
        raise RuntimeError("hook failed")

    register_after_restore(hook)

    try:
        restore_copies(1, lambda: None)
    except AssertionError as e:
        assert "an after-restore hook failed" in str(e), e
    else:
        raise AssertionError("expected the failing hook to be reported")


@pytest.mark.subprocess(err=None)
def test_harness_reports_hooks_over_budget():
    """Hooks slower than the budget fail restore_copies, as Lambda fails a restore that times out."""
    import time

    from tests.snapstart import install_snapshot_restore_py
    from tests.snapstart import restore_copies

    install_snapshot_restore_py()

    from snapshot_restore_py import register_after_restore

    register_after_restore(time.sleep, 0.5)

    try:
        restore_copies(1, lambda: None, hook_budget=0.1)
    except AssertionError as e:
        assert "the after-restore hooks were too slow" in str(e), e
    else:
        raise AssertionError("expected the slow hooks to be reported")


@pytest.mark.subprocess(err=None)
def test_harness_reports_a_failing_callback():
    """A callback that raises fails restore_copies with a message naming the callback."""
    from tests.snapstart import restore_copies

    def callback():
        raise RuntimeError("callback failed")

    try:
        restore_copies(1, callback)
    except AssertionError as e:
        assert "the callback failed" in str(e), e
    else:
        raise AssertionError("expected the failing callback to be reported")


@pytest.mark.subprocess(err=None)
def test_harness_kills_a_hung_copy():
    """A copy still running at the deadline is reported and killed, leaving no child process."""
    import os
    import time

    from tests.snapstart import restore_copies

    try:
        restore_copies(3, lambda: time.sleep(3600), timeout=2)
    except AssertionError as e:
        assert "did not finish before the deadline" in str(e), e
    else:
        raise AssertionError("expected the hung copy to be reported")

    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        pass
    else:
        raise AssertionError("a restored copy is still a child of this process")
