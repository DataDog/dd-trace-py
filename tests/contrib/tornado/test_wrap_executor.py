import asyncio
import contextlib
from functools import partial

import pytest

from ddtrace import config
from ddtrace.contrib.internal.tornado.decorators import wrap_executor
from ddtrace.trace import tracer


class CallbackOnlyFuture:
    def __init__(self):
        self._callbacks = []

    def add_done_callback(self, callback):
        self._callbacks.append(callback)

    def finish(self):
        for callback in self._callbacks:
            callback(self)


class ExcInfoFuture(CallbackOnlyFuture):
    def __init__(self, exc_info):
        super().__init__()
        self._exc_info = exc_info

    def exc_info(self):
        return self._exc_info


class ExceptionInfoFuture(ExcInfoFuture):
    exc_info = None

    def exception(self):
        return self._exc_info[1]

    def exception_info(self):
        return self._exc_info[1:]


def _wrap(future):
    return wrap_executor(tracer, lambda: future, (), {}, "tornado.executor")


def _raised(error):
    with contextlib.suppress(type(error)):
        raise error
    return error


@pytest.mark.parametrize(
    "error", (None, ValueError("failed"), KeyboardInterrupt()), ids=("result", "error", "interrupt")
)
def test_function_without_a_future(test_spans, error):
    def function():
        if error is not None:
            raise error
        return "result"

    expected = (0, None)
    if error is None:
        assert wrap_executor(tracer, function, (), {}, "tornado.executor") == "result"
    else:
        with pytest.raises(type(error)):
            wrap_executor(tracer, function, (), {}, "tornado.executor")
        expected = (1, f"builtins.{type(error).__name__}")
    (span,) = test_spans.pop()
    assert (span.error, span.get_tag("error.type")) == expected


@pytest.mark.parametrize("changed_service", (None, "changed"))
def test_service_and_version(test_spans, monkeypatch, changed_service):
    monkeypatch.setattr(config, "service", "app")
    monkeypatch.setattr(config, "version", "1.2")

    def function():
        if changed_service:
            tracer.current_span().service = changed_service

    with tracer.trace("parent"):
        wrap_executor(tracer, function, (), {}, "tornado.executor", service="executor")
    _, span = test_spans.pop()
    # The span starts in the service of its parent, which gives it the version tag.
    assert (span.service, span.get_tag("version")) == (changed_service or "executor", "1.2")


def test_future_with_only_a_callback(test_spans):
    future = CallbackOnlyFuture()
    assert _wrap(future) is future
    assert test_spans.pop() == []
    future.finish()
    (span,) = test_spans.pop()
    assert (span.error, span.get_tag("error.type")) == (0, None)


@pytest.mark.parametrize("future_class", (ExcInfoFuture, ExceptionInfoFuture))
def test_future_with_exception_details(test_spans, future_class):
    error = _raised(ValueError("failed"))
    future = _wrap(future_class((ValueError, error, error.__traceback__)))
    future.finish()
    (span,) = test_spans.pop()
    assert (span.error, span.get_tag("error.type")) == (1, "builtins.ValueError")


@pytest.mark.parametrize(
    "make_error,expected",
    (
        (partial(_raised, ValueError("failed")), (1, "builtins.ValueError")),
        # An exception that the application only stores is not an error of the operation.
        (partial(ValueError, "failed"), (0, None)),
    ),
    ids=("raised", "stored"),
)
def test_asyncio_future(test_spans, make_error, expected):
    async def run():
        future = _wrap(asyncio.get_running_loop().create_future())
        future.set_exception(make_error())
        await asyncio.sleep(0)

    asyncio.run(run())
    (span,) = test_spans.pop()
    assert (span.error, span.get_tag("error.type")) == expected
