from copy import deepcopy
from dataclasses import dataclass
import gc
import threading
from typing import Optional
from unittest import mock
import weakref

import pytest

from ddtrace.appsec import _asm_request_context
from ddtrace.appsec._constants import APPSEC
from ddtrace.appsec._processor import AppSecSpanProcessor
from ddtrace.contrib.internal.trace_utils import set_http_meta
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal.security import _span_map
from ddtrace.internal.security import stack_traces
from ddtrace.internal.security._constants import STACK_TRACE
from ddtrace.internal.security._span_map import WeakSpanMap
from ddtrace.internal.security._span_map import _clear_all_in_child
from ddtrace.internal.security.stack_traces import StackTraceSpanProcessor
from ddtrace.internal.security.stack_traces import _pending_stacks
from ddtrace.internal.security.stack_traces import disable_stack_traces
from ddtrace.internal.security.stack_traces import enable_stack_traces
from ddtrace.internal.security.stack_traces import report_stack
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_processor import SpanProcessor
from ddtrace.trace import Span
from tests.utils import override_global_config


class TestWeakSpanMap:
    def test_lazy_mutate_read_pop(self):
        span_map: WeakSpanMap[list[int]] = WeakSpanMap()
        span = Span("test")
        assert len(span_map) == 0
        assert span_map.read(span, lambda v: v) is None

        span_map.mutate(span, list, lambda items: items.append(1))
        span_map.mutate(span, list, lambda items: items.append(2))
        assert len(span_map) == 1
        assert span_map.read(span, lambda v: list(v) if v else []) == [1, 2]

        assert span_map.pop(span) == [1, 2]
        assert len(span_map) == 0
        assert span_map.pop(span) is None

    def test_weakref_evicts_unreferenced_span(self):
        span_map: WeakSpanMap[list[int]] = WeakSpanMap()
        span: Optional[Span] = Span("leaked")
        span_map.mutate(span, list, lambda items: items.append(42))
        assert len(span_map) == 1

        span = None
        gc.collect()
        assert len(span_map) == 0

    def test_max_entries_caps_new_spans_but_allows_existing(self):
        span_map: WeakSpanMap[list[int]] = WeakSpanMap(max_entries=2)
        s1, s2, s3 = Span("s1"), Span("s2"), Span("s3")

        assert span_map.mutate(s1, list, lambda items: items.append(1) or True) is True
        assert span_map.mutate(s2, list, lambda items: items.append(2) or True) is True
        assert span_map.is_full_for(s3) is True
        assert span_map.is_full_for(s1) is False

        assert span_map.mutate(s3, list, lambda items: items.append(3) or True) is None
        assert span_map.mutate(s1, list, lambda items: items.append(10) or True) is True
        assert span_map.pop(s1) == [1, 10]
        assert span_map.pop(s3) is None

    def test_zero_max_entries_reports_full_and_rejects(self):
        span_map: WeakSpanMap[list[int]] = WeakSpanMap(max_entries=0)
        span = Span("s0")
        assert span_map.is_full_for(span) is True
        assert span_map.mutate(span, list, lambda items: items.append(1) or True) is None
        assert len(span_map) == 0

    def test_non_weakrefable_key_returns_none(self):
        span_map: WeakSpanMap[list[int]] = WeakSpanMap()
        # Plain int does not support weak references.
        assert span_map.mutate(12345, list, lambda items: items.append(1) or True) is None  # type: ignore[arg-type]
        assert len(span_map) == 0

    def test_fork_hook_is_registered_and_clears_map(self):
        assert _clear_all_in_child in forksafe._registry

        span_map: WeakSpanMap[list[int]] = WeakSpanMap()
        span = Span("parent")
        span_map.mutate(span, list, lambda items: items.append(1))
        assert len(span_map) == 1

        with mock.patch.object(_span_map, "_instances", weakref.WeakSet([span_map])):
            _clear_all_in_child()
        assert len(span_map) == 0

    def test_concurrent_mutations_and_pops(self):
        span_map: WeakSpanMap[list[tuple[int, int]]] = WeakSpanMap()
        span = Span("shared")
        writer_count = 3
        items_per_writer = 50
        barrier = threading.Barrier(writer_count + 1)
        writers_done = threading.Event()
        collected: list[tuple[int, int]] = []
        errors: list[BaseException] = []

        def writer(worker_id: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(items_per_writer):
                    span_map.mutate(span, list, lambda items, val=(worker_id, i): items.append(val))
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def popper() -> None:
            try:
                barrier.wait(timeout=5.0)
                while not writers_done.is_set():
                    batch = span_map.pop(span)
                    if batch:
                        collected.extend(batch)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        writers = [threading.Thread(target=writer, args=(idx,), daemon=True) for idx in range(writer_count)]
        pop_thread = threading.Thread(target=popper, daemon=True)
        for t in writers:
            t.start()
        pop_thread.start()

        for t in writers:
            t.join(timeout=5.0)
            assert not t.is_alive()
        writers_done.set()
        pop_thread.join(timeout=5.0)
        assert not pop_thread.is_alive()

        assert not errors
        remainder = span_map.pop(span)
        if remainder:
            collected.extend(remainder)

        expected = {(w, i) for w in range(writer_count) for i in range(items_per_writer)}
        assert len(collected) == len(expected)
        assert set(collected) == expected


class TestSpanProcessorOrdering:
    def test_equal_distinct_processors_both_register_and_unregister(self):
        @dataclass
        class _EqualProcessor(SpanProcessor):
            label: str = "same"

            def on_span_start(self, span):
                pass

            def on_span_finish(self, span):
                pass

        p1 = _EqualProcessor()
        p2 = _EqualProcessor()
        assert p1 == p2
        assert p1 is not p2

        p1.register()
        p1.register()
        p2.register()
        try:
            assert sum(1 for p in SpanProcessor.__processors__ if p is p1) == 1
            assert sum(1 for p in SpanProcessor.__processors__ if p is p2) == 1

            p1.unregister()
            assert all(p is not p1 for p in SpanProcessor.__processors__)
            assert any(p is p2 for p in SpanProcessor.__processors__)
        finally:
            if any(p is p1 for p in SpanProcessor.__processors__):
                p1.unregister()
            if any(p is p2 for p in SpanProcessor.__processors__):
                p2.unregister()
            assert all(p is not p2 for p in SpanProcessor.__processors__)


class TestStackTracesFireAndForget:
    def test_stack_traces_committed_once_on_span_finish_with_rasp_and_iast(self, tracer):
        snapshots: list[dict] = []
        original_set_struct_tag = Span._set_struct_tag

        def spy_set_struct_tag(self, key, value):
            if key == STACK_TRACE.TAG:
                snapshots.append(deepcopy(value))
            return original_set_struct_tag(self, key, value)

        enable_stack_traces()
        try:
            with (
                mock.patch.object(asm_config, "_ep_stack_trace_enabled", True),
                mock.patch.object(asm_config, "_asm_enabled", True),
                mock.patch.object(asm_config, "_ep_enabled", True),
                mock.patch.object(asm_config, "_iast_enabled", True),
                mock.patch.object(Span, "_set_struct_tag", spy_set_struct_tag),
            ):
                with tracer.trace("web.request", span_type=SpanTypes.WEB) as span:
                    assert report_stack("exploit", span=span, stack_id="rasp-1", namespace=STACK_TRACE.RASP)
                    assert report_stack("vuln", span=span, stack_id="iast-1", namespace=STACK_TRACE.IAST)
                    assert report_stack("exploit 2", span=span, stack_id="rasp-2", namespace=STACK_TRACE.RASP)
                    # Not written to the span while still in flight.
                    assert span._get_struct_tag(STACK_TRACE.TAG) is None
                    assert snapshots == []
        finally:
            disable_stack_traces()

        assert len(snapshots) == 1
        final_traces = span._get_struct_tag(STACK_TRACE.TAG)
        assert final_traces == snapshots[0]
        assert [t["id"] for t in final_traces[STACK_TRACE.RASP]] == ["rasp-1", "rasp-2"]
        assert [t["id"] for t in final_traces[STACK_TRACE.IAST]] == ["iast-1"]

    def test_first_stack_reported_inside_on_span_finish_is_committed(self, tracer):
        class _FinishReporterProcessor(SpanProcessor):
            def on_span_start(self, span):
                pass

            def on_span_finish(self, span):
                report_stack("late exploit", span=span, stack_id="late-1", namespace=STACK_TRACE.RASP)

        reporter = _FinishReporterProcessor()
        enable_stack_traces()
        reporter.register()
        try:
            with (
                mock.patch.object(asm_config, "_ep_stack_trace_enabled", True),
                mock.patch.object(asm_config, "_asm_enabled", True),
                mock.patch.object(asm_config, "_ep_enabled", True),
            ):
                with tracer.trace("web.request", span_type=SpanTypes.WEB) as span:
                    assert span._get_struct_tag(STACK_TRACE.TAG) is None
        finally:
            reporter.unregister()
            disable_stack_traces()

        traces = span._get_struct_tag(STACK_TRACE.TAG)
        assert traces is not None
        assert [t["id"] for t in traces[STACK_TRACE.RASP]] == ["late-1"]

    def test_enable_disable_refcounts_shared_stack_processor(self):
        orig_producers = stack_traces._active_producers
        orig_processor = stack_traces._processor
        if orig_processor is not None:
            orig_processor.unregister()
            core.reset_listeners("trace.span_discard", stack_traces.discard_stack_traces)
        stack_traces._active_producers = 0
        stack_traces._processor = None

        try:
            enable_stack_traces()
            enable_stack_traces()
            proc = stack_traces._processor
            assert proc is not None
            assert any(p is proc for p in SpanProcessor.__processors__)

            disable_stack_traces()
            assert stack_traces._processor is proc
            assert any(p is proc for p in SpanProcessor.__processors__)

            disable_stack_traces()
            assert stack_traces._processor is None
            assert all(p is not proc for p in SpanProcessor.__processors__)
        finally:
            stack_traces._active_producers = orig_producers
            stack_traces._processor = orig_processor
            if orig_processor is not None:
                orig_processor.register()
                core.on("trace.span_discard", stack_traces.discard_stack_traces)

    def test_stack_trace_processor_stays_after_reenabled_product_processors(self):
        class _DummyProductProcessor(SpanProcessor):
            def on_span_start(self, span):
                pass

            def on_span_finish(self, span):
                pass

        late = StackTraceSpanProcessor()
        late.register()
        dummy = _DummyProductProcessor()
        try:
            dummy.register()
            assert SpanProcessor.__processors__.index(dummy) < SpanProcessor.__processors__.index(late)
        finally:
            dummy.unregister()
            late.unregister()

    def test_span_discard_drops_buffered_stack_traces(self):
        span = Span("discarded")
        other = Span("kept")
        enable_stack_traces()
        try:
            with (
                mock.patch.object(asm_config, "_ep_stack_trace_enabled", True),
                mock.patch.object(asm_config, "_asm_enabled", True),
                mock.patch.object(asm_config, "_ep_enabled", True),
            ):
                assert report_stack("exploit", span=span, stack_id="rasp-discard", namespace=STACK_TRACE.RASP)
                assert report_stack("exploit", span=other, stack_id="rasp-kept", namespace=STACK_TRACE.RASP)
                assert _pending_stacks.read(span, lambda v: v is not None) is True

                core.dispatch("trace.span_discard", (span,))

                assert _pending_stacks.read(span, lambda v: v is not None) is False
                assert _pending_stacks.read(other, lambda v: v is not None) is True
                assert span._get_struct_tag(STACK_TRACE.TAG) is None
        finally:
            _pending_stacks.pop(other)
            disable_stack_traces()

    def test_max_stack_traces_limit_enforced_per_namespace(self, tracer):
        enable_stack_traces()
        try:
            with (
                mock.patch.object(asm_config, "_ep_stack_trace_enabled", True),
                mock.patch.object(asm_config, "_asm_enabled", True),
                mock.patch.object(asm_config, "_ep_enabled", True),
                mock.patch.object(asm_config, "_ep_max_stack_traces", 1),
            ):
                with tracer.trace("web.request", span_type=SpanTypes.WEB) as span:
                    assert report_stack("first", span=span, stack_id="id-1", namespace=STACK_TRACE.RASP) is True
                    assert report_stack("second", span=span, stack_id="id-2", namespace=STACK_TRACE.RASP) is False
        finally:
            disable_stack_traces()

        traces = span._get_struct_tag(STACK_TRACE.TAG)
        assert [t["id"] for t in traces[STACK_TRACE.RASP]] == ["id-1"]


class TestAppSecTriggersFireAndForget:
    def test_sequential_child_spans_commit_entry_span_triggers_once(self, tracer):
        snapshots: list[tuple[int, dict]] = []
        original_set_struct_tag = Span._set_struct_tag

        def spy_set_struct_tag(self, key, value):
            if key == APPSEC.STRUCT:
                snapshots.append((self.span_id, deepcopy(value)))
            return original_set_struct_tag(self, key, value)

        with override_global_config(
            {
                "_asm_enabled": True,
                "_use_metastruct_for_triggers": True,
            }
        ):
            tracer._recreate()
            with mock.patch.object(Span, "_set_struct_tag", spy_set_struct_tag):
                with tracer.trace("outer.entry", service="svc") as entry_span:
                    with tracer.trace("req.one", span_type=SpanTypes.WEB, service="svc") as child1:
                        set_http_meta(child1, {}, raw_uri="http://example.com/.git", status_code="404")
                    # Entry span is still open: triggers must not have been written yet.
                    assert entry_span._get_struct_tag(APPSEC.STRUCT) is None
                    assert snapshots == []

                    with tracer.trace("req.two", span_type=SpanTypes.WEB, service="svc") as child2:
                        set_http_meta(child2, {}, raw_uri="http://example.com/.htaccess", status_code="404")
                    assert entry_span._get_struct_tag(APPSEC.STRUCT) is None
                    assert snapshots == []

        assert len(snapshots) == 1
        assert snapshots[0][0] == entry_span.span_id
        committed_span_ids = {t["span_id"] for t in snapshots[0][1]["triggers"]}
        assert {child1.span_id, child2.span_id} <= committed_span_ids
        assert entry_span._get_struct_tag(APPSEC.STRUCT) == snapshots[0][1]

    def test_entry_span_finishing_before_child_still_commits_observed_triggers(self, tracer):
        with override_global_config(
            {
                "_asm_enabled": True,
                "_use_metastruct_for_triggers": True,
            }
        ):
            tracer._recreate()
            entry_span = tracer.trace("outer.entry", service="svc")
            child_span = tracer.trace("req.child", span_type=SpanTypes.WEB, service="svc")
            set_http_meta(child_span, {}, raw_uri="http://example.com/.git", status_code="404")
            _asm_request_context.call_waf_callback()
            # Finish entry before child: triggers already detected must be committed on entry.
            entry_span.finish()
            # Any late triggers detected after entry finished land on the still-open child span.
            set_http_meta(child_span, {}, parsed_query={"attack": ["../../../etc/passwd"]})
            _asm_request_context.call_waf_callback()
            child_span.finish()

        entry_struct = entry_span._get_struct_tag(APPSEC.STRUCT)
        assert entry_struct is not None
        assert len(entry_struct["triggers"]) >= 1
        child_struct = child_span._get_struct_tag(APPSEC.STRUCT)
        assert child_struct is not None
        assert len(child_struct["triggers"]) >= 1

    def test_full_pending_trigger_map_still_commits_owning_span_triggers(self, tracer):
        capped_map: WeakSpanMap = WeakSpanMap(max_entries=1)
        unrelated = Span("unrelated")
        capped_map.mutate(unrelated, list, lambda items: items.append({"rule": {"id": "other"}}))

        with (
            override_global_config({"_asm_enabled": True, "_use_metastruct_for_triggers": True}),
            mock.patch.object(_asm_request_context, "_pending_triggers", capped_map),
        ):
            tracer._recreate()
            with tracer.trace("web.request", span_type=SpanTypes.WEB, service="svc") as span:
                set_http_meta(span, {}, raw_uri="http://example.com/.git", status_code="404")

        appsec_struct = span._get_struct_tag(APPSEC.STRUCT)
        assert appsec_struct is not None
        assert len(appsec_struct["triggers"]) >= 1

    @pytest.mark.parametrize("inferred_span_name", ["aws.apigateway"])
    def test_inferred_parent_span_commits_once_without_aliasing(self, tracer, inferred_span_name):
        snapshots: dict[int, list[dict]] = {}
        original_set_struct_tag = Span._set_struct_tag

        def spy_set_struct_tag(self, key, value):
            if key == APPSEC.STRUCT:
                snapshots.setdefault(self.span_id, []).append(deepcopy(value))
            return original_set_struct_tag(self, key, value)

        with override_global_config(
            {
                "_asm_enabled": True,
                "_use_metastruct_for_triggers": True,
                "_asm_processed_span_types": {SpanTypes.WEB, SpanTypes.SERVERLESS},
                "_asm_http_span_types": {SpanTypes.WEB, SpanTypes.SERVERLESS},
            }
        ):
            tracer._recreate()
            with mock.patch.object(Span, "_set_struct_tag", spy_set_struct_tag):
                with tracer.trace(inferred_span_name, span_type=SpanTypes.WEB, service="api_gateway") as gateway_span:
                    with tracer.trace("aws.lambda", span_type=SpanTypes.SERVERLESS, service="fn") as lambda_span:
                        set_http_meta(lambda_span, {}, raw_uri="http://example.com/.git", status_code="404")
                    # Lambda finished and committed once; gateway is still open.
                    assert len(snapshots[lambda_span.span_id]) == 1
                    assert gateway_span._get_struct_tag(APPSEC.STRUCT) is None

        assert len(snapshots[lambda_span.span_id]) == 1
        assert len(snapshots[gateway_span.span_id]) == 1
        assert lambda_span._get_struct_tag(APPSEC.STRUCT) is not gateway_span._get_struct_tag(APPSEC.STRUCT)
        assert (
            lambda_span._get_struct_tag(APPSEC.STRUCT)["triggers"]
            is not gateway_span._get_struct_tag(APPSEC.STRUCT)["triggers"]
        )

    def test_span_discard_drops_only_discarded_span_triggers(self):
        span = Span("discarded")
        other = Span("kept")
        _asm_request_context._buffer_waf_triggers(span, [{"rule": {"id": "test"}}])  # type: ignore[list-item]
        _asm_request_context._buffer_waf_triggers(other, [{"rule": {"id": "keep"}}])  # type: ignore[list-item]
        assert _asm_request_context._pending_triggers.read(span, lambda v: v is not None) is True

        was_enabled = AppSecSpanProcessor._instance is not None
        if not was_enabled:
            AppSecSpanProcessor.enable()
        try:
            core.dispatch("trace.span_discard", (span,))
            # Assert BEFORE disable() so teardown clearing the map cannot mask a broken listener.
            assert _asm_request_context._pending_triggers.read(span, lambda v: v is not None) is False
            assert _asm_request_context._pending_triggers.read(other, lambda v: v is not None) is True
            assert span._get_struct_tag(APPSEC.STRUCT) is None
        finally:
            _asm_request_context._pending_triggers.pop(other)
            if not was_enabled:
                AppSecSpanProcessor.disable()
