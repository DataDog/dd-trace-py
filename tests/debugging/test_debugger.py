from collections import Counter
from decimal import Decimal
import json
import os.path
from pathlib import Path
import sys
import tempfile
from threading import Thread
import time
from types import SimpleNamespace
from unittest import mock

from mock.mock import call
import pytest

import ddtrace
from ddtrace.constants import _ORIGIN_KEY
from ddtrace.debugging._budget import BudgetSpec
from ddtrace.debugging._budget import BudgetUnit
from ddtrace.debugging._debugger import DebuggerWrappingContext
from ddtrace.debugging._debugger import _report_status
from ddtrace.debugging._probe.model import DDExpression
from ddtrace.debugging._probe.model import LiteralTemplateSegment
from ddtrace.debugging._probe.model import MetricProbeKind
from ddtrace.debugging._probe.model import ProbeEvalTiming
from ddtrace.debugging._probe.model import SpanDecoration
from ddtrace.debugging._probe.model import SpanDecorationTag
from ddtrace.debugging._probe.model import SpanDecorationTargetSpan
from ddtrace.debugging._probe.registry import _get_probe_location
from ddtrace.debugging._redaction import REDACTED_PLACEHOLDER as REDACTED
from ddtrace.debugging._redaction import dd_compile_redacted as dd_compile
from ddtrace.debugging._sampling import DebuggerSampler
from ddtrace.debugging._sampling import TraceContext
from ddtrace.debugging._signal.model import SignalState
from ddtrace.debugging._signal.snapshot import _EMPTY_CAPTURED_CONTEXT
from ddtrace.debugging._signal.tracing import SPAN_NAME
from ddtrace.debugging._signal.utils import redacted_value
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.internal.utils.inspection import linenos
from tests.debugging.mocking import debugger
from tests.debugging.utils import compile_capture_expressions
from tests.debugging.utils import compile_template
from tests.debugging.utils import create_capture_expressions_function_probe
from tests.debugging.utils import create_capture_expressions_line_probe
from tests.debugging.utils import create_log_function_probe
from tests.debugging.utils import create_log_line_probe
from tests.debugging.utils import create_metric_function_probe
from tests.debugging.utils import create_metric_line_probe
from tests.debugging.utils import create_snapshot_function_probe
from tests.debugging.utils import create_snapshot_line_probe
from tests.debugging.utils import create_span_decoration_function_probe
from tests.debugging.utils import create_span_function_probe
from tests.debugging.utils import ddexpr
from tests.debugging.utils import ddstrtempl
from tests.internal.remoteconfig import rcm_endpoint
from tests.utils import TracerTestCase
from tests.utils import call_program


def good_probe():
    # DEV: We build this on demand to ensure that rate limiting gets reset.
    return create_snapshot_line_probe(
        probe_id="probe-instance-method",
        source_file="tests/submod/stuff.py",
        line=36,
    )


def simple_debugger_test(probe, func):
    with debugger() as d:
        probe_id = probe.probe_id

        d.add_probes(probe)

        # Check that we can still hash the code object
        assert hash(func.__code__)

        try:
            func()
        except Exception:
            pass

        snapshots = d.uploader.wait_for_payloads()
        assert all(s["debugger"]["snapshot"]["probe"]["id"] == probe_id for s in snapshots)

        return snapshots


def test_debugger_line_probe_on_instance_method(stuff):
    snapshots = simple_debugger_test(
        create_snapshot_line_probe(
            probe_id="probe-instance-method",
            source_file="tests/submod/stuff.py",
            line=36,
            condition=None,
        ),
        stuff.Stuff().instancestuff,
    )

    (snapshot,) = snapshots
    captures = snapshot["debugger"]["snapshot"]["captures"]["lines"]["36"]
    assert set(captures["arguments"].keys()) == {"self", "bar"}
    assert captures["locals"] == {}
    assert snapshot["debugger"]["snapshot"]["duration"] is None


def test_debugger_line_probe_on_method_declaration(stuff):
    snapshots = simple_debugger_test(
        create_snapshot_line_probe(
            probe_id="probe-method-declaration",
            source_file="tests/submod/stuff.py",
            line=35,
            condition=None,
        ),
        stuff.Stuff().instancestuff,
    )

    (snapshot,) = snapshots
    captures = snapshot["debugger"]["snapshot"]["captures"]["lines"]["35"]
    assert set(captures["arguments"].keys()) == {"self", "bar"}
    assert captures["locals"] == {}


def test_debugger_coordinated_sampling_caps_loop_probe_per_trace(stuff):
    # A probe inside a high-iteration loop must not consume unbounded volume,
    # and must not starve the probe on the enclosing function. Each call runs in
    # its own trace, and each probe emits at most once per trace, so the first
    # iteration fires and the rest of that trace's iterations are capped.
    # Keep the global budget out of the way: the per-probe cap is what is under
    # test here, not the ingestion ceiling, and so are the probes' own rates,
    # which hold back whichever probe admits each trace.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=float("inf")) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="function-probe",
                module="tests.submod.stuff",
                func_qname="durationstuff",
                rate=float("inf"),
            ),
            create_snapshot_line_probe(
                probe_id="loop-probe",
                source_file="tests/submod/stuff.py",
                line=134,  # the loop body of durationstuff
                rate=float("inf"),
            ),
        )

        n_calls = 3
        for _ in range(n_calls):
            with ddtrace.tracer.trace("job"):
                stuff.durationstuff(10_000_000)  # 10ms of looping

        counts = Counter(s.probe.probe_id for s in d.test_queue)

        # The loop runs many thousands of iterations per call, but the probe is
        # capped at one snapshot per trace.
        assert counts["loop-probe"] == n_calls, counts
        # The function probe has its own headroom and is never in contention.
        assert counts["function-probe"] == n_calls, counts


def test_debugger_error_report_does_not_consume_sampling_budget(stuff):
    # A snapshot sent purely to report an evaluation error captures no values, so
    # it is cheap and must not be charged against the budget. With room for
    # exactly one snapshot, a later firing must still be able to emit.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="broken-condition-probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                condition=DDExpression(dsl="nosuchvar", callable=dd_compile({"ref": "nosuchvar"})),
            ),
            create_snapshot_function_probe(
                probe_id="capturing-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
            ),
        )

        stuff.Stuff().instancestuff(1)  # reports the error, captures nothing
        stuff.modulestuff(42)  # a later call, with the budget still intact

        emitted = Counter(s.probe.probe_id for s in d.test_queue)
        assert emitted["broken-condition-probe"] == 1, emitted
        assert emitted["capturing-probe"] == 1, emitted


def test_debugger_coordinated_sampling_shares_one_decision_across_a_trace(stuff):
    # The property the whole mechanism exists for: probes in the same trace agree.
    # With room for a single snapshot, a sampler deciding per probe would let the
    # first emit and then drop the second. Coordinated, the decision is taken once
    # for the trace and the chain arrives whole.
    #
    # Contrast with test_debugger_captured_snapshot_consumes_sampling_budget, which
    # is the same two probes and the same budget with no trace running, and which
    # therefore emits only the first.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="first-probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
            ),
            create_snapshot_function_probe(
                probe_id="second-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
            ),
        )

        with ddtrace.tracer.trace("chain"):
            stuff.Stuff().instancestuff(1)
            stuff.modulestuff(42)

        emitted = Counter(s.probe.probe_id for s in d.test_queue)
        assert emitted["first-probe"] == 1, emitted
        assert emitted["second-probe"] == 1, emitted


def test_debugger_coordinated_sampling_caps_per_trace(stuff):
    # The cap is scoped to the trace, not to the span the probe fired in, so the
    # same probe emits once per trace however many spans it fires in. Its own
    # rate is out of the way, as it admits both traces.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=float("inf")) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                rate=float("inf"),
            ),
        )

        instance = stuff.Stuff()

        with ddtrace.tracer.trace("one-span"):
            instance.instancestuff(1)
            instance.instancestuff(2)

        assert Counter(s.probe.probe_id for s in d.test_queue)["probe"] == 1

        with ddtrace.tracer.trace("parent"):
            with ddtrace.tracer.trace("child-1"):
                instance.instancestuff(3)
            with ddtrace.tracer.trace("child-2"):
                instance.instancestuff(4)

        # One from each trace.
        assert Counter(s.probe.probe_id for s in d.test_queue)["probe"] == 2


def test_debugger_coordinated_sampling_drops_a_whole_chain(stuff):
    # The other half of the property: when the trace resolves to DROP, every probe
    # in it drops. Budget that turns up after the decision has been taken must not
    # let a later probe through, or the chain would arrive in pieces -- which is
    # exactly the failure this mechanism exists to prevent.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="first-probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
            ),
            create_snapshot_function_probe(
                probe_id="second-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
            ),
        )

        with ddtrace.tracer.trace("chain"):
            DebuggerSampler._limiter.budget = 0.0  # nothing to spend when the decision is taken
            stuff.Stuff().instancestuff(1)
            DebuggerSampler._limiter.budget = 100.0  # budget turns up, too late to matter
            stuff.modulestuff(42)

        assert Counter(s.probe.probe_id for s in d.test_queue) == Counter(), d.test_queue


def test_debugger_coordinated_sampling_parent_rate_drops_the_chain(stuff):
    # The first probe to capture in a trace is held to its own rate, so that it
    # cannot take the whole global budget across many requests. Once over it,
    # the trace is dropped whole: the probe after it skips the trace too, even
    # with headroom of its own, rather than sending the chain without its head.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=float("inf")) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="parent-probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                rate=0.0,  # a single token that is never replenished
            ),
            create_snapshot_function_probe(
                probe_id="child-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
                rate=float("inf"),
            ),
        )

        for i in range(10):
            with ddtrace.tracer.trace("request"):
                stuff.Stuff().instancestuff(i)
                stuff.modulestuff(i)

        assert Counter(s.probe.probe_id for s in d.test_queue) == Counter({"parent-probe": 1, "child-probe": 1}), (
            d.test_queue
        )


def test_debugger_starts_and_stops_the_sampler():
    with debugger(global_rate_limit=42.0):
        assert DebuggerSampler._limiter is not None
        assert DebuggerSampler._limiter.limit_rate == 42.0

    assert DebuggerSampler._limiter is None


def test_debugger_inactive_session_probe_does_not_decide_for_the_trace(stuff):
    # A probe whose session is not active is turned away by the signal before it
    # reaches the sampler, so it must not stamp a decision on the trace, even
    # with the budget spent.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="session-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
                tags={"session_id": "inactive-session"},
            ),
        )

        limiter = DebuggerSampler._limiter
        with ddtrace.tracer.trace("chain") as span:
            limiter.budget, limiter.last_time = 0.0, time.monotonic()
            stuff.modulestuff(42)

            assert not TraceContext(span).decided

        assert d.test_queue == []


def test_debugger_exit_probe_is_gated_on_exit(stuff):
    # A probe evaluated on exit captures nothing on entry, so it must not be
    # turned away on entry: budget that turns up during the call still lets it
    # capture on exit, and the trace is not stamped as dropped on entry.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="exit-probe",
                module="tests.submod.stuff",
                func_qname="caller",
                evaluate_at=ProbeEvalTiming.EXIT,
            ),
        )

        limiter = DebuggerSampler._limiter

        def refill():
            limiter.budget = 1.0

        with ddtrace.tracer.trace("chain"):
            limiter.budget, limiter.last_time = 0.0, time.monotonic()  # nothing on entry
            stuff.caller(refill)

        assert Counter(s.probe.probe_id for s in d.test_queue) == Counter({"exit-probe": 1}), d.test_queue


def test_debugger_unsampled_probe_does_not_consume_sampling_budget(stuff):
    # A log probe that takes no snapshot is cheap, so it is not sampled and must
    # not spend the budget the snapshot probes are competing for.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_log_function_probe(
                probe_id="log-probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                **compile_template("hello"),
            ),
            create_snapshot_function_probe(
                probe_id="snapshot-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
            ),
        )

        stuff.Stuff().instancestuff(1)  # emits a log, spends nothing
        stuff.modulestuff(42)  # a later call, with the budget still intact

        emitted = Counter(s.probe.probe_id for s in d.test_queue)
        assert emitted["log-probe"] == 1, emitted
        assert emitted["snapshot-probe"] == 1, emitted


def test_debugger_captured_snapshot_consumes_sampling_budget(stuff):
    # The same shape, but the first probe captures. That spends the single
    # snapshot the budget allows, so the later call drops.
    with debugger(upload_interval_seconds=float("inf"), global_rate_limit=1.0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="first-probe",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
            ),
            create_snapshot_function_probe(
                probe_id="second-probe",
                module="tests.submod.stuff",
                func_qname="modulestuff",
            ),
        )

        stuff.Stuff().instancestuff(1)
        stuff.modulestuff(42)

        emitted = Counter(s.probe.probe_id for s in d.test_queue)
        assert emitted["first-probe"] == 1, emitted
        assert emitted["second-probe"] == 0, emitted


def test_debugger_line_probe_on_imported_module_function(stuff):
    lineno = min(linenos(stuff.modulestuff))
    snapshots = simple_debugger_test(
        create_snapshot_line_probe(
            probe_id="probe-instance-method",
            source_file="tests/submod/stuff.py",
            line=lineno,
        ),
        lambda: stuff.modulestuff(42),
    )

    (snapshot,) = snapshots
    captures = snapshot["debugger"]["snapshot"]["captures"]["lines"][str(lineno)]
    assert set(captures["arguments"].keys()) == {"snafu"}
    assert captures["locals"] == {}


@pytest.mark.parametrize(
    "probe",
    [
        (
            create_snapshot_function_probe(
                probe_id="probe-instance-method",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                rate=1000,
            )
        ),
        (
            create_snapshot_line_probe(
                probe_id="probe-instance-method",
                source_file="tests/submod/stuff.py",
                line=35,
                rate=1000,
            )
        ),
    ],
)
def test_debugger_probe_new_delete(probe, stuff):
    with debugger() as d:
        probe_id = probe.probe_id
        d.add_probes(probe)

        assert probe in d._probe_registry
        assert _get_probe_location(probe) in d.__watchdog__._instance._locations

        stuff.Stuff().instancestuff(42)

        d.remove_probes(probe)

        # Test that the probe was ejected
        assert probe not in d._probe_registry

        assert _get_probe_location(probe) not in d.__watchdog__._instance._locations

        stuff.Stuff().instancestuff(42)

        # Unload and reload the module to ensure that the injection hook
        # has actually been removed.
        # DEV: Once we do this we need to ensure that tests import this
        # module again to refresh their references to objects.
        del sys.modules["tests.submod.stuff"]

        __import__("tests.submod.stuff")
        # Make Stuff refer to the reloaded class
        stuff.Stuff = sys.modules["tests.submod.stuff"].Stuff

        stuff.Stuff().instancestuff(42)

        (snapshot,) = d.uploader.wait_for_payloads()
        assert snapshot["debugger"]["snapshot"]["probe"]["id"] == probe_id


@pytest.mark.parametrize(
    "probe",
    [
        (
            create_snapshot_function_probe(
                probe_id="probe-instance-method",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                rate=1000,
            )
        ),
        (
            create_snapshot_line_probe(
                probe_id="probe-instance-method",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=1000,
            )
        ),
    ],
)
def test_debugger_probe_survives_reload(probe, stuff):
    from importlib import reload

    with debugger() as d:
        d.add_probes(probe)

        stuff.Stuff().instancestuff(42)

        (snapshot,) = d.uploader.wait_for_payloads()
        assert snapshot["debugger"]["snapshot"]["probe"]["id"] == probe.probe_id

        OldStuff = stuff.Stuff

        reload(stuff)

        # The probe moves to the new code, so code retained from before the
        # reload is no longer instrumented.
        signals = sum(d.signal_state_counter.values())
        OldStuff().instancestuff(42)
        assert sum(d.signal_state_counter.values()) == signals

        stuff.Stuff().instancestuff(42)

        (snapshot,) = d.uploader.wait_for_payloads()
        assert snapshot["debugger"]["snapshot"]["probe"]["id"] == probe.probe_id


@pytest.mark.parametrize(
    "probe",
    [
        create_snapshot_function_probe(
            probe_id="probe-instance-method",
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
            rate=1000,
        ),
        create_snapshot_line_probe(
            probe_id="probe-instance-method",
            source_file="tests/submod/stuff.py",
            line=36,
            rate=1000,
        ),
    ],
)
def test_debugger_probe_survives_get_code(probe, stuff):
    from importlib import reload

    with debugger() as d:
        # Make sure that the module loader is chained by the watchdog
        reload(stuff)

        d.add_probes(probe)

        # Compiling the module code without executing it must not affect the
        # installed probes.
        stuff.__spec__.loader.get_code(stuff.__name__)

        stuff.Stuff().instancestuff(42)

        (snapshot,) = d.uploader.wait_for_payloads()
        assert snapshot["debugger"]["snapshot"]["probe"]["id"] == probe.probe_id


@pytest.mark.parametrize(
    "probe",
    [
        create_snapshot_function_probe(
            probe_id="probe-instance-method",
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
            rate=1000,
        ),
        create_snapshot_line_probe(
            probe_id="probe-instance-method",
            source_file="tests/submod/stuff.py",
            line=36,
            rate=1000,
        ),
    ],
)
def test_debugger_probe_survives_reimport(probe, stuff):
    from importlib import import_module

    from ddtrace.internal.utils.inspection import ModuleCodeCollector

    # Another subscriber, like symbol database uploads, keeps the collected
    # code of the new module around after the debugger has used it.
    ModuleCodeCollector.register("test")

    with debugger() as d:
        d.add_probes(probe)

        stuff.Stuff().instancestuff(42)

        (snapshot,) = d.uploader.wait_for_payloads()
        assert snapshot["debugger"]["snapshot"]["probe"]["id"] == probe.probe_id

        # Importing the module again creates a new module object for the same
        # source, which the probe must move to.
        del sys.modules["tests.submod.stuff"]
        new_stuff = import_module("tests.submod.stuff")
        assert new_stuff is not stuff

        try:
            # The probe moves to the new code, so the code of the module that
            # was replaced, and that is still referenced here, is no longer
            # instrumented.
            signals = sum(d.signal_state_counter.values())
            stuff.Stuff().instancestuff(42)
            assert sum(d.signal_state_counter.values()) == signals

            new_stuff.Stuff().instancestuff(42)

            (snapshot,) = d.uploader.wait_for_payloads()
            assert snapshot["debugger"]["snapshot"]["probe"]["id"] == probe.probe_id
        finally:
            ModuleCodeCollector._subscribers.discard("test")
            ModuleCodeCollector.release(new_stuff, "test")


def test_debugger_probe_added_during_reimport(stuff):
    # A probe that arrives from another thread (e.g. remote configuration)
    # while a module is being imported again must not be installed on the
    # module being replaced, nor leave the replacement uninstrumented.
    from importlib import import_module
    from threading import Thread

    instance_probe = create_snapshot_line_probe(
        probe_id="probe-instance-method",
        source_file="tests/submod/stuff.py",
        line=36,
        rate=float("inf"),
    )
    static_probe = create_snapshot_line_probe(
        probe_id="probe-static-method",
        source_file="tests/submod/stuff.py",
        line=29,
        rate=float("inf"),
    )

    with debugger() as d:
        d.add_probes(instance_probe)

        threads = []
        on_module_import = d._on_module_import

        def import_hook(module):
            on_module_import(module)
            if module.__name__ == "tests.submod.stuff":
                # Give the other thread the chance to register the new probe
                # while this import is still being processed.
                thread = Thread(target=d.add_probes, args=(static_probe,))
                thread.start()
                thread.join(0.2)
                threads.append(thread)

        d.__watchdog__.unregister_import_hook(on_module_import)
        d.__watchdog__.register_import_hook(import_hook)
        try:
            del sys.modules["tests.submod.stuff"]
            new_stuff = import_module("tests.submod.stuff")
        finally:
            d.__watchdog__.unregister_import_hook(import_hook)
            d.__watchdog__.register_import_hook(on_module_import)

        (thread,) = threads
        thread.join()

        new_stuff.Stuff().instancestuff(42)
        new_stuff.Stuff.staticstuff(42)

        assert {s.probe.probe_id for s in d.test_queue} == {instance_probe.probe_id, static_probe.probe_id}


def test_debugger_probe_survives_after_import_without_execution(stuff):
    # Import hooks can run for a module without it having executed any new
    # code, e.g. when a watchdog subclass collects a module and installs probes
    # on it before handing it over to its parent class. Probes installed on the
    # current code must be left alone, even on functions that can only be found
    # via the code objects collected at compile time, like property getters.
    from importlib import reload

    with debugger() as d:
        # Make sure that the module code is collected at compile time
        reload(stuff)

        probe = create_snapshot_function_probe(
            probe_id="probe-property",
            module="tests.submod.stuff",
            func_qname="Stuff.propertystuff",
            rate=float("inf"),
        )
        d.add_probes(probe)
        assert d._probe_registry[probe.probe_id].installed

        d.__watchdog__._instance.after_import(stuff)

        entry = d._probe_registry[probe.probe_id]
        assert entry.installed, entry.message

        s = stuff.Stuff()
        s.propertystuff = 42
        s.propertystuff

        assert sum(d.signal_state_counter.values()) >= 1


@pytest.mark.parametrize(
    "probe,other_probe",
    [
        (
            create_snapshot_function_probe(
                probe_id="probe-instance-method",
                module="tests.submod.stuff",
                func_qname="Stuff.instancestuff",
                rate=1000,
            ),
            create_snapshot_function_probe(
                probe_id="probe-static-method",
                module="tests.submod.stuff",
                func_qname="Stuff.staticstuff",
                rate=1000,
            ),
        ),
        (
            create_snapshot_line_probe(
                probe_id="probe-instance-method",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=1000,
            ),
            create_snapshot_line_probe(
                probe_id="probe-static-method",
                source_file="tests/submod/stuff.py",
                line=29,
                rate=1000,
            ),
        ),
    ],
)
def test_debugger_probe_not_reinstalled_on_new_probe(probe, other_probe, stuff):
    # Adding a probe to an already-loaded module re-runs the import hook for
    # it, which must not install the probes already installed there again.
    with debugger() as d:
        d.add_probes(probe)
        d.add_probes(other_probe)

        stuff.Stuff().instancestuff(42)

        # Count every signal pushed, not just the emitted snapshots, since the
        # probe rate limiter can drop a duplicate that fires in the same call.
        assert sum(d.signal_state_counter.values()) == 1
        (snapshot,) = d.test_queue
        assert snapshot.probe.probe_id == probe.probe_id


def test_debugger_function_probe_on_instance_method(stuff):
    snapshots = simple_debugger_test(
        create_snapshot_function_probe(
            probe_id="probe-instance-method",
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
            condition=None,
        ),
        lambda: stuff.Stuff().instancestuff(42),
    )

    (snapshot,) = snapshots
    snapshot_data = snapshot["debugger"]["snapshot"]
    assert snapshot_data["stack"][0]["fileName"].endswith("stuff.py")
    assert snapshot_data["stack"][0]["function"] == "instancestuff"

    assert snapshot_data["captures"]["entry"] == _EMPTY_CAPTURED_CONTEXT

    return_capture = snapshot_data["captures"]["return"]
    assert set(return_capture["arguments"].keys()) == {"self", "bar"}
    assert set(return_capture["locals"].keys()) == {"@return"}
    assert return_capture["throwable"] is None


def test_debugger_function_probe_on_function_with_exception():
    from tests.submod import stuff

    snapshots = simple_debugger_test(
        create_snapshot_function_probe(
            probe_id="probe-instance-method",
            module="tests.submod.stuff",
            func_qname="throwexcstuff",
            condition=None,
        ),
        stuff.throwexcstuff,
    )

    (snapshot,) = snapshots
    snapshot_data = snapshot["debugger"]["snapshot"]
    assert snapshot_data["stack"][0]["fileName"].endswith("stuff.py")
    assert snapshot_data["stack"][0]["function"] == "throwexcstuff"
    assert snapshot_data["stack"][0]["lineNumber"] == 110

    entry_capture = snapshot_data["captures"]["entry"]
    assert entry_capture["arguments"] == {}
    assert entry_capture["locals"] == {}
    assert entry_capture["throwable"] is None

    return_capture = snapshot_data["captures"]["return"]
    assert return_capture["arguments"] == {}
    assert return_capture["locals"] == {
        "@exception": {
            "type": "Exception",
            "fields": {
                "args": {
                    "type": "tuple",
                    "elements": [
                        {"type": "str", "value": "'Hello'"},
                        {"type": "str", "value": "'world!'"},
                        {"type": "int", "value": "42"},
                    ],
                    "size": 3,
                },
                "__cause__": {"type": "NoneType", "isNull": True},
                "__context__": {"type": "NoneType", "isNull": True},
                "__suppress_context__": {"type": "bool", "value": "False"},
            },
        }
    }
    assert return_capture["throwable"]["message"] == "'Hello', 'world!', 42"
    assert return_capture["throwable"]["type"] == "Exception"


def test_debugger_invalid_condition(stuff):
    with debugger() as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                condition="foobar+3",
            ),
            good_probe(),
        )
        stuff.Stuff().instancestuff()

        assert all(s["debugger"]["snapshot"]["probe"]["id"] != "foo" for s in d.uploader.wait_for_payloads())


def test_debugger_conditional_line_probe_on_instance_method(stuff):
    snapshots = simple_debugger_test(
        create_snapshot_line_probe(
            probe_id="probe-instance-method",
            source_file="tests/submod/stuff.py",
            line=36,
            condition=DDExpression(dsl="True", callable=dd_compile(True)),
        ),
        lambda: stuff.Stuff().instancestuff(),
    )

    (snapshot,) = snapshots
    snapshot_data = snapshot["debugger"]["snapshot"]
    assert snapshot_data["stack"][0]["fileName"].endswith("stuff.py")
    assert snapshot_data["stack"][0]["function"] == "instancestuff"

    captures = snapshot_data["captures"]["lines"]["36"]
    assert set(captures["arguments"].keys()) == {"self", "bar"}
    assert captures["locals"] == {}


def test_debugger_invalid_line(stuff):
    with debugger() as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="invalidline",
                source_file="tests/submod/stuff.py",
                line=360000,
            ),
            good_probe(),
        )
        stuff.Stuff().instancestuff()

        assert all(s["debugger"]["snapshot"]["probe"]["id"] != "invalidline" for s in d.uploader.wait_for_payloads())


@mock.patch("ddtrace.debugging._debugger.log")
def test_debugger_invalid_source_file(log, stuff):
    with debugger() as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="invalidsource",
                source_file="tests/submod/bonkers.py",
                line=36,
            ),
            good_probe(),
        )
        stuff.Stuff().instancestuff()

        log.error.assert_called_once_with(
            "Cannot inject probe %s: source file %s cannot be resolved", "invalidsource", "tests/submod/bonkers.py"
        )

        assert all(s["debugger"]["snapshot"]["probe"]["id"] != "invalidsource" for s in d.uploader.wait_for_payloads())


def test_debugger_decorated_method(stuff):
    simple_debugger_test(
        create_snapshot_line_probe(
            probe_id="probe-decorated-method",
            source_file="tests/submod/stuff.py",
            line=48,
            condition=None,
        ),
        stuff.Stuff().decoratedstuff,
    )


def test_debugger_tracer_correlation(stuff):
    with debugger() as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="probe-instance-method",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=None,
            )
        )

        with d._tracer.trace("test-span") as span:
            trace_id = format_trace_id(span.trace_id)
            span_id = str(span.span_id)
            stuff.Stuff().instancestuff()

        snapshots = d.uploader.wait_for_payloads()
        assert all(snapshot["dd"]["trace_id"] == trace_id for snapshot in snapshots)
        assert all(snapshot["dd"]["span_id"] == span_id for snapshot in snapshots)


def test_debugger_captured_exception(stuff):
    snapshots = simple_debugger_test(
        create_snapshot_line_probe(
            probe_id="captured-exception-test",
            source_file="tests/submod/stuff.py",
            line=96,
            condition=None,
        ),
        lambda: stuff.excstuff(),
    )

    (snapshot,) = snapshots
    captures = snapshot["debugger"]["snapshot"]["captures"]["lines"]["96"]
    assert captures["throwable"]["message"] == "'Hello', 'world!', 42"
    assert captures["throwable"]["type"] == "Exception"


def test_debugger_multiple_threads(stuff):
    with debugger() as d:
        probes = [
            good_probe(),
            create_snapshot_line_probe(probe_id="thread-test", source_file="tests/submod/stuff.py", line=40),
        ]
        d.add_probes(*probes)

        callables = [stuff.Stuff().instancestuff, lambda: stuff.Stuff().propertystuff]
        threads = [Thread(target=callables[_ % len(callables)]) for _ in range(10)]

        for t in threads:
            t.start()

        for t in threads:
            t.join()

        q = d.collector.wait(cond=lambda q: len(q) >= len(callables))
        assert {_.probe.probe_id for _ in q} == {p.probe_id for p in probes}


@pytest.fixture
def mock_metrics():
    from ddtrace.debugging._debugger import _probe_metrics

    old_client = _probe_metrics.client
    try:
        client = _probe_metrics.client = mock.Mock()
        yield client
    finally:
        _probe_metrics.client = old_client


def create_stuff_line_metric_probe(kind, value=None):
    return create_metric_line_probe(
        probe_id="metric-probe-test",
        source_file="tests/submod/stuff.py",
        line=36,
        kind=kind,
        name="test.counter",
        tags={"foo": "bar", "debugger.probeid": "metric-probe-test"},
        value=DDExpression(dsl="test", callable=dd_compile(value)) if value is not None else None,
    )


def test_debugger_metric_probe_simple_count(mock_metrics, stuff):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.COUNTER))
        stuff.Stuff().instancestuff()
        assert (
            call("probe.test.counter", 1.0, {"foo": "bar", "debugger.probeid": "metric-probe-test"})
            in mock_metrics.increment.mock_calls
        )


def test_debugger_metric_probe_decimal(mock_metrics, stuff):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.COUNTER, value=Decimal(value := 3.14)))
        stuff.Stuff().instancestuff()
        assert (
            call("probe.test.counter", value, {"foo": "bar", "debugger.probeid": "metric-probe-test"})
            in mock_metrics.increment.mock_calls
        )


def test_debugger_metric_probe_count_value(mock_metrics, stuff):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.COUNTER, {"ref": "bar"}))
        stuff.Stuff().instancestuff(40)
        assert (
            call("probe.test.counter", 40.0, {"foo": "bar", "debugger.probeid": "metric-probe-test"})
            in mock_metrics.increment.mock_calls
        )


def test_debugger_metric_probe_guage_value(mock_metrics, stuff):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.GAUGE, {"ref": "bar"}))
        stuff.Stuff().instancestuff(41)
        assert (
            call("probe.test.counter", 41.0, {"foo": "bar", "debugger.probeid": "metric-probe-test"})
            in mock_metrics.gauge.mock_calls
        )


def test_debugger_metric_probe_histogram_value(mock_metrics, stuff):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.HISTOGRAM, {"ref": "bar"}))
        stuff.Stuff().instancestuff(42)
        assert (
            call("probe.test.counter", 42.0, {"foo": "bar", "debugger.probeid": "metric-probe-test"})
            in mock_metrics.histogram.mock_calls
        )


def test_debugger_metric_probe_distribution_value(mock_metrics, stuff):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.DISTRIBUTION, {"ref": "bar"}))
        stuff.Stuff().instancestuff(43)
        assert (
            call("probe.test.counter", 43.0, {"foo": "bar", "debugger.probeid": "metric-probe-test"})
            in mock_metrics.distribution.mock_calls
        )


def _create_stuff_function_metric_probe(kind, evaluate_at=ProbeEvalTiming.DEFAULT):
    return create_metric_function_probe(
        probe_id="metric-function-probe-test",
        module="tests.submod.stuff",
        func_qname="mutator",
        kind=kind,
        name="test.counter",
        tags={"debugger.probeid": "metric-function-probe-test"},
        evaluate_at=evaluate_at,
    )


def test_debugger_metric_function_probe_fires_once_not_twice(mock_metrics, stuff):
    """Each evaluate_at value must fire exactly once, not on both entry and exit."""
    for timing in (ProbeEvalTiming.DEFAULT, ProbeEvalTiming.ENTRY, ProbeEvalTiming.EXIT):
        mock_metrics.reset_mock()
        with debugger() as d:
            d.add_probes(_create_stuff_function_metric_probe(MetricProbeKind.COUNTER, timing))
            stuff.mutator([])
            assert mock_metrics.increment.call_count == 1, (
                f"expected 1 call for evaluate_at={timing}, got {mock_metrics.increment.call_count}"
            )


class _FloatRaises:
    def __float__(self):
        raise RuntimeError("customer-secret")


@pytest.mark.parametrize(
    "value,arg,message",
    [
        ({"getmember": [{"ref": "bar"}, "x"]}, {"x": 420}, "'dict' object has no attribute 'x'"),
        ({"ref": "bar"}, {"x": 420}, "Value is not a number: dict"),
        ({"ref": "bar"}, "customer-secret", "Value is not a number: str"),
        ({"ref": "bar"}, 10**400, "Value is not a number: int"),
        ({"ref": "bar"}, _FloatRaises(), "Value is not a number: _FloatRaises"),
        ({"ref": "bar"}, float("nan"), "Value is not finite: nan"),
        ({"ref": "bar"}, float("-inf"), "Value is not finite: -inf"),
    ],
)
def test_debugger_metric_probe_value_error_reported(mock_metrics, stuff, value, arg, message):
    with debugger() as d:
        d.add_probes(create_stuff_line_metric_probe(MetricProbeKind.GAUGE, value))

        for _ in range(100):
            stuff.Stuff().instancestuff(arg)

        (payload,) = d.uploader.wait_for_payloads()

        assert not mock_metrics.gauge.mock_calls
        assert d.signal_state_counter[SignalState.EVAL_ERROR] == 1
        assert d.signal_state_counter[SignalState.SKIP_COND_ERROR] == 99
        assert SignalState.DONE not in d.signal_state_counter
        (error,) = payload["debugger"]["snapshot"]["evaluationErrors"]
        assert error["expr"] == "test"
        assert message in error["message"]
        assert "customer-secret" not in error["message"]


@pytest.mark.parametrize("evaluate_at", [ProbeEvalTiming.ENTRY, ProbeEvalTiming.EXIT, ProbeEvalTiming.DEFAULT])
def test_debugger_metric_function_probe_value_error_reported(mock_metrics, stuff, evaluate_at):
    probe = create_metric_function_probe(
        probe_id="metric-function-probe-test",
        module="tests.submod.stuff",
        func_qname="mutator",
        kind=MetricProbeKind.GAUGE,
        name="test.gauge",
        tags={"debugger.probeid": "metric-function-probe-test"},
        evaluate_at=evaluate_at,
        value=DDExpression(dsl="arg.x", callable=dd_compile({"getmember": [{"ref": "arg"}, "x"]})),
    )
    with debugger() as d:
        d.add_probes(probe)

        stuff.mutator([])

        (payload,) = d.uploader.wait_for_payloads()

        assert not mock_metrics.gauge.mock_calls
        assert d.signal_state_counter[SignalState.EVAL_ERROR] == 1
        (error,) = payload["debugger"]["snapshot"]["evaluationErrors"]
        assert error["expr"] == "arg.x"


def test_debugger_multiple_function_probes_on_same_function(stuff):
    probes = [
        create_snapshot_function_probe(
            probe_id="probe-instance-method-%d" % i,
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
            rate=float("inf"),
        )
        for i in range(3)
    ]

    with debugger() as d:
        d.add_probes(*probes)

        wrapping_context = DebuggerWrappingContext.extract(stuff.Stuff.instancestuff)
        assert wrapping_context.probes == {probe.probe_id: probe for probe in probes}
        stuff.Stuff().instancestuff(42)

        d.collector.wait(
            lambda q: (
                Counter(s.probe.probe_id for s in q)
                == {
                    "probe-instance-method-0": 1,
                    "probe-instance-method-1": 1,
                    "probe-instance-method-2": 1,
                }
            )
        )

        d.remove_probes(probes[1])

        assert "probe-instance-method-1" not in wrapping_context.probes

        stuff.Stuff().instancestuff(42)

        d.collector.wait(
            lambda q: (
                Counter(s.probe.probe_id for s in q)
                == {
                    "probe-instance-method-0": 2,
                    "probe-instance-method-2": 2,
                    "probe-instance-method-1": 1,
                }
            )
        )

        d.remove_probes(probes[0], probes[2])

        stuff.Stuff().instancestuff(42)

        assert Counter(s.probe.probe_id for s in d.test_queue) == {
            "probe-instance-method-0": 2,
            "probe-instance-method-2": 2,
            "probe-instance-method-1": 1,
        }

        with pytest.raises(AttributeError):
            stuff.Stuff.instancestuff.__dd_wrappers__


def test_debugger_multiple_function_probes_on_same_lazy_module():
    probes = [
        create_snapshot_function_probe(
            probe_id="probe-instance-method-%d" % i,
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
            rate=float("inf"),
        )
        for i in range(3)
    ]

    sys.modules.pop("tests.submod.stuff", None)

    with debugger() as d:
        d.add_probes(*probes)

        import tests.submod.stuff  # noqa:F401

        assert len(d._probe_registry) == len(probes)
        assert all(_.error_type is None for _ in d._probe_registry.values())
        assert len(d._probe_registry._pending) == 0


# DEV: The following tests are to ensure compatibility with the tracer
import wrapt  # noqa:E402,F401


def wrapper(wrapped, instance, args, kwargs):
    return wrapped(*args, **kwargs)


def test_debugger_function_probe_on_wrapped_function(stuff):
    probes = [
        create_snapshot_function_probe(
            probe_id="probe-on-wrapped-function",
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
        )
    ]

    wrapt.wrap_function_wrapper(stuff, "Stuff.instancestuff", wrapper)

    with debugger() as d:
        d.add_probes(*probes)

        stuff.Stuff().instancestuff(42)

        with d.assert_single_snapshot() as snapshot:
            assert snapshot.probe.probe_id == "probe-on-wrapped-function"


def test_debugger_wrapped_function_on_function_probe(stuff):
    probes = [
        create_snapshot_function_probe(
            probe_id="wrapped-function-on-function-probe",
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
        )
    ]
    f = stuff.Stuff.instancestuff
    code = f.__code__

    with debugger() as d:
        d.add_probes(*probes)

        wrapt.wrap_function_wrapper(stuff, "Stuff.instancestuff", wrapper)

        stuff.Stuff().instancestuff(42)

        with d.assert_single_snapshot() as snapshot:
            assert snapshot.probe.probe_id == "wrapped-function-on-function-probe"

    g = stuff.Stuff.instancestuff
    assert g.__code__ is code
    assert not hasattr(g, "__dd_wrappers__")
    assert not hasattr(g, "__dd_wrapped__")
    assert g is not f


def test_debugger_line_probe_on_wrapped_function(stuff):
    wrapt.wrap_function_wrapper(stuff, "Stuff.instancestuff", wrapper)

    with debugger() as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="line-probe-wrapped-method",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=None,
            )
        )

        stuff.Stuff().instancestuff(42)

        with d.assert_single_snapshot() as snapshot:
            assert snapshot.probe.probe_id == "line-probe-wrapped-method"


def test_debugger_function_and_line_probse_on_lazy_wrapped_function(stuff):
    """Test that we can correctly instrument view functions with line and function
    probes.
    """
    from ddtrace.internal.wrapping.context import LazyWrappingContext

    class CounterWC(LazyWrappingContext):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.count = 0

        def __enter__(self):
            self.count += 1
            return super().__enter__()

    (wc := CounterWC(stuff.durationstuff)).wrap()

    line_probes = [
        create_snapshot_line_probe(
            probe_id=f"line-probe-lazy-wrapping-{n}",
            source_file="tests/submod/stuff.py",
            line=132,
            condition=None,
            rate=float("inf"),
        )
        for n in range(10)
    ]

    function_probes = [
        create_snapshot_function_probe(
            probe_id=f"function-probe-lazy-wrapping-{n}",
            module="tests.submod.stuff",
            func_qname="durationstuff",
            rate=float("inf"),
        )
        for n in range(10)
    ]

    # 10 rounds of 20 snapshots in a tight loop: the ingestion ceiling is not
    # what this test is about.
    with debugger(global_rate_limit=float("inf")) as d:
        for r in range(10):
            d.add_probes(*function_probes, *line_probes)

            stuff.durationstuff(0)

            d.remove_probes(*function_probes, *line_probes)

            snapshots = d.uploader.wait_for_payloads(len(function_probes) + len(line_probes))

            assert {s["debugger"]["snapshot"]["probe"]["id"] for s in snapshots} == {
                f"line-probe-lazy-wrapping-{n}" for n in range(len(line_probes))
            } | {f"function-probe-lazy-wrapping-{n}" for n in range(len(function_probes))}

            assert wc.count == r + 1


def test_debugger_function_probe_on_lazy_wrapped_function(stuff):
    from ddtrace.internal.wrapping.context import LazyWrappingContext

    class LWC(LazyWrappingContext):
        entered = False

        def __enter__(self):
            self.entered = True
            return super().__enter__()

    (c := LWC(stuff.throwexcstuff)).wrap()

    probe = create_snapshot_function_probe(
        probe_id="function-probe-lazy-wrapping",
        module="tests.submod.stuff",
        func_qname="throwexcstuff",
        rate=float("inf"),
    )

    with debugger() as d:
        # Test that we can re-instrument the function correctly and that we
        # don't accidentally instrument the temporary trampoline instead.
        for _ in range(10):
            d.add_probes(probe)

            try:
                stuff.throwexcstuff()
            except Exception:
                pass

            d.remove_probes(probe)

            assert c.entered

            c.entered = False

            with d.assert_single_snapshot() as snapshot:
                assert snapshot.probe.probe_id == "function-probe-lazy-wrapping"


def test_probe_status_logging(remote_config_worker, stuff):
    assert remoteconfig_poller.status == ServiceStatus.STOPPED

    with rcm_endpoint(), debugger(enabled=True) as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="line-probe-ok",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=None,
                rate=float("inf"),
            ),
            create_snapshot_function_probe(
                probe_id="line-probe-error",
                module="tests.submod.stuff",
                func_qname="foo",
                condition=None,
            ),
        )

        # Call the function multiple times to ensure that we emit only once.
        for _ in range(10):
            stuff.Stuff().instancestuff(42)

        logger = d.probe_status_logger

        def count_status(queue):
            return Counter(_["debugger"]["diagnostics"]["status"] for _ in queue)

        logger.wait(lambda q: count_status(q) == {"INSTALLED": 1, "RECEIVED": 2, "ERROR": 1, "EMITTING": 1})

        d.log_probe_status()
        logger.wait(lambda q: count_status(q) == {"INSTALLED": 1, "RECEIVED": 2, "ERROR": 2, "EMITTING": 2})

        d.log_probe_status()
        logger.wait(lambda q: count_status(q) == {"INSTALLED": 1, "RECEIVED": 2, "ERROR": 3, "EMITTING": 3})


@pytest.mark.parametrize(
    "create_probe,location",
    [
        (create_log_line_probe, {"source_file": "tests/submod/stuff.py", "line": 36}),
        (create_log_function_probe, {"module": "tests.submod.stuff", "func_qname": "Stuff.instancestuff"}),
    ],
)
def test_probe_budget(remote_config_worker, stuff, create_probe, location):
    assert remoteconfig_poller.status == ServiceStatus.STOPPED

    with rcm_endpoint(), debugger(enabled=True) as d:
        d.add_probes(
            create_probe(
                probe_id="probe-budget",
                **location,
                template="budget",
                segments=[LiteralTemplateSegment("budget")],
                rate=float("inf"),
                budget_spec=BudgetSpec(3, BudgetUnit.TOTAL),
            ),
        )

        for _ in range(10):
            stuff.Stuff().instancestuff(42)

        logger = d.probe_status_logger

        def count_status(queue):
            return Counter(_["debugger"]["diagnostics"]["status"] for _ in queue)

        # The exhaustion is reported once, not for every dropped event.
        logger.wait(lambda q: count_status(q) == {"RECEIVED": 1, "INSTALLED": 1, "EMITTING": 1, "BUDGET_EXCEEDED": 1})
        assert [_.probe.probe_id for _ in d.snapshots] == ["probe-budget"] * 3

        # The periodic status reports that the budget is exhausted.
        d.log_probe_status()
        logger.wait(lambda q: count_status(q) == {"RECEIVED": 1, "INSTALLED": 1, "EMITTING": 1, "BUDGET_EXCEEDED": 2})


def test_probe_status_logging_reemit_on_modify(remote_config_worker):
    assert remoteconfig_poller.status == ServiceStatus.STOPPED

    with rcm_endpoint(), debugger(enabled=True) as d:
        d.add_probes(
            create_snapshot_line_probe(
                version=1,
                probe_id="line-probe-ok",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=None,
            ),
        )
        d.modify_probes(
            create_snapshot_line_probe(
                version=2,
                probe_id="line-probe-ok",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=None,
            ),
        )

        logger = d.probe_status_logger
        queue = logger.queue

        def count_status(queue):
            return Counter(_["debugger"]["diagnostics"]["status"] for _ in queue)

        def versions(queue, status):
            return [
                _["debugger"]["diagnostics"]["probeVersion"]
                for _ in queue
                if _["debugger"]["diagnostics"]["status"] == status
            ]

        logger.wait(lambda q: count_status(q) == {"INSTALLED": 2, "RECEIVED": 1})
        assert versions(queue, "INSTALLED") == [1, 2]
        assert versions(queue, "RECEIVED") == [1]

        d.log_probe_status()
        logger.wait(lambda q: count_status(q) == {"INSTALLED": 3, "RECEIVED": 1})
        assert versions(queue, "INSTALLED") == [1, 2, 2]


@pytest.mark.parametrize("duration", [1e6, 1e7])
def test_debugger_function_probe_duration(duration):
    from tests.submod.stuff import durationstuff

    with debugger(poll_interval=0) as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="duration-probe",
                module="tests.submod.stuff",
                func_qname="durationstuff",
            )
        )

        durationstuff(duration)

        with d.assert_single_snapshot() as snapshot:
            assert 0.9 * duration <= snapshot.duration <= 10.0 * duration, snapshot


def test_debugger_condition_eval_then_rate_limit(stuff):
    with debugger(upload_interval_seconds=float("inf")) as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=DDExpression(dsl="bar == 42", callable=dd_compile({"eq": [{"ref": "bar"}, 42]})),
            ),
        )

        # The rate limit is only charged once a snapshot is captured, so all the
        # calls before 42 won't use any of the probe quota. However, all the
        # calls after 42 are dropped by the rate limiter before their condition
        # is even evaluated.
        for i in range(100):
            stuff.Stuff().instancestuff(i)

        (snapshot,) = d.uploader.wait_for_payloads()

        # We expect to see just the snapshot generated by the 42 call.
        assert d.signal_state_counter[SignalState.SKIP_COND] == 42
        assert d.signal_state_counter[SignalState.DONE] == 1

        assert "42" == snapshot["debugger"]["snapshot"]["captures"]["lines"]["36"]["arguments"]["bar"]["value"], (
            snapshot
        )


def test_debugger_condition_eval_error_get_reported_once(stuff):
    with debugger(upload_interval_seconds=float("inf")) as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                condition=DDExpression(dsl="foo == 42", callable=dd_compile({"eq": [{"ref": "foo"}, 42]})),
            ),
        )

        # all condition eval would fail
        for i in range(100):
            stuff.Stuff().instancestuff(i)

        (snapshot,) = d.uploader.wait_for_payloads()

        # We expect to see just the snapshot with error only.
        assert d.signal_state_counter[SignalState.SKIP_COND_ERROR] == 99
        assert d.signal_state_counter[SignalState.COND_ERROR] == 1

        evaluationErrors = snapshot["debugger"]["snapshot"]["evaluationErrors"]
        assert 1 == len(evaluationErrors)
        assert "foo == 42" == evaluationErrors[0]["expr"]
        assert "No such local variable: 'foo'" == evaluationErrors[0]["message"]

        # The probe never captured, but the schema still requires stack to be a list
        assert snapshot["debugger"]["snapshot"]["stack"] == []


def test_debugger_function_probe_eval_on_entry(stuff):
    with debugger() as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="enter-probe",
                module="tests.submod.stuff",
                func_qname="mutator",
                evaluate_at=ProbeEvalTiming.ENTRY,
                condition=DDExpression(
                    dsl="not(contains(arg,42))", callable=dd_compile({"not": {"contains": [{"ref": "arg"}, 42]}})
                ),
            )
        )

        stuff.mutator(arg=[])

        with d.assert_single_snapshot() as snapshot:
            assert snapshot, d.test_queue
            assert 0 == snapshot.entry_capture["arguments"]["arg"]["size"]
            assert 1 == snapshot.return_capture["arguments"]["arg"]["size"]


def test_debugger_run_module():
    # This is where the target module resides
    cwd = os.path.join(os.path.dirname(__file__), "run_module")

    # This is also where the sitecustomize resides, so we set the PYTHONPATH
    # accordingly. This is responsible for booting the test debugger
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((cwd, env.get("PYTHONPATH", "")))

    out, err, status, _ = call_program(sys.executable, "-m", "target", cwd=cwd, env=env)

    assert out.strip() == b"OK", err.decode()
    assert status == 0


def test_debugger_function_probe_eval_on_exit(stuff):
    with debugger() as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="exit-probe",
                module="tests.submod.stuff",
                func_qname="mutator",
                evaluate_at=ProbeEvalTiming.EXIT,
                condition=DDExpression(dsl="contains(arg,42)", callable=dd_compile({"contains": [{"ref": "arg"}, 42]})),
            )
        )

        stuff.mutator(arg=[])

        with d.assert_single_snapshot() as snapshot:
            assert snapshot, d.test_queue
            assert not snapshot.entry_capture
            assert 1 == snapshot.return_capture["arguments"]["arg"]["size"]


def test_debugger_lambda_fuction_access_locals(stuff):
    class Person:
        def __init__(self, age, name):
            self.age = age
            self.name = name

    with debugger() as d:
        d.add_probes(
            create_snapshot_function_probe(
                probe_id="lambda-probe",
                module="tests.submod.stuff",
                func_qname="age_checker",
                # Both calls must reach the condition, not the rate limiter.
                rate=float("inf"),
                condition=DDExpression(
                    dsl="any(people, @it.name == name)",
                    callable=dd_compile(
                        {"any": [{"ref": "people"}, {"eq": [{"ref": "name"}, {"getmember": [{"ref": "@it"}, "name"]}]}]}
                    ),
                ),
            )
        )

        # should capture as alice is in people list
        stuff.age_checker(people=[Person(10, "alice"), Person(20, "bob"), Person(30, "charile")], age=18, name="alice")

        # should skip as david is not in people list
        stuff.age_checker(people=[Person(10, "alice"), Person(20, "bob"), Person(30, "charile")], age=18, name="david")

        assert d.signal_state_counter[SignalState.SKIP_COND] == 1
        assert d.signal_state_counter[SignalState.DONE] == 1

        with d.assert_single_snapshot() as snapshot:
            assert snapshot, d.test_queue


def test_debugger_log_line_probe_generate_messages(stuff):
    with debugger(upload_interval_seconds=float("inf")) as d:
        d.add_probes(
            create_log_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=float("inf"),
                **compile_template(
                    "hello world ",
                    {"dsl": "foo", "json": {"ref": "foo"}},
                    " ",
                    {"dsl": "bar", "json": {"ref": "bar"}},
                    "!",
                ),
            ),
        )

        stuff.Stuff().instancestuff(123)
        stuff.Stuff().instancestuff(456)

        msg1, msg2 = d.uploader.wait_for_payloads(2)
        assert "hello world ERROR 123!" == msg1["message"], msg1
        assert "hello world ERROR 456!" == msg2["message"], msg2

        assert "foo" == msg1["debugger"]["snapshot"]["evaluationErrors"][0]["expr"], msg1
        assert "No such local variable: 'foo'" == msg1["debugger"]["snapshot"]["evaluationErrors"][0]["message"], msg1

        assert not msg1["debugger"]["snapshot"]["captures"]


def test_debugger_capture_expressions_line_probe_(stuff):
    with debugger(upload_flush_interval=float("inf")) as d:
        d.add_probes(
            create_capture_expressions_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=float("inf"),
                **compile_capture_expressions([{"name": "foo", "expr": {"dsl": "bar", "json": {"ref": "bar"}}}]),
            ),
        )

        sentinel = {"foo": 42}
        # recursive reference to itself for infinite depth
        sentinel["self"] = sentinel  # type: ignore

        stuff.Stuff().instancestuff(sentinel)

        (msg,) = d.uploader.wait_for_payloads(1)

        assert msg["debugger"]["snapshot"]["captures"]["lines"]["36"] == {
            "captureExpressions": {
                "foo": {
                    "type": "dict",
                    "entries": [
                        [{"type": "str", "value": "'foo'"}, {"type": "int", "value": "42"}],
                        [
                            {"type": "str", "value": "'self'"},
                            {
                                "type": "dict",
                                "entries": [
                                    [{"type": "str", "value": "'foo'"}, {"type": "int", "value": "42"}],
                                    [
                                        {"type": "str", "value": "'self'"},
                                        {
                                            "type": "dict",
                                            "entries": [
                                                [{"type": "str", "value": "'foo'"}, {"type": "int", "value": "42"}],
                                                [
                                                    {"type": "str", "value": "'self'"},
                                                    {"type": "dict", "notCapturedReason": "depth", "size": 2},
                                                ],
                                            ],
                                            "size": 2,
                                        },
                                    ],
                                ],
                                "size": 2,
                            },
                        ],
                    ],
                    "size": 2,
                }
            }
        }


def test_debugger_capture_expressions_function_probe(stuff):
    with debugger() as d:
        d.add_probes(
            create_capture_expressions_function_probe(
                probe_id="exit-probe",
                module="tests.submod.stuff",
                func_qname="mutator",
                evaluate_at=ProbeEvalTiming.EXIT,
                **compile_capture_expressions(
                    [{"name": "retval", "expr": {"dsl": "@return", "json": {"ref": "@return"}}}]
                ),
            )
        )

        stuff.mutator(arg=[])

        with d.assert_single_snapshot() as snapshot:
            assert snapshot.return_capture["captureExpressions"]["retval"] == {"isNull": True, "type": "NoneType"}


def test_debugger_capture_expressions_max_level(stuff):
    with debugger(upload_flush_interval=float("inf")) as d:
        d.add_probes(
            create_capture_expressions_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=float("inf"),
                **compile_capture_expressions(
                    [
                        {
                            "name": "val",
                            "expr": {"dsl": "bar", "json": {"ref": "bar"}},
                            "capture": {"maxReferenceDepth": 1},
                        }
                    ]
                ),
            ),
        )

        nested = {"a": {"b": {"c": 42}}}
        stuff.Stuff().instancestuff(nested)

        (msg,) = d.uploader.wait_for_payloads(1)
        captured_val = msg["debugger"]["snapshot"]["captures"]["lines"]["36"]["captureExpressions"]["val"]

        # At max_level=1 the top-level dict entries are expanded one level but their
        # nested values are not — the deepest dict should be truncated with "depth"
        inner = captured_val["entries"][0][1]
        assert inner["type"] == "dict"
        inner2 = inner["entries"][0][1]
        assert inner2.get("notCapturedReason") == "depth", inner2


def test_debugger_capture_expressions_max_len(stuff):
    with debugger(upload_flush_interval=float("inf")) as d:
        d.add_probes(
            create_capture_expressions_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=float("inf"),
                **compile_capture_expressions(
                    [{"name": "val", "expr": {"dsl": "bar", "json": {"ref": "bar"}}, "capture": {"maxLength": 5}}]
                ),
            ),
        )

        stuff.Stuff().instancestuff("hello world")

        (msg,) = d.uploader.wait_for_payloads(1)
        captured_val = msg["debugger"]["snapshot"]["captures"]["lines"]["36"]["captureExpressions"]["val"]

        # String is truncated at max_len=5
        assert captured_val.get("notCapturedReason") == "truncated" or len(captured_val["value"].strip("'")) <= 5


def test_debugger_capture_expressions_max_size(stuff):
    with debugger(upload_flush_interval=float("inf")) as d:
        d.add_probes(
            create_capture_expressions_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=float("inf"),
                **compile_capture_expressions(
                    [
                        {
                            "name": "val",
                            "expr": {"dsl": "bar", "json": {"ref": "bar"}},
                            "capture": {"maxCollectionSize": 2},
                        }
                    ]
                ),
            ),
        )

        stuff.Stuff().instancestuff({i: i for i in range(10)})

        (msg,) = d.uploader.wait_for_payloads(1)
        captured_val = msg["debugger"]["snapshot"]["captures"]["lines"]["36"]["captureExpressions"]["val"]

        # Collection truncated at max_size=2
        assert len(captured_val["entries"]) == 2
        assert captured_val.get("notCapturedReason") == "collectionSize"


def test_debugger_capture_expressions_max_fields(stuff):
    class MyObj:
        def __init__(self):
            self.a = 1
            self.b = 2
            self.c = 3

    with debugger(upload_flush_interval=float("inf")) as d:
        d.add_probes(
            create_capture_expressions_line_probe(
                probe_id="foo",
                source_file="tests/submod/stuff.py",
                line=36,
                rate=float("inf"),
                **compile_capture_expressions(
                    [{"name": "val", "expr": {"dsl": "bar", "json": {"ref": "bar"}}, "capture": {"maxFieldCount": 2}}]
                ),
            ),
        )

        stuff.Stuff().instancestuff(MyObj())

        (msg,) = d.uploader.wait_for_payloads(1)
        captured_val = msg["debugger"]["snapshot"]["captures"]["lines"]["36"]["captureExpressions"]["val"]

        # Object fields truncated at max_fields=2
        assert len(captured_val["fields"]) == 2
        assert captured_val.get("notCapturedReason") == "fieldCount"


class SpanProbeTestCase(TracerTestCase):
    def setUp(self):
        super().setUp()
        self.backup_tracer = ddtrace.tracer
        ddtrace.tracer = self.tracer

    def tearDown(self):
        ddtrace.tracer = self.backup_tracer
        super().tearDown()

    def test_debugger_span_probe(self):
        from tests.submod.stuff import mutator

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(
                    probe_id="span-probe", module="tests.submod.stuff", func_qname="mutator", tags={"tag": "value"}
                )
            )

            mutator(arg=[])

            self.assert_span_count(1)
            (span,) = self.get_spans()

            assert span.name == SPAN_NAME
            assert span.resource == "mutator"
            tags = span.get_tags()
            assert tags["debugger.probeid"] == "span-probe"
            assert tags["tag"] == "value"
            assert tags[_ORIGIN_KEY] == "di"

    def test_debugger_span_not_created_when_condition_was_false(self):
        from tests.submod.stuff import mutator

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(
                    probe_id="span-probe",
                    module="tests.submod.stuff",
                    func_qname="mutator",
                    condition=DDExpression(
                        dsl="not(contains(arg,42))", callable=dd_compile({"not": {"contains": [{"ref": "arg"}, 42]}})
                    ),
                )
            )

            mutator(arg=[42])  # should not trigger span

            self.assert_span_count(0)

            mutator(arg=[])  # should trigger span

            self.assert_span_count(1)
            (span,) = self.get_spans()

            assert span.name == SPAN_NAME
            assert span.resource == "mutator"
            assert span.get_tags()["debugger.probeid"] == "span-probe"

    def test_debugger_span_probe_code_origin_as_root(self):
        from tests.submod import stuff

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(probe_id="span-probe", module="tests.submod.stuff", func_qname="mutator")
            )

            stuff.mutator(arg=[])

            self.assert_span_count(1)
            (span,) = self.get_spans()

            # When the dynamic span is the root, it should be tagged as "entry"
            assert span.get_tag("_dd.code_origin.type") == "entry"
            assert span.get_tag("_dd.code_origin.frames.0.file") == str(Path(stuff.__file__).resolve())
            assert span.get_tag("_dd.code_origin.frames.0.line") == str(stuff.mutator.__code__.co_firstlineno)
            assert span.get_tag("_dd.code_origin.frames.0.type") == "tests.submod.stuff"
            assert span.get_tag("_dd.code_origin.frames.0.method") == "mutator"

    def test_debugger_span_probe_code_origin_with_parent(self):
        from tests.submod import stuff

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(probe_id="span-probe", module="tests.submod.stuff", func_qname="mutator")
            )

            with self.tracer.trace("parent_span"):
                stuff.mutator(arg=[])

            self.assert_span_count(2)
            root, span = self.get_spans()

            assert root.name == "parent_span"
            # Root should be tagged "entry" by the dynamic span
            assert root.get_tag("_dd.code_origin.type") == "entry"
            assert root.get_tag("_dd.code_origin.frames.0.file") == str(Path(stuff.__file__).resolve())
            assert root.get_tag("_dd.code_origin.frames.0.method") == "mutator"

            # The dynamic span itself should be "entry" (root had no prior type)
            assert span.get_tag("_dd.code_origin.type") == "entry"
            assert span.get_tag("_dd.code_origin.frames.0.file") == str(Path(stuff.__file__).resolve())
            assert span.get_tag("_dd.code_origin.frames.0.method") == "mutator"

    def test_debugger_span_probe_code_origin_intermediate(self):
        from tests.submod import stuff

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(probe_id="span-probe", module="tests.submod.stuff", func_qname="mutator")
            )

            with self.tracer.trace("parent_span") as root:
                root._set_attribute("_dd.code_origin.type", "entry")
                stuff.mutator(arg=[])

            self.assert_span_count(2)
            root, span = self.get_spans()

            # Root already had "entry" — dynamic span should be "intermediate"
            assert root.get_tag("_dd.code_origin.type") == "entry"
            assert span.get_tag("_dd.code_origin.type") == "intermediate"
            # Only the dynamic span itself gets frames when root already has an entry
            assert span.get_tag("_dd.code_origin.frames.0.method") == "mutator"

    def test_debugger_snap_probe_linked_to_parent_span(self):
        from tests.submod.stuff import mutator

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(probe_id="exit-probe", module="tests.submod.stuff", func_qname="mutator")
            )

            with self.tracer.trace("parent_span"):
                mutator(arg=[])

            self.assert_span_count(2)
            root, span = self.get_spans()

            assert root.name == "parent_span"

            assert span.name == SPAN_NAME
            assert span.resource == "mutator"
            assert span.get_tag("debugger.probeid") == "exit-probe"

            assert span.parent_id == root.span_id

    def test_debugger_snap_probe_root(self):
        from tests.submod.stuff import caller

        @self.tracer.wrap("child")
        def child():
            pass

        with debugger() as d:
            d.add_probes(
                create_span_function_probe(
                    probe_id="root-dynamic-span-probe", module="tests.submod.stuff", func_qname="caller"
                )
            )

            caller(child)

            self.assert_span_count(2)
            root, span = self.get_spans()

            assert root.name == SPAN_NAME
            assert root.resource == "caller"
            assert root.get_tag("debugger.probeid") == "root-dynamic-span-probe"

            assert span.name == "child"

            assert span.parent_id == root.span_id

    def test_debugger_function_probe_ordering(self):
        from tests.submod.stuff import mutator

        with debugger() as d:
            d.add_probes(
                create_log_function_probe(
                    probe_id="log-probe", module="tests.submod.stuff", func_qname="mutator", template="", segments=[]
                ),
                create_span_decoration_function_probe(
                    probe_id="span-decoration",
                    module="tests.submod.stuff",
                    func_qname="mutator",
                    evaluate_at=ProbeEvalTiming.EXIT,
                    target_span=SpanDecorationTargetSpan.ACTIVE,
                    decorations=[
                        SpanDecoration(
                            when=ddexpr(True),
                            tags=[SpanDecorationTag(name="test.tag", value=ddstrtempl(["test.value"]))],
                        )
                    ],
                ),
                create_span_function_probe(
                    probe_id="span-probe", module="tests.submod.stuff", func_qname="mutator", tags={"tag": "value"}
                ),
            )

            with self.tracer.trace("outer"):
                mutator(arg=[])

            self.assert_span_count(2)
            (outer, span) = self.get_spans()

            (log,) = d.test_queue
            assert log.trace_context.trace_id == span.trace_id
            assert log.trace_context.span_id == span.span_id

            assert outer.name == "outer"
            assert outer.get_tag("test.tag") is None

            assert span.name == SPAN_NAME
            assert span.resource == "mutator"
            assert span.get_tag("test.tag") == "test.value"


def test_debugger_modified_probe(stuff):
    with debugger(upload_interval_seconds=float("inf")) as d:
        d.add_probes(
            create_log_line_probe(
                probe_id="foo",
                version=1,
                source_file="tests/submod/stuff.py",
                line=36,
                **compile_template("hello world"),
            )
        )

        stuff.Stuff().instancestuff()

        (msg,) = d.uploader.wait_for_payloads()
        assert "hello world" == msg["message"], msg
        assert msg["debugger"]["snapshot"]["probe"]["version"] == 1, msg

        d.modify_probes(
            create_log_line_probe(
                probe_id="foo",
                version=2,
                source_file="tests/submod/stuff.py",
                line=36,
                **compile_template("hello brave new world"),
            )
        )

        stuff.Stuff().instancestuff()

        (msg,) = d.uploader.wait_for_payloads(1)
        assert "hello brave new world" == msg["message"], msg
        assert msg["debugger"]["snapshot"]["probe"]["version"] == 2, msg


def test_debugger_continue_wrapping_after_first_failure():
    with debugger() as d:
        probe_nok = create_snapshot_function_probe(
            probe_id="function-probe-nok",
            module="tests.submod.stuff",
            func_qname="nonsense",
        )
        probe_ok = create_snapshot_function_probe(
            probe_id="function-probe-ok",
            module="tests.submod.stuff",
            func_qname="Stuff.instancestuff",
        )
        d.add_probes(probe_nok, probe_ok)

        assert probe_nok in d._probe_registry
        assert probe_ok in d._probe_registry

        assert not d._probe_registry[probe_nok.probe_id].installed
        assert d._probe_registry[probe_ok.probe_id].installed


def test_debugger_redacted_identifiers():
    import tests.submod.stuff as stuff

    with debugger(upload_interval_seconds=float("inf")) as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="foo",
                version=1,
                source_file="tests/submod/stuff.py",
                line=169,
                **compile_template(
                    "token=",
                    {"dsl": "token", "json": {"ref": "token"}},
                    " answer=",
                    {"dsl": "answer", "json": {"ref": "answer"}},
                    " pii_dict=",
                    {"dsl": "pii_dict", "json": {"ref": "pii_dict"}},
                    " pii_dict['jwt']=",
                    {"dsl": "pii_dict['jwt']", "json": {"index": [{"ref": "pii_dict"}, "jwt"]}},
                ),
            ),
            create_snapshot_function_probe(
                probe_id="function-probe",
                module="tests.submod.stuff",
                func_qname="sensitive_stuff",
                evaluate_at=ProbeEvalTiming.EXIT,
            ),
        )

        stuff.sensitive_stuff("top secret")

        msg_line, msg_func = d.uploader.wait_for_payloads(2)

        assert (
            msg_line["message"] == f"token={REDACTED} answer=42 "
            f"pii_dict={{'jwt': '{REDACTED}', 'password': '{REDACTED}', 'username': 'admin', "
            f"b'authorization': '{REDACTED}'}} "
            f"pii_dict['jwt']={REDACTED}"
        )

        assert msg_line["debugger"]["snapshot"]["captures"]["lines"]["169"] == {
            "arguments": {"pwd": redacted_value("")},
            "locals": {
                "token": redacted_value(""),
                "answer": {"type": "int", "value": "42"},
                "data": {
                    "type": "SensitiveData",
                    "fields": {"password": {"notCapturedReason": "redactedIdent", "type": "str"}},
                },
                "pii_dict": {
                    "type": "dict",
                    "entries": [
                        [{"type": "str", "value": "'jwt'"}, redacted_value("")],
                        [{"type": "str", "value": "'password'"}, redacted_value("")],
                        [{"type": "str", "value": "'username'"}, {"type": "str", "value": "'admin'"}],
                        [{"type": "bytes", "value": "b'authorization'"}, redacted_value("")],
                    ],
                    "size": 4,
                },
            },
            "staticFields": {},
            "throwable": None,
        }

        assert msg_func["debugger"]["snapshot"]["captures"] == {
            "entry": {"arguments": {}, "locals": {}, "staticFields": {}, "throwable": None},
            "return": {
                "arguments": {"pwd": {"type": "str", "notCapturedReason": "redactedIdent"}},
                "locals": {
                    "token": {"type": "str", "notCapturedReason": "redactedIdent"},
                    "answer": {"type": "int", "value": "42"},
                    "data": {
                        "type": "SensitiveData",
                        "fields": {"password": {"type": "str", "notCapturedReason": "redactedIdent"}},
                    },
                    "pii_dict": {
                        "type": "dict",
                        "entries": [
                            [{"type": "str", "value": "'jwt'"}, {"type": "str", "notCapturedReason": "redactedIdent"}],
                            [
                                {"type": "str", "value": "'password'"},
                                {"type": "str", "notCapturedReason": "redactedIdent"},
                            ],
                            [{"type": "str", "value": "'username'"}, {"type": "str", "value": "'admin'"}],
                            [
                                {"type": "bytes", "value": "b'authorization'"},
                                {"type": "str", "notCapturedReason": "redactedIdent"},
                            ],
                        ],
                        "size": 4,
                    },
                    "@return": {"type": "str", "value": "'top secret'"},  # TODO: Ouch!
                },
                "staticFields": {},
                "throwable": None,
            },
        }


def test_debugger_redaction_excluded_identifiers():
    import tests.submod.stuff as stuff

    with debugger(upload_interval_seconds=float("inf"), redaction_excluded_identifiers=frozenset(["token"])) as d:
        d.add_probes(
            create_snapshot_line_probe(
                probe_id="foo",
                version=1,
                source_file="tests/submod/stuff.py",
                line=169,
                **compile_template(
                    "token=",
                    {"dsl": "token", "json": {"ref": "token"}},
                    " answer=",
                    {"dsl": "answer", "json": {"ref": "answer"}},
                    " pii_dict=",
                    {"dsl": "pii_dict", "json": {"ref": "pii_dict"}},
                    " pii_dict['jwt']=",
                    {"dsl": "pii_dict['jwt']", "json": {"index": [{"ref": "pii_dict"}, "jwt"]}},
                ),
            ),
            create_snapshot_function_probe(
                probe_id="function-probe",
                module="tests.submod.stuff",
                func_qname="sensitive_stuff",
                evaluate_at=ProbeEvalTiming.EXIT,
            ),
        )

        stuff.sensitive_stuff("top secret")

        msg_line, msg_func = d.uploader.wait_for_payloads(2)

        # Only the token value be visible now because it's explicitly excluded from redaction
        assert (
            msg_line["message"] == f"token='deadbeef' answer=42 "
            f"pii_dict={{'jwt': '{REDACTED}', 'password': '{REDACTED}', 'username': 'admin', "
            f"b'authorization': '{REDACTED}'}} "
            f"pii_dict['jwt']={REDACTED}"
        )


def test_debugger_exception_conditional_function_probe():
    """
    Test that we can have a condition on the exception on a function probe when
    the condition is evaluated on exit.
    """
    from tests.submod import stuff

    snapshots = simple_debugger_test(
        create_snapshot_function_probe(
            probe_id="probe-instance-method",
            module="tests.submod.stuff",
            func_qname="throwexcstuff",
            evaluate_at=ProbeEvalTiming.EXIT,
            condition=DDExpression(
                dsl="expr.__class__.__name__ == 'Exception'",
                callable=dd_compile(
                    {
                        "and": [
                            {"isDefined": "@exception"},
                            {
                                "eq": [
                                    {"getmember": [{"getmember": [{"ref": "@exception"}, "__class__"]}, "__name__"]},
                                    "Exception",
                                ]
                            },
                        ]
                    }
                ),
            ),
        ),
        lambda: stuff.throwexcstuff(),
    )

    (snapshot,) = snapshots
    snapshot_data = snapshot["debugger"]["snapshot"]
    return_capture = snapshot_data["captures"]["return"]
    assert return_capture["throwable"]["message"] == "'Hello', 'world!', 42"
    assert return_capture["throwable"]["type"] == "Exception"


def test_debugger_probe_file_configuration():
    # Create sample probe configurations in the expected JSON format
    probe_config = [
        {
            "id": "12e4866b-c2d0-4948-baf8-bd98027cd457",
            "version": 0,
            "type": "LOG_PROBE",
            "language": "python",
            "where": {
                "sourceFile": "tests/submod/stuff.py",
                "lines": [36],
            },
            "tags": [],
            "template": "Hello new monitoring API",
            "captureSnapshot": True,
            "capture": {"maxReferenceDepth": 3},
            "evaluateAt": "EXIT",
        }
    ]

    # Create temporary probe file
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as temp_file:
        json.dump(probe_config, temp_file)
        # Capture the PATH to the file
        temp_file_path = Path(temp_file.name)

    try:
        with debugger(probe_file=temp_file_path) as d:
            from tests.submod.stuff import Stuff

            Stuff().instancestuff()

            assert len(d._probe_registry) == 1
            assert d._probe_registry.get("12e4866b-c2d0-4948-baf8-bd98027cd457", False)
    finally:
        # Clean up temporary file
        if os.path.exists(temp_file_path):
            os.unlink(temp_file_path)


def test_debugger_probe_malformed_file_configuration():
    # Failing to parse the probe configuration will result in an error being logged.
    malformed_probe_config = [
        {
            "version": 0,
            "type": "LOG_PROBE",
            "language": "python",
            "where": {
                "sourceFile": "tests/submod/stuff.py",
                "lines": [36],
            },
            "tags": [],
            "template": "Hello new monitoring API",
            "captureSnapshot": True,
            "capture": {"maxReferenceDepth": 3},
            "evaluateAt": "EXIT",
        }
    ]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as temp_file:
        json.dump(malformed_probe_config, temp_file)
        temp_file_path = temp_file.name

    try:
        with mock.patch("ddtrace.debugging._debugger.log") as mock_logger:
            with debugger(probe_file=temp_file_path):
                mock_logger.error.assert_called_once()
                call_args = mock_logger.error.call_args[0]
                assert "Failed to load probes from file" in call_args[0]
                assert temp_file_path in call_args[1]
    finally:
        if os.path.exists(temp_file_path):
            os.unlink(temp_file_path)


# ---------------------------------------------------------------------------
# Debugger lifecycle idempotency
# ---------------------------------------------------------------------------


def test_enable_is_idempotent():
    """Calling enable() when already enabled returns early without creating a new instance."""
    from tests.debugging.mocking import TestDebugger

    with debugger():
        existing_instance = TestDebugger._instance
        TestDebugger.enable()  # second call — should be a no-op
        assert TestDebugger._instance is existing_instance


def test_disable_is_noop_when_not_enabled():
    """Calling disable() when the debugger is not enabled is a no-op."""
    from tests.debugging.mocking import TestDebugger

    assert TestDebugger._instance is None
    TestDebugger.disable()  # must not raise


# ---------------------------------------------------------------------------
# _on_configuration event dispatch
# ---------------------------------------------------------------------------


def test_on_configuration_status_update_calls_log_probes_status():
    """STATUS_UPDATE event triggers log_probes_status() on the registry."""
    from ddtrace.debugging._probe.remoteconfig import ProbePollerEvent

    with debugger() as d:
        with mock.patch.object(d._probe_registry, "log_probes_status") as mock_log:
            d._on_configuration(ProbePollerEvent.STATUS_UPDATE, [])
        mock_log.assert_called_once()


def test_on_configuration_unknown_event_raises():
    """An unrecognised poller event raises ValueError."""
    with debugger() as d:
        with pytest.raises(ValueError):
            d._on_configuration("BOGUS_EVENT", [])


# ---------------------------------------------------------------------------
# _on_run_module: end-to-end subprocess test via `python -m`
# ---------------------------------------------------------------------------


def test_on_run_module_via_m_flag():
    """_on_run_module fires when a module is started with `python -m`, causing
    pending probes to be injected into the module before it executes.

    The target module itself bootstraps TestDebugger, registers the probe, and
    performs the assertions, printing 'OK' on success.
    """
    from pathlib import Path

    here = Path(__file__).parent
    cwd = here / "run_module_on_run_module"

    env = os.environ.copy()

    out, err, status, _ = call_program("ddtrace-run", sys.executable, "-m", "target", cwd=str(cwd), env=env)

    assert out.strip() == b"OK", err.decode()


@pytest.mark.parametrize(
    "state,emitted,status",
    [
        (SignalState.DONE, True, "set_emitting"),
        (SignalState.COND_ERROR, True, "set_emitting"),
        (SignalState.SKIP_PROBE_BUDGET, False, "set_budget_exceeded"),
    ],
)
def test_report_status_passes_the_firing_version(state, emitted, status):
    probe = create_log_line_probe(
        probe_id="report-status", version=2, source_file="tests/submod/stuff.py", line=36, template="", segments=[]
    )
    # The probe fired at version 1, and was updated in place since.
    signal = SimpleNamespace(probe=probe, probe_version=1, state=state)
    registry = mock.Mock()

    _report_status(registry, signal, emitted)

    getattr(registry, status).assert_called_once_with(probe, 1)


def test_report_status_needs_a_queued_event_for_a_probe_with_a_budget():
    probe = create_log_line_probe(
        probe_id="report-status", source_file="tests/submod/stuff.py", line=36, template="", segments=[]
    )
    assert probe.budget is not None
    signal = SimpleNamespace(probe=probe, probe_version=probe.version, state=SignalState.DONE)
    registry = mock.Mock()

    # Completed, but its event was dropped, e.g. because the buffer was full.
    _report_status(registry, signal, False)
    registry.set_emitting.assert_not_called()

    _report_status(registry, signal, True)
    registry.set_emitting.assert_called_once_with(probe, probe.version)
