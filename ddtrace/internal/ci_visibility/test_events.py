"""Reports the test runs of frameworks that emit the events of ddtrace.internal.core.events.testing.

Loaded through the ddtrace.integration_hooks entry point when the integration of the framework is patched.
"""

import os
from types import SimpleNamespace
from types import TracebackType
from typing import Any
from typing import ClassVar
from typing import Optional

from ddtrace import config as ddconfig
from ddtrace.constants import SPAN_KIND
from ddtrace.ext import SpanTypes
from ddtrace.ext import test
from ddtrace.internal import core
from ddtrace.internal.ci_visibility.constants import EVENT_TYPE
from ddtrace.internal.ci_visibility.constants import ITR_CORRELATION_ID_TAG_NAME
from ddtrace.internal.ci_visibility.constants import ITR_UNSKIPPABLE_REASON
from ddtrace.internal.ci_visibility.constants import MODULE_ID
from ddtrace.internal.ci_visibility.constants import MODULE_TYPE
from ddtrace.internal.ci_visibility.constants import SESSION_ID
from ddtrace.internal.ci_visibility.constants import SESSION_TYPE
from ddtrace.internal.ci_visibility.constants import SKIPPED_BY_ITR_REASON
from ddtrace.internal.ci_visibility.constants import SUITE_ID
from ddtrace.internal.ci_visibility.constants import SUITE_TYPE
from ddtrace.internal.ci_visibility.constants import TEST
from ddtrace.internal.ci_visibility.coverage import _module_has_dd_coverage_enabled
from ddtrace.internal.ci_visibility.coverage import _report_coverage_to_span
from ddtrace.internal.ci_visibility.coverage import _start_coverage
from ddtrace.internal.ci_visibility.coverage import _stop_coverage
from ddtrace.internal.ci_visibility.coverage import _switch_coverage_context
from ddtrace.internal.ci_visibility.coverage import is_coverage_available
from ddtrace.internal.ci_visibility.recorder import CIVisibility
from ddtrace.internal.ci_visibility.utils import _add_pct_covered_to_span
from ddtrace.internal.ci_visibility.utils import _add_start_end_source_file_path_data_to_span
from ddtrace.internal.ci_visibility.utils import _generate_fully_qualified_test_name
from ddtrace.internal.ci_visibility.utils import get_relative_or_absolute_path_for_path
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.events.testing import TestCaseEvent
from ddtrace.internal.core.events.testing import TestModuleEvent
from ddtrace.internal.core.events.testing import TestOperationEvent
from ddtrace.internal.core.events.testing import TestResultEvent
from ddtrace.internal.core.events.testing import TestSessionEvent
from ddtrace.internal.core.events.testing import TestSuiteEvent
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.service import set_service_and_source
from ddtrace.testing.internal.coverage_py.patch import get_coverage_data
from ddtrace.testing.internal.coverage_py.patch import patch as patch_coverage
from ddtrace.testing.internal.coverage_py.patch import run_coverage_report
from ddtrace.testing.internal.coverage_py.patch import unpatch as unpatch_coverage
from ddtrace.testing.internal.coverage_py.utils import _is_coverage_invoked_by_coverage_run
from ddtrace.testing.internal.coverage_py.utils import _is_coverage_patched
from ddtrace.trace import Span
from ddtrace.trace import Tracer


log = get_logger(__name__)

# The span belongs to CI Visibility and can use its own tracer, so it is not the span of the context for other products.
_SPAN_KEY = "ci_visibility.span"

# What each level reports about the levels above it
_INHERITED_TAGS = (
    SESSION_ID,
    MODULE_ID,
    SUITE_ID,
    test.COMMAND,
    test.MODULE,
    test.MODULE_PATH,
    test.SUITE,
)

_tracer: Optional[Tracer] = None
_skipped_tests = 0
# Holds the coverage collector shared by the tests of a session
_coverage: Any = SimpleNamespace()


def _set_tracer(tracer: Optional[Tracer]) -> None:
    """Report to this tracer instead of the one of CI Visibility."""
    global _tracer
    _tracer = tracer


def _span(ctx: Optional[core.ExecutionContext[Any]]) -> Optional[Span]:
    span: Optional[Span] = None if ctx is None else ctx.get_item(_SPAN_KEY)
    return span


def _bool_tag(value: bool) -> str:
    return "true" if value else "false"


class _TestOperationSubscriber(ContextSubscriber[TestOperationEvent]):
    event_type: ClassVar[str]
    id_tag: ClassVar[Optional[str]] = None

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event = ctx.event
        parent = _span(event.parent)
        service = CIVisibility._instance
        if service is None or (parent is None and event.parent is not None):
            return

        tracer = _tracer or service.tracer
        span = tracer.start_span(
            event.operation_name,
            child_of=tracer.context_provider.active() if parent is None else parent,
            resource=event.name,
            span_type=SpanTypes.TEST,
            activate=True,
        )
        ctx.set_item(_SPAN_KEY, span)
        set_service_and_source(span, service._service, getattr(ddconfig, event.framework))
        span._set_attribute(COMPONENT, event.framework)
        span._set_attribute(SPAN_KIND, "test")
        span._set_attribute(EVENT_TYPE, cls.event_type)
        span._set_attribute(test.TYPE, SpanTypes.TEST)
        span._set_attribute(test.FRAMEWORK, event.framework)
        span._set_attribute(test.FRAMEWORK_VERSION, event.framework_version)
        span._set_attribute(test.ITR_TEST_SKIPPING_ENABLED, _bool_tag(CIVisibility.test_skipping_enabled()))
        if parent is not None:
            for tag in _INHERITED_TAGS:
                value = parent.get_tag(tag)
                if value is not None:
                    span._set_attribute(tag, value)
        if cls.id_tag is not None:
            span._set_attribute(cls.id_tag, str(span.span_id))
        cls.tag_start(span, event, service)

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        span = _span(ctx)
        if span is None:
            return
        _, exc_value, traceback = exc_info
        try:
            if exc_value is not None and traceback is not None:
                span.set_exc_info(type(exc_value), exc_value, traceback)
            else:
                cls.tag_end(span, ctx.event)
                _propagate_status(span)
        finally:
            span.finish()

    @classmethod
    def tag_start(cls, span: Span, event: Any, service: CIVisibility) -> None:
        pass

    @classmethod
    def tag_end(cls, span: Span, event: Any) -> None:
        pass


def _propagate_status(span: Span) -> None:
    status = span.get_tag(test.STATUS)
    parent = span._parent
    if not status:
        span._set_attribute(test.SUITE, test.Status.FAIL.value)
    elif parent is not None:
        parent_status = parent.get_tag(test.STATUS)
        # A failure is final, and a skipped child does not change the status set by another one
        if not parent_status or (parent_status != test.Status.FAIL.value and status != test.Status.SKIP.value):
            parent._set_attribute(test.STATUS, status)


def _tag_test_group(span: Span, service: CIVisibility) -> None:
    span._set_attribute(test.ITR_TEST_CODE_COVERAGE_ENABLED, _bool_tag(service._collect_coverage_enabled))
    if CIVisibility.test_skipping_enabled():
        span._set_attribute(test.ITR_TEST_SKIPPING_TYPE, TEST)
        for tag in (
            test.ITR_TEST_SKIPPING_TESTS_SKIPPED,
            test.ITR_DD_CI_ITR_TESTS_SKIPPED,
            test.ITR_FORCED_RUN,
            test.ITR_UNSKIPPABLE,
        ):
            span._set_attribute(tag, "false")


class TestSessionSubscriber(_TestOperationSubscriber):
    event_names = (TestSessionEvent.event_name,)
    event_type = SESSION_TYPE
    id_tag = SESSION_ID

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        # The first session of a framework is what enables CI Visibility
        if not CIVisibility.enabled:
            CIVisibility.enable(config=getattr(ddconfig, ctx.event.framework))
            service = CIVisibility._instance
            if service is not None and service._collect_coverage_enabled and not is_coverage_available():
                log.warning(
                    "CI Visibility code coverage tracking is enabled, but the `coverage` package is not installed. "
                    "To use code coverage tracking, please install `coverage` from https://pypi.org/project/coverage/"
                )
                service._collect_coverage_enabled = False
        super()._on_context_started(ctx)

    @classmethod
    def tag_start(cls, span: Span, event: TestSessionEvent, service: CIVisibility) -> None:
        span._set_attribute(test.COMMAND, event.name)
        service.set_test_session_name(test_command=event.name)
        _tag_test_group(span, service)
        if _is_coverage_invoked_by_coverage_run():
            patch_coverage()

    @classmethod
    def tag_end(cls, span: Span, event: TestSessionEvent) -> None:
        if CIVisibility.test_skipping_enabled():
            span._set_attribute(test.ITR_TEST_SKIPPING_COUNT, _skipped_tests)
        service = CIVisibility._instance
        if service is not None and service._collect_coverage_enabled and _module_has_dd_coverage_enabled(_coverage):
            _stop_coverage(_coverage)
        if _is_coverage_patched() and _is_coverage_invoked_by_coverage_run():
            run_coverage_report()
            _add_pct_covered_to_span(get_coverage_data(), span)
            unpatch_coverage()


class TestModuleSubscriber(_TestOperationSubscriber):
    event_names = (TestModuleEvent.event_name,)
    event_type = MODULE_TYPE
    id_tag = MODULE_ID

    @classmethod
    def tag_start(cls, span: Span, event: TestModuleEvent, service: CIVisibility) -> None:
        path = get_relative_or_absolute_path_for_path(event.path, os.getcwd()) if event.path else ""
        span._set_attribute(test.MODULE, event.name)
        span._set_attribute(test.MODULE_PATH, path)
        _tag_test_group(span, service)
        if CIVisibility.test_skipping_enabled():
            span._set_attribute(test.ITR_TEST_SKIPPING_COUNT, 0)


class TestSuiteSubscriber(_TestOperationSubscriber):
    event_names = (TestSuiteEvent.event_name,)
    event_type = SUITE_TYPE
    id_tag = SUITE_ID

    @classmethod
    def tag_start(cls, span: Span, event: TestSuiteEvent, service: CIVisibility) -> None:
        span._set_attribute(test.SUITE, event.name)


class TestCaseSubscriber(_TestOperationSubscriber):
    event_names = (TestCaseEvent.event_name,)
    event_type = SpanTypes.TEST

    @classmethod
    def tag_start(cls, span: Span, event: TestCaseEvent, service: CIVisibility) -> None:
        suite_name = span.get_tag(test.SUITE) or ""
        module_path = span.get_tag(test.MODULE_PATH) or ""
        span.resource = f"{suite_name}.{event.name}"
        span._set_attribute(test.NAME, event.name)
        span._set_attribute(test.STATUS, test.Status.FAIL.value)
        span._set_attribute(test.CLASS_HIERARCHY, suite_name)
        CIVisibility.set_codeowners_of(os.path.basename(module_path), span=span)
        _add_start_end_source_file_path_data_to_span(span, event.function, event.name, os.getcwd())

        if CIVisibility.test_skipping_enabled():
            _apply_test_skipping(span, event, service, module_path, suite_name)

        if cls._collects_coverage(event):
            if not _module_has_dd_coverage_enabled(_coverage, silent_mode=True):
                collector: Any = _start_coverage(os.getcwd())
                _coverage._dd_coverage = collector
            _switch_coverage_context(
                _coverage._dd_coverage, _generate_fully_qualified_test_name(module_path, suite_name, event.name)
            )

    @classmethod
    def tag_end(cls, span: Span, event: TestCaseEvent) -> None:
        if cls._collects_coverage(event):
            _report_coverage_to_span(_coverage._dd_coverage, span, os.getcwd())

    @staticmethod
    def _collects_coverage(event: TestCaseEvent) -> bool:
        service = CIVisibility._instance
        return (
            service is not None
            and service._collect_coverage_enabled
            and not event.marked_skipped
            and event.skip_reason is None
        )


def _apply_test_skipping(
    span: Span, event: TestCaseEvent, service: CIVisibility, module_path: str, suite_name: str
) -> None:
    global _skipped_tests

    suite = span._parent
    module = suite._parent if suite is not None else None
    session = module._parent if module is not None else None
    if module is None or session is None:
        return

    if ITR_CORRELATION_ID_TAG_NAME in service._itr_meta:
        span._set_attribute(ITR_CORRELATION_ID_TAG_NAME, service._itr_meta[ITR_CORRELATION_ID_TAG_NAME])

    unskippable = ITR_UNSKIPPABLE_REASON in event.unmet_skip_reasons
    if unskippable:
        for item in (span, module, session):
            item._set_attribute(test.ITR_UNSKIPPABLE, "true")

    if (
        not event.skippable
        or event.marked_skipped
        or not service._should_skip_path(f"{os.path.splitext(module_path)[0]}/{suite_name}", event.name)
    ):
        return

    if unskippable:
        for item in (span, module, session):
            item._set_attribute(test.ITR_FORCED_RUN, "true")
        return

    _skipped_tests += 1
    module._set_attribute(
        test.ITR_TEST_SKIPPING_COUNT, (module._get_numeric_attribute(test.ITR_TEST_SKIPPING_COUNT) or 0) + 1
    )
    for item in (module, session):
        item._set_attribute(test.ITR_TEST_SKIPPING_TESTS_SKIPPED, "true")
        item._set_attribute(test.ITR_DD_CI_ITR_TESTS_SKIPPED, "true")
    span._set_attribute(test.ITR_SKIPPED, "true")
    span._set_attribute(test.STATUS, test.Status.SKIP.value)
    span._set_attribute(test.SKIP_REASON, SKIPPED_BY_ITR_REASON)
    event.skip_reason = SKIPPED_BY_ITR_REASON


class TestResultSubscriber(Subscriber):
    event_names = (TestResultEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: TestResultEvent) -> None:
        span = _span(event_instance.context)
        if span is None:
            return
        status = event_instance.status
        if status in (test.Status.XFAIL, test.Status.XPASS):
            span._set_attribute(test.RESULT, status.value)
            if status is test.Status.XPASS:
                return
            # The expected failure makes the test pass
            failed = span.get_tag(test.STATUS) == test.Status.FAIL.value
            status = test.Status.PASS if failed else test.Status.FAIL
        span._set_attribute(test.STATUS, status.value)
        if event_instance.exc_info is not None:
            span.set_exc_info(*event_instance.exc_info)
        if status is test.Status.SKIP:
            span._set_attribute(test.SKIP_REASON, event_instance.skip_reason)


_SUBSCRIBERS = (
    TestSessionSubscriber,
    TestModuleSubscriber,
    TestSuiteSubscriber,
    TestCaseSubscriber,
    TestResultSubscriber,
)


def listen() -> None:
    # When something else already reports this process to CI Visibility, the framework must not report it again
    if CIVisibility.enabled:
        return
    for subscriber in _SUBSCRIBERS:
        subscriber.register()


def unlisten() -> None:
    # Without listeners, listen() left CI Visibility to what enabled it
    if not core.has_listeners(f"context.started.{TestSessionEvent.event_name}"):
        return
    for subscriber in _SUBSCRIBERS:
        subscriber.unregister()
    CIVisibility.disable()
