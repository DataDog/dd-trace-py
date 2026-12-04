"""Bridge: this module *is* ``_ddtrace_testing.internal.test_data``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import defaultdict as defaultdict  # noqa: F401
    from dataclasses import dataclass as dataclass  # noqa: F401
    from enum import Enum as Enum  # noqa: F401
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.utils.time import Time as Time  # noqa: F401
    from _ddtrace_testing.internal._protocols import TestRunProtocol as TestRunProtocol  # noqa: F401
    from _ddtrace_testing.internal.constants import DEFAULT_SERVICE_NAME as DEFAULT_SERVICE_NAME  # noqa: F401
    from _ddtrace_testing.internal.constants import TAG_TRUE as TAG_TRUE  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.telemetry import EventType as EventType  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.test_data import ModuleRef as ModuleRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TChildClass as TChildClass  # noqa: F401
    from _ddtrace_testing.internal.test_data import Test as Test  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestItem as TestItem  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestModule as TestModule  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRun as TestRun  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSession as TestSession  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestStatus as TestStatus  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSuite as TestSuite  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestType as TestType  # noqa: F401
    from _ddtrace_testing.internal.test_data import TParentClass as TParentClass  # noqa: F401
    from _ddtrace_testing.internal.test_data import (
        _itr_test_skipping_enabled_tag_value as _itr_test_skipping_enabled_tag_value,
    )  # noqa: F401
    from _ddtrace_testing.internal.utils import TestContext as TestContext  # noqa: F401
    from _ddtrace_testing.internal.utils import _gen_item_id as _gen_item_id  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.test_data")
