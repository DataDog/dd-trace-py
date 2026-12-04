"""Bridge: this module *is* ``_ddtrace_internal.settings.env``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterable as Iterable  # noqa: F401
    from collections.abc import Iterator as Iterator  # noqa: F401
    from collections.abc import Mapping as Mapping  # noqa: F401
    from collections.abc import MutableMapping as MutableMapping  # noqa: F401
    from collections.abc import Sequence as Sequence  # noqa: F401
    from types import MappingProxyType as MappingProxyType  # noqa: F401

    from _ddtrace_internal.settings.env import EnvConfig as EnvConfig  # noqa: F401
    from _ddtrace_internal.settings.env import _get_env_value as _get_env_value  # noqa: F401
    from _ddtrace_internal.settings.env import _Registry as _Registry  # noqa: F401
    from _ddtrace_internal.settings.env import _registry as _registry  # noqa: F401
    from _ddtrace_internal.settings.env import _validate_key as _validate_key  # noqa: F401
    from _ddtrace_internal.settings.env import _warned_keys as _warned_keys  # noqa: F401
    from _ddtrace_internal.settings.env import dd_environ as dd_environ  # noqa: F401
    from _ddtrace_internal.settings.env import get_aliases as get_aliases  # noqa: F401
    from _ddtrace_internal.settings.env import is_reportable as is_reportable  # noqa: F401
    from _ddtrace_internal.settings.env import is_sensitive as is_sensitive  # noqa: F401
    from _ddtrace_internal.settings.env import logger as logger  # noqa: F401
    from _ddtrace_internal.settings.env import (
        register_supported_configurations as register_supported_configurations,  # noqa: F401
    )
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings.env")
