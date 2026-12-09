"""Tests for IAST module patching functionality.

This module contains tests for the IAST module patching system, including tests for
IASTFunction and WrapFunctonsForIAST classes.
"""

import asyncio
from collections.abc import Awaitable
import sys
from types import ModuleType
from typing import Callable
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from ddtrace.appsec._iast._patch_modules import MODULES_TO_UNPATCH
from ddtrace.appsec._iast._patch_modules import IASTFunction
from ddtrace.appsec._iast._patch_modules import WrapFunctonsForIAST


@pytest.fixture
def mock_module():
    """Create a mock function for testing."""
    return MagicMock()


@pytest.fixture
def mock_hook():
    """Create a mock hook function for testing."""
    return MagicMock()


def _test_hook(
    wrapped: Callable[..., object], instance: object, args: tuple[object, ...], kwargs: dict[str, object]
) -> object:
    return wrapped(*args, **kwargs)


async def _test_async_hook(
    wrapped: Callable[..., Awaitable[object]],
    instance: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> object:
    return await wrapped(*args, **kwargs)


class TestIASTFunction:
    """Test cases for IASTFunction class."""

    def test_init(self):
        """Test IASTFunction initialization."""
        function = IASTFunction("test_module", "test_function", _test_hook)
        assert function.name == "test_module"
        assert function.function == "test_function"
        assert function.hook is _test_hook

    @patch("ddtrace.appsec._iast._patch_modules.try_wrap_function_wrapper")
    def test_patch_lazy(self, mock_wrap):
        """Test patch method with lazy patching."""
        function = IASTFunction("test_module", "test_function", _test_hook)
        result = function.patch()
        assert result is True
        mock_wrap.assert_called_once_with("test_module", "test_function", _test_hook)

    @patch("ddtrace.appsec._iast._patch_modules.try_unwrap")
    def test_unpatch(self, mock_unwrap):
        """Test unpatch method."""
        function = IASTFunction("test_module", "test_function", _test_hook)
        function.unpatch()
        mock_unwrap.assert_called_once_with("test_module", "test_function")

    def test_repr(self):
        """Test string representation."""
        function = IASTFunction("test_module", "test_function", _test_hook)
        expected = f"IASTFunction(name=test_module, function=test_function, hook={_test_hook})"
        assert repr(function) == expected


class TestWrapModulesForIAST:
    """Test cases for WrapFunctonsForIAST class."""

    @pytest.fixture
    def wrap_modules(self):
        """Create a WrapFunctonsForIAST instance for testing."""
        # MODULES_TO_UNPATCH is process-wide and the global IAST patch can fill it at any point,
        # so these tests assert on the entries they add rather than on its total size.
        MODULES_TO_UNPATCH.clear()
        wrap_modules = WrapFunctonsForIAST()
        yield wrap_modules
        wrap_modules.testing = True
        wrap_modules.testing_unpatch()

    def test_init(self, wrap_modules):
        """Test WrapFunctonsForIAST initialization."""
        assert isinstance(wrap_modules.functions, set)
        assert len(wrap_modules.functions) == 0

    def test_add_module(self, wrap_modules):
        """Test adding a function for lazy patching."""
        wrap_modules.wrap_function("test_add_module", "test_function", _test_hook)
        assert len(wrap_modules.functions) == 1
        function = next(iter(wrap_modules.functions))
        assert isinstance(function, IASTFunction)

    @patch("ddtrace.appsec._iast._patch_modules.IASTFunction.patch")
    def test_patch(self, mock_patch, wrap_modules):
        """Test patching all functions."""
        wrap_modules.wrap_function("test_patch", "test_function", _test_hook)
        mock_patch.return_value = True
        wrap_modules.patch()
        mock_patch.assert_called_once()

    @patch("ddtrace.appsec._iast._patch_modules.IASTFunction.patch")
    def test_patch_with_testing(self, mock_patch, wrap_modules):
        """Test patching in testing mode."""
        wrap_modules.testing = True
        wrap_modules.wrap_function("test_patch_with_testing", "test_function", _test_hook)
        mock_patch.return_value = True
        already_registered = set(MODULES_TO_UNPATCH)
        wrap_modules.patch()
        assert MODULES_TO_UNPATCH - already_registered == wrap_modules.functions

    @patch("ddtrace.appsec._iast._patch_modules.IASTFunction.unpatch")
    def test_testing_unpatch(self, mock_unpatch, wrap_modules):
        """Test unpatching in testing mode."""
        wrap_modules.testing = True
        wrap_modules.wrap_function("test_testing_unpatch", "test_function", _test_hook)
        already_registered = set(MODULES_TO_UNPATCH)
        wrap_modules.patch()
        assert MODULES_TO_UNPATCH - already_registered == wrap_modules.functions
        wrap_modules.testing_unpatch()
        assert mock_unpatch.call_count == len(already_registered) + 1
        assert len(MODULES_TO_UNPATCH) == 0

    @patch("ddtrace.appsec._iast._patch_modules.IASTFunction.unpatch")
    def test_testing_unpatch_without_testing(self, mock_unpatch, wrap_modules):
        """Test unpatching when not in testing mode."""
        wrap_modules.testing = False
        wrap_modules.wrap_function("test_module", "test_function", _test_hook)
        wrap_modules.patch()
        wrap_modules.testing_unpatch()
        mock_unpatch.assert_not_called()

    def test_wrap_before_runs_observer_and_preserves_return_value(self, wrap_modules):
        """wrap_before invokes the observer before the target and returns its result unchanged."""
        events: list[tuple[str, object]] = []
        module_name = "_dd_test_wrap_before_mod"
        mod = ModuleType(module_name)

        def target(x: int, *, mult: int = 1) -> int:
            events.append(("target", (x, mult)))
            return x * mult

        def before_hook(instance: object, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
            events.append(("before", (instance, args, kwargs)))

        mod.target = target
        sys.modules[module_name] = mod
        try:
            wrap_modules.testing = True
            wrap_modules.wrap_before(module_name, "target", before_hook)
            wrap_modules.patch()

            assert mod.target(3, mult=4) == 12
            assert events == [
                ("before", (None, (3,), {"mult": 4})),
                ("target", (3, 4)),
            ]
        finally:
            wrap_modules.testing_unpatch()
            sys.modules.pop(module_name, None)

    def test_wrap_after_runs_observer_with_result_and_skips_on_error(self, wrap_modules):
        """wrap_after observes the target result after execution and does not run when target raises."""
        events: list[tuple[str, object]] = []
        module_name = "_dd_test_wrap_after_mod"
        mod = ModuleType(module_name)

        def target(x: int) -> int:
            events.append(("target", x))
            if x < 0:
                raise ValueError("negative")
            return x + 1

        def after_hook(instance: object, args: tuple[object, ...], kwargs: dict[str, object], result: object) -> None:
            events.append(("after", (instance, args, kwargs, result)))

        mod.target = target
        sys.modules[module_name] = mod
        try:
            wrap_modules.testing = True
            wrap_modules.wrap_after(module_name, "target", after_hook)
            wrap_modules.patch()

            assert mod.target(5) == 6
            assert events == [
                ("target", 5),
                ("after", (None, (5,), {}, 6)),
            ]

            events.clear()
            with pytest.raises(ValueError, match="negative"):
                mod.target(-1)
            assert events == [("target", -1)]
        finally:
            wrap_modules.testing_unpatch()
            sys.modules.pop(module_name, None)

    def test_wrap_before_and_after_avoid_double_patching_same_hook(self, wrap_modules):
        """Re-applying wrap_before or wrap_after with the same hook does not double-wrap."""
        calls: list[str] = []
        module_name = "_dd_test_double_patch_mod"
        mod = ModuleType(module_name)

        def target(value: str) -> str:
            return value

        def before_hook(instance: object, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
            calls.append("before")

        def after_hook(instance: object, args: tuple[object, ...], kwargs: dict[str, object], result: object) -> None:
            calls.append("after")

        mod.target = target
        sys.modules[module_name] = mod
        try:
            wrap_modules.testing = True
            wrap_modules.wrap_before(module_name, "target", before_hook)
            wrap_modules.patch()

            second = WrapFunctonsForIAST()
            second.testing = True
            second.wrap_before(module_name, "target", before_hook)
            second.patch()

            assert mod.target("ok") == "ok"
            assert calls == ["before"]

            wrap_modules.testing_unpatch()
            calls.clear()

            third = WrapFunctonsForIAST()
            third.testing = True
            third.wrap_after(module_name, "target", after_hook)
            third.patch()

            fourth = WrapFunctonsForIAST()
            fourth.testing = True
            fourth.wrap_after(module_name, "target", after_hook)
            fourth.patch()

            assert mod.target("ok") == "ok"
            assert calls == ["after"]
        finally:
            wrap_modules.testing_unpatch()
            sys.modules.pop(module_name, None)

    def test_wrap_async_function(self, wrap_modules):
        """wrap_async_function wraps an async target with an async around-hook."""
        module_name = "_dd_test_wrap_async_mod"
        mod = ModuleType(module_name)

        async def target(value: str) -> str:
            return f"async:{value}"

        mod.target = target
        sys.modules[module_name] = mod
        try:
            wrap_modules.testing = True
            wrap_modules.wrap_async_function(module_name, "target", _test_async_hook)
            wrap_modules.patch()

            assert asyncio.run(mod.target("ok")) == "async:ok"
        finally:
            wrap_modules.testing_unpatch()
            sys.modules.pop(module_name, None)


def test_testing_unpatch_iast():
    """Test the _testing_unpatch_iast utility function."""
    with patch("ddtrace.appsec._iast._patch_modules.WrapFunctonsForIAST") as mock_wrap:
        from ddtrace.appsec._iast._patch_modules import _testing_unpatch_iast

        _testing_unpatch_iast()
        mock_wrap.return_value.testing_unpatch.assert_called_once()


def test_patch_iast_registers_pymysql_connection_underscore_escape_string() -> None:
    """PyMySQL 1.2.1 dropped Connection.escape_string; IAST must wrap _escape_string."""
    recorded: list[tuple[str, str]] = []

    class RecordingWrap:
        def wrap_function(self, name: str, function: str, hook: object) -> None:
            recorded.append((name, function))

        def patch(self) -> None:
            return None

    with patch("ddtrace.appsec._iast.main.WrapFunctonsForIAST", return_value=RecordingWrap()):
        with patch("ddtrace.appsec._iast.main.json_tainting_patch"):
            with patch("ddtrace.appsec._iast.main._apply_custom_security_controls"):
                with patch("ddtrace.appsec._iast.main.asm_config") as cfg:
                    cfg._iast_sink_points_enabled = False
                    cfg._iast_propagation_enabled = True
                    from ddtrace.appsec._iast.main import patch_iast

                    patch_iast()

    assert ("pymysql.connections", "Connection._escape_string") in recorded
