from __future__ import annotations

import json
import logging
import re
import typing as t

import pytest

from ddtrace.internal.logger import logger_name
from ddtrace.testing.internal.test_data import ModuleRef
from ddtrace.testing.internal.test_data import SuiteRef
from ddtrace.testing.internal.test_data import TestRef


log = logging.getLogger(logger_name(__name__))

_NODEID_REGEX = re.compile("^(((?P<module>.*)/)?(?P<suite>[^/]*?))::(?P<name>.*?)$", re.DOTALL)
_CACHED_TEST_REF_ATTR = "_ddtrace_test_ref"
_CACHED_HAS_CUSTOM_NAME_HOOKS_ATTR = "_ddtrace_has_custom_name_hooks"
ITR_UNSKIPPABLE_REASON = "datadog_itr_unskippable"


def _hook_has_impls(hookcaller: t.Any) -> bool:
    get_hookimpls = getattr(hookcaller, "get_hookimpls", None)
    if get_hookimpls is None:
        return True
    return bool(get_hookimpls())


def _has_custom_name_hooks(config: pytest.Config) -> bool:
    cached = getattr(config, _CACHED_HAS_CUSTOM_NAME_HOOKS_ATTR, None)
    if cached is not None:
        return t.cast(bool, cached)

    hook = config.hook
    has_hooks = any(
        (
            _hook_has_impls(hook.pytest_ddtrace_get_item_module_name),
            _hook_has_impls(hook.pytest_ddtrace_get_item_suite_name),
            _hook_has_impls(hook.pytest_ddtrace_get_item_test_name),
        )
    )
    setattr(config, _CACHED_HAS_CUSTOM_NAME_HOOKS_ATTR, has_hooks)
    return has_hooks


def nodeid_to_names(nodeid: str) -> tuple[str, str, str]:
    matches = _NODEID_REGEX.match(nodeid)

    if matches:
        module_raw = matches.group("module") or ""
        module = module_raw.replace("/", ".") if module_raw else ""
        suite = matches.group("suite") or ""
        test = matches.group("name") or ""

    else:
        # Fallback to considering the whole nodeid as the test name.
        module = "unknown_module"
        suite = "unknown_suite"
        test = nodeid

    return module, suite, test


def item_to_test_ref(item: pytest.Item) -> TestRef:
    cached_test_ref = getattr(item, _CACHED_TEST_REF_ATTR, None)
    if cached_test_ref is not None:
        return t.cast(TestRef, cached_test_ref)

    default_module, default_suite, default_test = nodeid_to_names(item.nodeid)

    if _has_custom_name_hooks(item.config):
        custom_module = item.config.hook.pytest_ddtrace_get_item_module_name(item=item)
        custom_suite = item.config.hook.pytest_ddtrace_get_item_suite_name(item=item)
        custom_test = item.config.hook.pytest_ddtrace_get_item_test_name(item=item)
    else:
        custom_module = custom_suite = custom_test = None

    module_ref = ModuleRef(custom_module or default_module)
    suite_ref = SuiteRef(module_ref, custom_suite or default_suite)
    test_ref = TestRef(suite_ref, custom_test or default_test)
    setattr(item, _CACHED_TEST_REF_ATTR, test_ref)

    return test_ref


def _is_set(value: t.Any) -> bool:
    # Exact types only, because a subclass can override __repr__. Comparing by identity never hashes the class.
    return type(value) is set or type(value) is frozenset


def _encode_test_parameter(parameter: t.Any) -> str:
    # The iteration order of a set depends on the string hash seed, so it changes from one process to the next.
    # Sets, and sets directly inside a list or tuple, are written with their elements sorted by their text,
    # because elements of different types can't be compared. Set elements are copied first, as repr does, because
    # the repr of an element can change the set, and a set raises if it changes during iteration.
    kind = type(parameter)
    if _is_set(parameter) and parameter:
        elements = ", ".join(sorted(_encode_test_parameter(element) for element in list(parameter)))
        return ("{%s}" if kind is set else "frozenset({%s})") % elements
    if (kind is list or kind is tuple) and any(_is_set(element) for element in parameter):
        items = [_encode_test_parameter(item) if _is_set(item) else repr(item) for item in parameter]
        param_repr = ("[%s]" if kind is list else "(%s,)" if len(items) == 1 else "(%s)") % ", ".join(items)
    else:
        param_repr = repr(parameter)
    # if the representation includes an id() we'll remove it
    # because it isn't constant across executions
    return re.sub(r" at 0[xX][0-9a-fA-F]+", "", param_repr)


def _get_test_parameters_json(item: pytest.Item) -> t.Optional[str]:
    # item.callspec is a private pytest object (_pytest.python.CallSpec, renamed from
    # CallSpec2 in pytest 9.2); keep the annotation version-agnostic since we support >= 6.0.
    callspec: t.Any = getattr(item, "callspec", None)

    if callspec is None:
        return None

    parameters: dict[str, dict[str, str]] = {"arguments": {}, "metadata": {}}
    for param_name, param_val in item.callspec.params.items():
        try:
            parameters["arguments"][param_name] = _encode_test_parameter(param_val)
        except Exception:
            parameters["arguments"][param_name] = "Could not encode"
            log.warning("Failed to encode %r", param_name, exc_info=True)

    try:
        return json.dumps(parameters, sort_keys=True)
    except TypeError:
        log.warning("Failed to serialize parameters for test %s", item, exc_info=True)
        return None


def _get_skipif_condition(marker: pytest.Mark) -> t.Any:
    # DEV: pytest allows the condition to be a string to be evaluated. We currently don't support this.
    if marker.args:
        condition = marker.args[0]
    elif marker.kwargs:
        condition = marker.kwargs.get("condition")
    else:
        condition = True  # `skipif` with no condition is equivalent to plain `skip`.

    return condition


def _is_test_unskippable(item: pytest.Item) -> bool:
    return any(
        (_get_skipif_condition(marker) is False and marker.kwargs.get("reason") == ITR_UNSKIPPABLE_REASON)
        for marker in item.iter_markers(name="skipif")
    )
