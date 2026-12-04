"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest.bdd``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_testing.internal.pytest._protocols import TestOptPluginProtocol as TestOptPluginProtocol  # noqa: F401
    from _ddtrace_testing.internal.pytest.bdd import FRAMEWORK as FRAMEWORK  # noqa: F401
    from _ddtrace_testing.internal.pytest.bdd import STEP_KIND as STEP_KIND  # noqa: F401
    from _ddtrace_testing.internal.pytest.bdd import BddTestOptPlugin as BddTestOptPlugin  # noqa: F401
    from _ddtrace_testing.internal.pytest.bdd import _extract_step_func_args as _extract_step_func_args  # noqa: F401
    from _ddtrace_testing.internal.pytest.bdd import _get_step_func_args_json as _get_step_func_args_json  # noqa: F401
    from _ddtrace_testing.internal.pytest.bdd import log as log  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import item_to_test_ref as item_to_test_ref  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import get_tracer as get_tracer  # noqa: F401
    from pytest import FixtureRequest as FixtureRequest  # noqa: F401
    from pytest_bdd.parser import Feature as Feature  # noqa: F401
    from pytest_bdd.parser import Scenario as Scenario  # noqa: F401
    from pytest_bdd.parser import Step as Step  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest.bdd")
