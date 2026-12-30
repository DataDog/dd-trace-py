from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
import inspect
import os
import platform
from types import MethodType
from typing import Any
from typing import Optional
import unittest

import wrapt

from ddtrace import config
from ddtrace.contrib.internal.unittest.constants import FRAMEWORK
from ddtrace.contrib.internal.unittest.constants import MODULE_OPERATION_NAME
from ddtrace.contrib.internal.unittest.constants import SESSION_OPERATION_NAME
from ddtrace.contrib.internal.unittest.constants import SUITE_OPERATION_NAME
from ddtrace.ext.test import Status
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.core.events.testing import TestCaseEvent
from ddtrace.internal.core.events.testing import TestModuleEvent
from ddtrace.internal.core.events.testing import TestResultEvent
from ddtrace.internal.core.events.testing import TestSessionEvent
from ddtrace.internal.core.events.testing import TestSuiteEvent
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap as _u


# unittest default settings
config._add(
    "unittest",
    dict(
        _default_service="unittest",
        operation_name=env.get("DD_UNITTEST_OPERATION_NAME", default="unittest.test"),
        strict_naming=asbool(env.get("DD_CIVISIBILITY_UNITTEST_STRICT_NAMING", default=True)),
    ),
)

_COMMAND = "python -m unittest"
_FRAMEWORK: dict[str, Any] = {"framework": FRAMEWORK, "framework_version": platform.python_version()}


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"unittest": "*"}


def _start_context(event: core.EventType) -> core.ExecutionContext[core.EventType]:
    """Start a context that stays open after this call. Its owner ends it with dispatch_ended_event()."""
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        return ctx


@dataclass
class _TestGroup:
    """A module or suite. unittest does not report their boundaries, so they end with their last discovered child."""

    remaining: int = 0
    context: Optional[core.ExecutionContext[Any]] = None

    def end(self) -> None:
        if self.context is not None:
            self.context.dispatch_ended_event()


@dataclass
class _TestSession:
    context: Optional[core.ExecutionContext[TestSessionEvent]] = None
    # Runners can be nested, the session ends with the last one
    open_runners: int = 0
    modules: dict[str, _TestGroup] = field(default_factory=dict)
    suites: dict[tuple[str, str], _TestGroup] = field(default_factory=dict)

    def start(self, command: str) -> None:
        self.context = _start_context(
            TestSessionEvent(name=command, operation_name=SESSION_OPERATION_NAME, **_FRAMEWORK)
        )

    def discover(self, tests: Any) -> None:
        if not hasattr(tests, "__iter__"):
            return
        for item in tests:
            if not _is_test(item):
                self.discover(item)
                continue
            path = _module_path(item)
            module = self.modules.setdefault(path, _TestGroup())
            suite_key = (path, type(item).__name__)
            if suite_key not in self.suites:
                self.suites[suite_key] = _TestGroup()
                module.remaining += 1
            self.suites[suite_key].remaining += 1

    def close_runner(self) -> None:
        self.open_runners -= 1
        if self.open_runners == 0:
            self.end()

    def end(self) -> None:
        global _session

        for group in (*self.suites.values(), *self.modules.values()):
            group.end()
        if self.context is not None:
            self.context.dispatch_ended_event()
        _session = None


_session: Optional[_TestSession] = None
# Reasons of the skipIf decorators whose condition is false, by file, class and test
_unmet_skip_reasons: dict[tuple[str, str, str], list[Any]] = {}
# The command line entry point runs its own TextTestRunner, which is not another session
_started_by_cli = False


def _is_test(item: Any) -> bool:
    return hasattr(item, "_testMethodName") and (
        not config.unittest.strict_naming or item._testMethodName.startswith("test")
    )


def _module_path(item: unittest.TestCase) -> str:
    try:
        return inspect.getfile(type(item))
    except (TypeError, OSError):
        # The class was not defined in a file
        return ""


def _has_product() -> bool:
    return core.has_listeners(f"context.started.{TestSessionEvent.event_name}")


def _traced_cli_run(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    global _session, _started_by_cli

    if not _has_product():
        return wrapped(*args, **kwargs)

    _started_by_cli = True
    session = _session = _session or _TestSession()
    for parent_suite in instance.test._tests:
        for suite in getattr(parent_suite, "_tests", ()):
            session.discover(suite)
    session.start(getattr(instance, "progName", _COMMAND))
    try:
        return wrapped(*args, **kwargs)
    except SystemExit:
        if _session is session:
            session.end()
        raise


def _traced_runner_run(
    wrapped: Callable[..., Any], instance: unittest.TextTestRunner, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    global _session

    if _started_by_cli or not _has_product():
        return wrapped(*args, **kwargs)

    if _session is None:
        _session = _TestSession()
        _session.start(_COMMAND)
    session = _session
    session.open_runners += 1
    try:
        result = wrapped(*args, **kwargs)
    except SystemExit:
        session.close_runner()
        raise
    session.close_runner()
    return result


def _traced_suite_run(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    if _session is not None and not _started_by_cli and isinstance(wrapped, MethodType):
        _session.discover(instance._tests)
    return wrapped(*args, **kwargs)


def _traced_test_run(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    session = _session
    if session is None or kwargs or not _is_test(instance):
        return wrapped(*args, **kwargs)

    path, suite_name = _module_path(instance), type(instance).__name__
    module = session.modules.get(path)
    suite = session.suites.get((path, suite_name))
    if module is None or suite is None:
        # Not part of what the session discovered, for example a test that runs another one
        return wrapped(*args, **kwargs)

    if module.context is None:
        module.context = _start_context(
            TestModuleEvent(
                name=type(instance).__module__,
                operation_name=MODULE_OPERATION_NAME,
                parent=session.context,
                path=path,
                **_FRAMEWORK,
            )
        )
    if suite.context is None:
        suite.context = _start_context(
            TestSuiteEvent(name=suite_name, operation_name=SUITE_OPERATION_NAME, parent=module.context, **_FRAMEWORK)
        )

    function = getattr(instance, instance._testMethodName, None)
    event = TestCaseEvent(
        name=instance._testMethodName,
        operation_name=config.unittest.operation_name,
        parent=suite.context,
        function=function,
        marked_skipped=bool(
            getattr(type(instance), "__unittest_skip__", False) or getattr(function, "__unittest_skip__", False)
        ),
        unmet_skip_reasons=_unmet_skip_reasons.get((os.path.abspath(path), suite_name, instance._testMethodName), ()),
        # Skipping needs the result object of the runner
        skippable=bool(args),
        **_FRAMEWORK,
    )
    with core.context_with_event(event) as ctx:
        instance._datadog_context = ctx
        if event.skip_reason is None:
            result = wrapped(*args, **kwargs)
        else:
            result = args[0]
            result.startTest(instance)
            result.addSkip(instance, event.skip_reason)
            result.stopTest(instance)

    suite.remaining -= 1
    if suite.remaining == 0:
        module.remaining -= 1
        suite.end()
    if module.remaining == 0:
        module.end()
    return result


def _traced_result(status: Status) -> Callable[..., Any]:
    def _add_result(
        wrapped: Callable[..., Any], instance: unittest.TextTestResult, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        context = getattr(args[0], "_datadog_context", None) if args else None
        if context is not None:
            detail = args[1] if len(args) > 1 else None
            core.dispatch_event(
                TestResultEvent(
                    context=context,
                    status=status,
                    exc_info=detail if status is Status.FAIL else None,
                    skip_reason=detail if status is Status.SKIP else None,
                )
            )
        return wrapped(*args, **kwargs)

    return _add_result


def _traced_skip_if(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Callable[[Any], Any]:
    decorator = wrapped(*args, **kwargs)
    condition = args[0] if args else kwargs.get("condition")
    reason = args[1] if len(args) > 1 else kwargs.get("reason")
    if condition is not False:
        return decorator

    def _keep_reason(item: Any) -> Any:
        if inspect.isfunction(item):
            class_name = item.__qualname__.split(".")[0]
            key = (os.path.abspath(item.__code__.co_filename), class_name, item.__name__)
            _unmet_skip_reasons.setdefault(key, []).append(reason)
        return decorator(item)

    return _keep_reason


_WRAPPERS: tuple[tuple[Any, str, Callable[..., Any]], ...] = (
    (unittest.TextTestResult, "addSuccess", _traced_result(Status.PASS)),
    (unittest.TextTestResult, "addFailure", _traced_result(Status.FAIL)),
    (unittest.TextTestResult, "addError", _traced_result(Status.FAIL)),
    (unittest.TextTestResult, "addSkip", _traced_result(Status.SKIP)),
    (unittest.TextTestResult, "addExpectedFailure", _traced_result(Status.XFAIL)),
    (unittest.TextTestResult, "addUnexpectedSuccess", _traced_result(Status.XPASS)),
    (unittest, "skipIf", _traced_skip_if),
    (unittest.TestCase, "run", _traced_test_run),
    (unittest.TestSuite, "run", _traced_suite_run),
    (unittest.TextTestRunner, "run", _traced_runner_run),
    (unittest.TestProgram, "runTests", _traced_cli_run),
)


def patch() -> None:
    """Patch the instrumented methods from unittest."""
    # Also when unittest is patched already, a product that was busy the first time can take part now
    integration_hooks.on_patch("unittest")

    if getattr(unittest, "_datadog_patch", False):
        return
    unittest._datadog_patch = True  # type: ignore[attr-defined]

    for owner, name, wrapper in _WRAPPERS:
        wrapt.wrap_function_wrapper(owner, name, wrapper)


def unpatch() -> None:
    """Undo patched instrumented methods from unittest."""
    if not getattr(unittest, "_datadog_patch", False):
        return
    unittest._datadog_patch = False  # type: ignore[attr-defined]

    for owner, name, _ in _WRAPPERS:
        _u(owner, name)
    integration_hooks.on_unpatch("unittest")
