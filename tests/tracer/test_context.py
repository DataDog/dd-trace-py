import gc
import pickle
from typing import Optional

import pytest

from ddtrace._trace._span_link import SpanLink
from ddtrace.internal.datadog.profiling import context_meta
from ddtrace.trace import Context
from ddtrace.trace import Span


@pytest.mark.parametrize(
    "ctx1,ctx2",
    [
        (Context(), Context()),
        (Context(trace_id=123), Context(trace_id=123)),
        (
            Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=2),
            Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=2),
        ),
    ],
)
def test_eq(ctx1, ctx2):
    assert ctx1 == ctx2


@pytest.mark.parametrize(
    "ctx1,ctx2",
    [
        (Context(), Span("")),
        (Context(), None),
        (Context(), object()),
        (None, Context()),
        (Context(), 5),
        (5, Context()),
        (
            Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=2),
            Context(trace_id=1234, span_id=321, dd_origin="synthetics", sampling_priority=2),
        ),
        (
            Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=2),
            Context(trace_id=123, span_id=321, dd_origin="synthetics1", sampling_priority=2),
        ),
        (
            Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=2),
            Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=0),
        ),
    ],
)
def test_not_eq(ctx1, ctx2):
    assert ctx1 != ctx2


def test_traceparent_basic():
    def validate_traceparent(context, sampled_expected):
        version_hex, traceid_hex, spanid_hex, sampled_hex = context._traceparent.split("-")
        assert version_hex == "00"

        assert len(traceid_hex) == 32
        assert traceid_hex == f"{context.trace_id:032x}"

        assert len(spanid_hex) == 16
        assert spanid_hex == f"{context.span_id:016x}"

        assert len(sampled_hex) == 2
        assert sampled_hex == sampled_expected

    span = Span("span_a")
    span.context.sampling_priority = -1
    validate_traceparent(span.context, "00")

    span = Span("span_b")
    span.context.sampling_priority = 0
    validate_traceparent(span.context, "00")

    span = Span("span_c")
    span.context.sampling_priority = 1
    validate_traceparent(span.context, "01")


@pytest.mark.parametrize(
    "context",
    [
        Context(),
        Context(trace_id=123, span_id=321, is_remote=True),
        Context(trace_id=123, span_id=321, dd_origin="synthetics", sampling_priority=2, is_remote=False),
        Context(trace_id=123, span_id=321, meta={"meta": "value"}, metrics={"metric": 4.556}),
        Context(
            trace_id=123,
            span_id=321,
            meta={"meta": "value"},
            metrics={"metric": 4.556},
            span_links=[
                SpanLink(
                    trace_id=123 << 64,
                    span_id=456,
                    tracestate="congo=t61rcWkgMzE",
                    flags=1,
                    attributes={"link.name": "some_name"},
                )
            ],
        ),
        Context(
            trace_id=123, span_id=321, meta={"meta": "value"}, metrics={"metric": 4.556}, baggage={"some_value": 1}
        ),
        Context(
            trace_id=123,
            span_id=321,
            meta={
                context_meta.PROFILING_LOCAL_ROOT_SPAN_ID_KEY: "000000000000030d",
                context_meta.PROFILING_SPAN_TYPE_KEY: "web",
            },
        ),
    ],
)
def test_context_serializable(context: Context) -> None:
    state = pickle.dumps(context)
    restored = pickle.loads(state)
    assert context == restored


def test_context_serializable_reactivate():
    context = Context()
    assert not context._reactivate, "default value should be False to maintain backwards compatibility"
    context._reactivate = True
    serialized_context = pickle.loads(pickle.dumps(context))
    assert context._reactivate == serialized_context._reactivate


def test_context_accepts_legacy_pickle_state():
    context = Context(trace_id=123, span_id=321, sampling_priority=1, meta={"meta": "value"})
    legacy_state = context.__getstate__()[:-1]
    restored = Context.__new__(Context)

    restored.__setstate__(legacy_state)

    assert restored == context
    assert restored._otel_sampling_state_data is None
    assert restored._otel_sampling_state_owner is None


def test_context_pickle_preserves_pending_otel_sampling_state():
    context = Context(trace_id=123, span_id=321, sampling_priority=1)
    context._otel_sampling_state_data = 0.1

    restored = pickle.loads(pickle.dumps(context))

    assert restored._otel_sampling_state_data == 0.1
    assert restored._otel_sampling_state_owner is None


def test_copy_populates_every_getstate_slot(tracer):
    """Guard against a future state-field drop in Context.copy().

    The native implementation constructs child contexts directly while sharing trace-level
    dictionaries and deferred OTel sampling state. A dropped field would only surface later
    during serialization or propagation, so pin both the pickle round trip and every state field.
    """
    with tracer.trace("parent"):
        with tracer.trace("child") as child:
            # Force the lazy child context to materialize through Context.copy().
            child_ctx = child.context

    # pickle.dumps calls __getstate__, which reads every slot copy() is responsible for.
    assert pickle.loads(pickle.dumps(child_ctx)) == child_ctx

    # Explicit tripwire: every field __getstate__ reads is exposed by the native Context.
    for slot in (
        "trace_id",
        "span_id",
        "_meta",
        "_metrics",
        "_span_links",
        "_baggage",
        "_is_remote",
        "_reactivate",
        "_otel_sampling_state_data",
        "_otel_sampling_state_owner",
    ):
        assert hasattr(child_ctx, slot), f"copy() must set slot {slot!r}"
    # __getstate__ itself must not raise (reads all of the above at once).
    assert child_ctx.__getstate__() == pickle.loads(pickle.dumps(child_ctx)).__getstate__()


@pytest.mark.parametrize(("sampling_priority", "expected_flags"), [(0, "02"), (1, "03")])
def test_traceparent_preserves_inherited_random_trace_id_flag(sampling_priority, expected_flags):
    context = Context(
        trace_id=11803532876627986230,
        span_id=67667974448284343,
        sampling_priority=sampling_priority,
        meta={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-03"},
    )

    assert context._traceparent == (f"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-{expected_flags}")


@pytest.mark.parametrize(
    "context,expected_traceparent",
    [
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                meta={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
            ),
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=0,
                meta={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
            ),
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=2,
                meta={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00"},
            ),
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=-1,
                meta={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
            ),
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=-1,
                meta={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00"},
            ),
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00",
        ),
        (
            Context(trace_id=11803532876627986230, span_id=67667974448284343, sampling_priority=1),
            "00-0000000000000000a3ce929d0e0e4736-00f067aa0ba902b7-01",
        ),
        (
            Context(trace_id=123, span_id=123, sampling_priority=1),
            "00-0000000000000000000000000000007b-000000000000007b-01",
        ),
        (
            Context(trace_id=11803532876627986230, span_id=67667974448284343, sampling_priority=-1),
            "00-0000000000000000a3ce929d0e0e4736-00f067aa0ba902b7-00",
        ),
        (
            Context(trace_id=11803532876627986230, span_id=67667974448284343, sampling_priority=2),
            "00-0000000000000000a3ce929d0e0e4736-00f067aa0ba902b7-01",
        ),
        (
            Context(
                span_id=67667974448284343,
                sampling_priority=1,
            ),
            "",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                sampling_priority=1,
            ),
            "",
        ),
    ],
    ids=[
        "basic_tp",
        "sampling_priority_0_on_context_1_on_tp",
        "sampling_priority_2_on_context_0_on_tp",
        "sampling_priority_-1_on_context_1_on_tp",
        "no_tp_in_context",
        "sampling_priority_-1_on_context_0_on_tp",
        "shortened_trace_and_span_id",
        "no_tp_in_context_sampling_priority_-1",
        "no_tp_in_context_sampling_priority_2",
        "no_trace_id_or_tp",
        "no_span_id_or_tp",
    ],
)
def test_traceparent(context: Context, expected_traceparent: str) -> None:
    assert context._traceparent == expected_traceparent


@pytest.mark.parametrize(
    "context,expected_tracestate",
    [
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                meta={
                    "tracestate": "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64,congo=t61rcWkgMzE",
                    "_dd.p.dm": "-4",
                    "_dd.p.usr.id": "baz64",
                },
                dd_origin="rum",
            ),
            "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64,congo=t61rcWkgMzE",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                dd_origin="rum",
                meta={"tracestate": "congo=t61rcWkgMzE"},
            ),
            "dd=s:1;o:rum,congo=t61rcWkgMzE",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=2,
                meta={
                    "tracestate": "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64,congo=t61rcWkgMzE,nr=ok,s=ink",
                    "_dd.p.dm": "-4",
                    "_dd.p.usr.id": "baz64",
                },
                dd_origin="synthetics",
            ),
            "dd=s:2;o:synthetics;t.dm:-4;t.usr.id:baz64,congo=t61rcWkgMzE,nr=ok,s=ink",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=-1,
                meta={
                    "_dd.p.dm": "-4",
                    "_dd.p.usr.id": "baz64",
                },
                dd_origin="synthetics",
            ),
            "dd=s:-1;o:synthetics;t.dm:-4;t.usr.id:baz64",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                meta={
                    "tracestate": "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64,congo=t61rcWkgMzE",
                    "_dd.p.dm": "-4",
                    "_dd.p.usr.id": "baz64",
                    "_dd.p.unknown": "unk",
                },
                dd_origin="rum",
            ),
            "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64;t.unknown:unk,congo=t61rcWkgMzE",
        ),
        (
            Context(),
            "",
        ),
        (  # for value replace ",", ";" and characters outside the ASCII range 0x20 to 0x7E with _
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                meta={
                    "tracestate": "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64",
                    "_dd.p.dm": ";5;",
                    "_dd.p.usr.id": "b,z64,",
                    "_dd.p.unk": ";2",
                },
                dd_origin="rum",
            ),
            "dd=s:1;o:rum;t.dm:_5_;t.usr.id:b_z64_;t.unk:_2",
        ),
        (  # for key replace ",", "=", and characters outside the ASCII range 0x20 to 0x7E with _
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                meta={
                    "tracestate": "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64",
                    "_dd.p.dm": "5",
                    "_dd.p.usr.id": "bz64",
                    "_dd.p.unk¢": "2",
                },
                dd_origin="rum",
            ),
            "dd=s:1;o:rum;t.dm:5;t.usr.id:bz64;t.unk_:2",
        ),
        (
            Context(
                trace_id=11803532876627986230,
                span_id=67667974448284343,
                sampling_priority=1,
                meta={
                    "tracestate": "dd=s:1;o:rum;t.dm:-4;t.usr.id:baz64",
                },
                dd_origin=";r,um=",
            ),
            # = is encoded as ~
            "dd=s:1;o:_r_um~",
        ),
    ],
    ids=[
        "basic_ts_with_extra_listmember",
        "no_dd_list_member_in_meta_ts",
        "multiple_additional_list_members_and_sampling_priority_override",
        "negative sampling_priority",
        "propagate_unknown_dd.p_values",
        "no values",
        "equals_and_comma_chars_replaced",
        "key_outside_range_replaced_w_underscore",
        "test_origin_specific_replacement",
    ],
)
def test_tracestate(context: Context, expected_tracestate: str) -> None:
    assert context._tracestate == expected_tracestate


@pytest.mark.parametrize(
    "ctx,expected_dd_origin",
    [
        (Context(), None),
        (Context(dd_origin="abcABC"), "abcABC"),
        (Context(dd_origin="abcABC123"), "abcABC123"),
        (Context(dd_origin="!@#$%^&*()>?"), "!@#$%^&*()>?"),
        (Context(dd_origin="\x00\x10"), None),
        (Context(dd_origin="\x80"), None),
        (Context(dd_origin="§¢À"), None),
    ],
)
def test_dd_origin_character_set(ctx: Context, expected_dd_origin: Optional[str]) -> None:
    assert ctx.dd_origin == expected_dd_origin


def test_is_remote() -> None:
    """Ensure that the is_remote flag is set to False on all local spans"""
    # Context._is_remote should be True by default
    ctx = Context(trace_id=123, span_id=321)
    assert ctx._is_remote is True

    # A local span built from a remote Context materializes a NON-remote context:
    # copy() forces _is_remote=False, so a local child can never be mistaken for remote.
    local_span = Span("span_with_context", context=ctx)
    assert local_span.context._is_remote is False

    # is_remote should be set to False on root spans.
    root = Span("root")
    assert root.context._is_remote is False


# =============================================================================
# Cyclic GC support
# =============================================================================
#
# Mirrors the regression tests in tests/tracer/test_span_data.py for SpanData:
# native pyclasses that hold `Py<PyDict>` / `Py<PyList>` fields without
# implementing `__traverse__` / `__clear__` are invisible to CPython's cyclic
# GC, so a cycle passing through one of those fields (e.g. `_baggage`) leaks
# forever. These tests build the canonical cycle (context -> dict -> list ->
# context) and assert that `gc.collect()` reclaims it.


def _count_objects_of_type(typename):
    import gc

    return sum(1 for o in gc.get_objects() if type(o).__name__ == typename)


def test_context_is_gc_tracked():
    import gc

    assert gc.is_tracked(Context())


def test_context_baggage_cycle_is_collectable():
    """Cycles formed via `_baggage` must be reclaimed by `gc.collect()`."""
    import gc

    gc.collect()

    initial = _count_objects_of_type("Context")
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            ctx = Context()
            cycle_list = []
            ctx.set_baggage_item("self_ref", cycle_list)
            cycle_list.append(ctx)
            del ctx
            del cycle_list
        # All N cycles still alive (gc disabled, refcount can't break the cycle).
        assert _count_objects_of_type("Context") - initial == N
        freed = gc.collect()
        assert freed > 0, "gc.collect freed nothing — Context is not GC-tracked"
        assert _count_objects_of_type("Context") == initial
    finally:
        if gc_was_enabled:
            gc.enable()


def test_contextvar_set_under_gc_pressure() -> None:
    """This test exercises the activate path under heavy GC pressure by creating
    reference cycles and triggering collections around each contextvar set.
    """
    from ddtrace._trace.provider import DefaultContextProvider

    provider = DefaultContextProvider()

    # Lower the GC threshold
    old_thresholds = gc.get_threshold()
    gc.set_threshold(1, 1, 1)
    try:
        for i in range(500):
            # Create a reference cycle that becomes garbage each iteration,
            # so GC has work to do during the HAMT rebuild.
            cycle = {"self": None}
            cycle["self"] = cycle

            ctx = Context(trace_id=i + 1, span_id=i + 1)
            provider.activate(ctx)
            active = provider.active()
            assert active is not None, f"iteration {i}: activate did not set the context"

            provider.activate(None)
            del cycle

            # Explicitly collect to increase pressure on the HAMT nodes.
            gc.collect()
    finally:
        gc.set_threshold(*old_thresholds)
