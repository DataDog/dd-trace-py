"""Lifecycle of a test run, as reported by any test framework.

A session contains modules, which contain suites, which contain test cases. Each level is a context that stays open
while its children run. Every event names the context of its parent, since the levels of a run do not have to be nested
calls.
"""

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any
from typing import Optional

from ddtrace.ext.test import Status
from ddtrace.internal import core
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


@dataclass
class TestOperationEvent(Event):
    """One level of a test run."""

    framework: str = event_field()
    framework_version: str = event_field()
    operation_name: str = event_field()
    name: str = event_field()
    parent: Optional[core.ExecutionContext["TestOperationEvent"]] = event_field(default=None)


@dataclass
class TestSessionEvent(TestOperationEvent):
    """A run of the test framework, named after the command that started it."""

    event_name = "test.session"


@dataclass
class TestModuleEvent(TestOperationEvent):
    event_name = "test.module"

    # The file of the module, empty when it has none.
    path: str = event_field(default="")


@dataclass
class TestSuiteEvent(TestOperationEvent):
    event_name = "test.suite"


@dataclass
class TestCaseEvent(TestOperationEvent):
    event_name = "test.case"

    function: Optional[Callable[..., Any]] = event_field(default=None)
    # The test itself asks to be skipped.
    marked_skipped: bool = event_field(default=False)
    # The reasons of the conditional skips whose condition is not met. Frameworks accept any object as a reason.
    unmet_skip_reasons: Sequence[Any] = event_field(default=())
    # Whether the framework can skip the test for a product, which asks for it with skip_reason.
    skippable: bool = event_field(default=False)
    skip_reason: Optional[str] = event_field(default=None)


@dataclass
class TestResultEvent(Event):
    """The framework reported the result of a running test case."""

    event_name = "test.result"

    context: core.ExecutionContext[TestCaseEvent]
    status: Status
    exc_info: Optional[tuple[type[BaseException], BaseException, Optional[TracebackType]]] = None
    # Frameworks accept any object as the reason.
    skip_reason: Any = None
