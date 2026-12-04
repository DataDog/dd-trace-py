"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest.utils``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import (
        _CACHED_HAS_CUSTOM_NAME_HOOKS_ATTR as _CACHED_HAS_CUSTOM_NAME_HOOKS_ATTR,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import _CACHED_TEST_REF_ATTR as _CACHED_TEST_REF_ATTR  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import _NODEID_REGEX as _NODEID_REGEX  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import _encode_test_parameter as _encode_test_parameter  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import (
        _get_test_parameters_json as _get_test_parameters_json,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.utils import _has_custom_name_hooks as _has_custom_name_hooks  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import _hook_has_impls as _hook_has_impls  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import item_to_test_ref as item_to_test_ref  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import log as log  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import nodeid_to_names as nodeid_to_names  # noqa: F401
    from _ddtrace_testing.internal.test_data import ModuleRef as ModuleRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest.utils")
