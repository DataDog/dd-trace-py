"""LLMObs.dropped_events(): how many events this process dropped instead of sending them, by event type and
reason, counted where ddtrace reports each drop to its own telemetry.
"""

from collections import deque
import sys
import threading
from unittest import mock

import pytest

from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.utils.http import Response
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs import _telemetry as telemetry
from ddtrace.llmobs._writer import LLMObsEvalMetricWriter
from ddtrace.llmobs._writer import LLMObsSpanWriter
from tests.llmobs._utils import _completion_event
from tests.utils import override_global_config


@pytest.fixture(autouse=True)
def _count_from_zero():
    telemetry._reset_dropped_events()
    yield
    telemetry._reset_dropped_events()


def test_a_process_that_dropped_nothing_reports_nothing():
    assert LLMObs.dropped_events() == {}


def test_every_drop_is_counted_by_event_type_and_reason():
    for reason in ("buffer_full", "encoding_error", "http_error", "connection_error"):
        telemetry.record_dropped_payload(2, event_type="span", error=reason)
    telemetry.record_dropped_payload(3, event_type="evaluation_metric", error="http_error")
    telemetry.record_dropped_payload(1, event_type="span", error="http_error")
    assert LLMObs.dropped_events() == {
        "span": {"buffer_full": 2, "encoding_error": 2, "http_error": 3, "connection_error": 2},
        "evaluation_metric": {"http_error": 3},
    }


def test_a_counted_drop_is_still_reported_to_telemetry():
    with mock.patch.object(telemetry.telemetry_writer, "add_count_metric") as add_count_metric:
        telemetry.record_dropped_payload(2, event_type="evaluation_metric", error="http_error")
    add_count_metric.assert_called_once_with(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=telemetry.LLMObsTelemetryMetrics.DROPPED_EVAL_EVENTS,
        value=2,
        tags=(("error", "http_error"),),
    )
    assert LLMObs.dropped_events() == {"evaluation_metric": {"http_error": 2}}


@pytest.mark.usefixtures("mock_writer_logs")
def test_the_span_writer_counts_the_events_its_full_buffer_drops():
    writer = LLMObsSpanWriter(1, 1, is_agentless=False)
    for _ in range(writer.BUFFER_LIMIT + 3):
        writer.enqueue({})
    assert LLMObs.dropped_events() == {"span": {"buffer_full": 3}}


@pytest.mark.usefixtures("mock_writer_logs")
def test_the_eval_metric_writer_counts_the_events_its_full_buffer_drops():
    writer = LLMObsEvalMetricWriter(1, 1, is_agentless=False)
    for _ in range(writer.BUFFER_LIMIT + 2):
        writer.enqueue({})
    assert LLMObs.dropped_events() == {"evaluation_metric": {"buffer_full": 2}}


@pytest.mark.parametrize(
    "send_payload, reason",
    [
        (dict(return_value=Response(status=403)), "http_error"),
        (dict(side_effect=OSError("connection failed")), "connection_error"),
    ],
)
@pytest.mark.usefixtures("mock_writer_logs")
def test_the_span_writer_counts_the_events_the_intake_did_not_take(send_payload, reason):
    # The writer binds its retrying send when it is built, so patch the send first.
    with mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload", **send_payload) as send:
        writer = LLMObsSpanWriter(0, 1, is_agentless=True, _site="datad0g.com", _api_key="<not-a-real-api-key>")
        writer.enqueue(_completion_event())
        writer.enqueue(_completion_event())
        writer.periodic()
    send.assert_called()
    assert LLMObs.dropped_events() == {"span": {reason: 2}}


@pytest.mark.usefixtures("mock_writer_logs")
def test_the_agentless_span_writer_counts_the_events_it_discards_without_an_api_key():
    with override_global_config(dict(_dd_api_key="")):
        writer = LLMObsSpanWriter(0, 1, is_agentless=True, _site="datad0g.com", _api_key="")
        writer.enqueue(_completion_event())
        writer.enqueue(_completion_event())
        writer.periodic()
    assert LLMObs.dropped_events() == {"span": {"missing_api_key": 2}}


def test_drops_from_threads_at_once_are_all_counted_while_they_are_read():
    threads, drops = 8, 5000
    stop = threading.Event()
    read = {"last": 0, "went_down": False, "error": None}

    def read_until_stopped():
        while not stop.is_set():
            try:
                now = LLMObs.dropped_events().get("span", {}).get("buffer_full", 0)
            except Exception as e:
                read["error"] = e
                return
            read["went_down"] |= now < read["last"]
            read["last"] = now

    def drop():
        for _ in range(drops):
            telemetry.record_dropped_payload(1, event_type="span", error="buffer_full")

    # Switch threads as often as possible, so that updates and reads interleave.
    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        reader = threading.Thread(target=read_until_stopped)
        reader.start()
        droppers = [threading.Thread(target=drop) for _ in range(threads)]
        for dropper in droppers:
            dropper.start()
        for dropper in droppers:
            dropper.join()
        stop.set()
        reader.join()
    finally:
        sys.setswitchinterval(switch_interval)

    assert read["error"] is None
    assert not read["went_down"]
    assert LLMObs.dropped_events() == {"span": {"buffer_full": threads * drops}}
    tables, _ = telemetry._dropped_counts
    assert len(tables) <= threads
    # What a forked child switches to was never written to.
    assert telemetry._next_dropped_counts == ([], deque())


def test_threads_that_come_and_go_reuse_the_count_tables():
    for _ in range(200):
        thread = threading.Thread(target=telemetry.record_dropped_payload, args=(1, "span", "http_error"))
        thread.start()
        thread.join()
    assert LLMObs.dropped_events() == {"span": {"http_error": 200}}
    tables, _ = telemetry._dropped_counts
    assert len(tables) == 1


def test_a_drop_recorded_in_the_middle_of_another_on_the_same_thread_is_counted():
    # A GC callback can drop events while this thread is adding to a count. Here the addition does it.
    class AddsADropOnTheWay(int):
        def __radd__(self, other):
            telemetry.record_dropped_payload(1, event_type="span", error="encoding_error")
            return int(other) + int(self)

    telemetry.record_dropped_payload(2, event_type="span", error="encoding_error")
    telemetry.record_dropped_payload(AddsADropOnTheWay(3), event_type="span", error="encoding_error")
    assert LLMObs.dropped_events() == {"span": {"encoding_error": 6}}


@pytest.mark.subprocess()
def test_a_forked_child_counts_only_its_own_drops():
    from collections import Counter
    import os
    import threading
    import warnings

    from ddtrace.llmobs import LLMObs
    from ddtrace.llmobs import _telemetry as telemetry

    # Python 3.12+ warns on every fork of a process that has threads, which this test does on purpose.
    warnings.filterwarnings("ignore", message=".*use of fork\\(\\) may lead to deadlocks", category=DeprecationWarning)

    telemetry.record_dropped_payload(2, event_type="span", error="http_error")

    def child_status():
        # The parent's drops are not the child's.
        starts_from_zero = LLMObs.dropped_events() == {}
        telemetry.record_dropped_payload(1, event_type="span", error="buffer_full")
        counts_its_own = LLMObs.dropped_events() == {"span": {"buffer_full": 1}}
        return 0 if starts_from_zero and counts_its_own else 1

    statuses = []

    def fork_a_few_times():
        for _ in range(3):
            pid = os.fork()
            if pid == 0:
                status = 1
                try:
                    status = child_status()
                finally:
                    os._exit(status)
            statuses.append(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))

    # Another thread keeps dropping events, so some forks happen in the middle of an update. The test body
    # runs at module level in the subprocess, so the dropper counts in a Counter, not a nonlocal.
    dropped = Counter()
    stop = threading.Event()

    def drop_until_stopped():
        while not stop.is_set():
            telemetry.record_dropped_payload(1, event_type="span", error="connection_error")
            dropped["connection_error"] += 1

    dropper = threading.Thread(target=drop_until_stopped)
    dropper.start()
    # Fork from the main thread and from other threads.
    forkers = [threading.Thread(target=fork_a_few_times) for _ in range(2)]
    for forker in forkers:
        forker.start()
    fork_a_few_times()
    for forker in forkers:
        forker.join()
    stop.set()
    dropper.join()

    assert statuses == [0] * 9, statuses
    assert LLMObs.dropped_events() == {"span": {"http_error": 2, "connection_error": dropped["connection_error"]}}


@pytest.mark.subprocess()
def test_a_drop_recorded_while_a_forked_child_makes_its_next_counts_is_counted_in_the_child():
    from collections import deque
    import os
    import warnings

    from ddtrace.llmobs import LLMObs
    from ddtrace.llmobs import _telemetry as telemetry

    warnings.filterwarnings("ignore", message=".*use of fork\\(\\) may lead to deadlocks", category=DeprecationWarning)

    # The parent's drop leaves a table that is not in use, which the child must not add to.
    telemetry.record_dropped_payload(2, event_type="span", error="http_error")
    parent = os.getpid()

    def deque_that_drops_in_a_child(*args):
        # A GC callback can drop events while the child's fork hook allocates.
        if os.getpid() != parent:
            telemetry.record_dropped_payload(1, event_type="span", error="buffer_full")
        return deque(*args)

    telemetry.deque = deque_that_drops_in_a_child
    pid = os.fork()
    if pid == 0:
        os._exit(0 if LLMObs.dropped_events() == {"span": {"buffer_full": 1}} else 1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    assert LLMObs.dropped_events() == {"span": {"http_error": 2}}


@pytest.mark.subprocess(err=lambda err: "MemoryError" in err)
def test_a_child_forked_while_memory_is_short_starts_from_zero():
    import os
    import warnings

    from ddtrace.llmobs import LLMObs
    from ddtrace.llmobs import _telemetry as telemetry

    warnings.filterwarnings("ignore", message=".*use of fork\\(\\) may lead to deadlocks", category=DeprecationWarning)

    telemetry.record_dropped_payload(2, event_type="span", error="http_error")
    parent = os.getpid()
    new_dropped_counts = telemetry._new_dropped_counts
    failures = []

    def new_dropped_counts_failing_in_a_child():
        # The fork hook logs the MemoryError, and the child goes on.
        if os.getpid() != parent:
            failures.append(os.getpid())
            raise MemoryError()
        return new_dropped_counts()

    telemetry._new_dropped_counts = new_dropped_counts_failing_in_a_child

    def child_status():
        telemetry.record_dropped_payload(1, event_type="span", error="buffer_full")
        if LLMObs.dropped_events() != {"span": {"buffer_full": 1}}:
            return 1
        # The grandchild's fork hook fails too, and its counts must still not be the child's.
        pid = os.fork()
        if pid == 0:
            os._exit(0 if len(failures) == 2 and LLMObs.dropped_events() == {} else 1)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            status = child_status()
        finally:
            os._exit(status)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    assert LLMObs.dropped_events() == {"span": {"http_error": 2}}
