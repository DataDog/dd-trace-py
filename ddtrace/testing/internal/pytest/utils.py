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


_ADDRESS_REGEX = re.compile(r" at 0[xX][0-9a-fA-F]+")
# The containers whose repr is rebuilt so that the elements of sets in them are written in a fixed order,
# each with the text repr writes for it when it contains itself.
_RECURSIVE_REPR: dict[type, str] = {
    list: "[...]",
    tuple: "(...)",
    dict: "{...}",
    set: "set(...)",
    frozenset: "frozenset(...)",
}
# Values nested deeper than this keep their plain repr.
_MAX_CANONICAL_REPR_DEPTH = 100


def _remove_addresses(text: str) -> str:
    # A repr can include an id(), which isn't constant across executions.
    return _ADDRESS_REGEX.sub("", text)


def _encode_test_parameter(parameter: t.Any) -> str:
    return _remove_addresses(_canonical_repr(parameter, set(), 0))


def _canonical_repr(value: t.Any, active: set[int], depth: int) -> str:
    """Return the repr of the value, with the elements of every set and frozenset in it sorted.

    The repr of a set follows its iteration order, which depends on the string hash seed, so it
    changes from one process to the next. Elements are sorted by their own text, without addresses,
    because elements of different types can't be compared. Any other value gets the text that repr
    gives it. Only exact built-in containers are rebuilt, because subclasses can override __repr__.
    """
    kind = type(value)
    # Compare by identity: a membership test would hash the class, which fails for a metaclass that defines
    # __eq__ without __hash__.
    if all(kind is not container for container in _RECURSIVE_REPR) or depth >= _MAX_CANONICAL_REPR_DEPTH:
        return repr(value)
    if id(value) in active:
        return _RECURSIVE_REPR[kind]

    active.add(id(value))
    try:
        if kind is dict:
            items = (
                _canonical_repr(key, active, depth + 1) + ": " + _canonical_repr(item, active, depth + 1)
                for key, item in value.items()
            )
            return "{" + ", ".join(items) + "}"

        elements = [_canonical_repr(element, active, depth + 1) for element in value]
        if kind is list:
            return "[" + ", ".join(elements) + "]"
        if kind is tuple:
            return "(" + ", ".join(elements) + (",)" if len(elements) == 1 else ")")

        if not elements:
            return kind.__name__ + "()"
        elements.sort(key=_remove_addresses)
        if kind is set:
            return "{" + ", ".join(elements) + "}"
        return "frozenset({" + ", ".join(elements) + "})"
    finally:
        active.discard(id(value))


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
