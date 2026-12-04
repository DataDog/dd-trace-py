"""Bridge: this module *is* ``_ddtrace_internal.wrapping``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import os
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterator as Iterator  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import FunctionType as FunctionType  # noqa: F401

    from _ddtrace_internal.assembly import Assembly as Assembly  # noqa: F401
    from _ddtrace_internal.compat import NEXT_PY_UNSUPPORTED_MSG as NEXT_PY_UNSUPPORTED_MSG  # noqa: F401
    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py  # noqa: F401
    from _ddtrace_internal.compat import is_supported_python_version as is_supported_python_version  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.threads import Lock as Lock  # noqa: F401
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code  # noqa: F401
    from _ddtrace_internal.wrapping import _CLOSURE as _CLOSURE  # noqa: F401
    from _ddtrace_internal.wrapping import _LINK_ATTR as _LINK_ATTR  # noqa: F401
    from _ddtrace_internal.wrapping import _RETIRED_ATTR as _RETIRED_ATTR  # noqa: F401
    from _ddtrace_internal.wrapping import _UPDATE_MAP_DEREF as _UPDATE_MAP_DEREF  # noqa: F401
    from _ddtrace_internal.wrapping import _UPDATE_MAP_FAST as _UPDATE_MAP_FAST  # noqa: F401
    from _ddtrace_internal.wrapping import CALL_RETURN as CALL_RETURN  # noqa: F401
    from _ddtrace_internal.wrapping import FIRSTLINENO_OFFSET as FIRSTLINENO_OFFSET  # noqa: F401
    from _ddtrace_internal.wrapping import HEAD as HEAD  # noqa: F401
    from _ddtrace_internal.wrapping import WrappedFunction as WrappedFunction  # noqa: F401
    from _ddtrace_internal.wrapping import Wrapper as Wrapper  # noqa: F401
    from _ddtrace_internal.wrapping import _add as _add  # noqa: F401
    from _ddtrace_internal.wrapping import _call_unwrapped as _call_unwrapped  # noqa: F401
    from _ddtrace_internal.wrapping import _code_to_fn as _code_to_fn  # noqa: F401
    from _ddtrace_internal.wrapping import _generate_update_map as _generate_update_map  # noqa: F401
    from _ddtrace_internal.wrapping import _get_link as _get_link  # noqa: F401
    from _ddtrace_internal.wrapping import _get_released_link_ref as _get_released_link_ref  # noqa: F401
    from _ddtrace_internal.wrapping import _IdentityWeakValueDictionary as _IdentityWeakValueDictionary  # noqa: F401
    from _ddtrace_internal.wrapping import _is_wrapper as _is_wrapper  # noqa: F401
    from _ddtrace_internal.wrapping import _layers as _layers  # noqa: F401
    from _ddtrace_internal.wrapping import _LinkRef as _LinkRef  # noqa: F401
    from _ddtrace_internal.wrapping import _load_closure as _load_closure  # noqa: F401
    from _ddtrace_internal.wrapping import _load_var as _load_var  # noqa: F401
    from _ddtrace_internal.wrapping import _release as _release  # noqa: F401
    from _ddtrace_internal.wrapping import _released_link_ref as _released_link_ref  # noqa: F401
    from _ddtrace_internal.wrapping import _retire as _retire  # noqa: F401
    from _ddtrace_internal.wrapping import _revive as _revive  # noqa: F401
    from _ddtrace_internal.wrapping import _set_link as _set_link  # noqa: F401
    from _ddtrace_internal.wrapping import _StrongLinkRef as _StrongLinkRef  # noqa: F401
    from _ddtrace_internal.wrapping import _unwrap_method as _unwrap_method  # noqa: F401
    from _ddtrace_internal.wrapping import _wrapped_lock as _wrapped_lock  # noqa: F401
    from _ddtrace_internal.wrapping import _WrappingLink as _WrappingLink  # noqa: F401
    from _ddtrace_internal.wrapping import generate_kwargs as generate_kwargs  # noqa: F401
    from _ddtrace_internal.wrapping import generate_posargs as generate_posargs  # noqa: F401
    from _ddtrace_internal.wrapping import get_function_code as get_function_code  # noqa: F401
    from _ddtrace_internal.wrapping import get_wrapped as get_wrapped  # noqa: F401
    from _ddtrace_internal.wrapping import is_wrapped as is_wrapped  # noqa: F401
    from _ddtrace_internal.wrapping import is_wrapped_with as is_wrapped_with  # noqa: F401
    from _ddtrace_internal.wrapping import link_function_to_code as link_function_to_code  # noqa: F401
    from _ddtrace_internal.wrapping import log as log  # noqa: F401
    from _ddtrace_internal.wrapping import set_function_code as set_function_code  # noqa: F401
    from _ddtrace_internal.wrapping import unwrap as unwrap  # noqa: F401
    from _ddtrace_internal.wrapping import wrap as wrap  # noqa: F401
    from _ddtrace_internal.wrapping import wrap_bytecode as wrap_bytecode  # noqa: F401
    from _ddtrace_internal.wrapping.asyncs import wrap_async as wrap_async  # noqa: F401
    from _ddtrace_internal.wrapping.generators import wrap_generator as wrap_generator  # noqa: F401
    from bytecode import Instr as Instr  # noqa: F401
else:
    _module = import_module("_ddtrace_internal.wrapping")
    # dd-trace-py keeps its own submodules in this package: keep them importable under its name.
    _module.__path__.append(os.path.dirname(__file__))
    sys.modules[__name__] = _module

    from ddtrace.internal._package_bridge import alias_submodules

    alias_submodules(__name__, "_ddtrace_internal.wrapping")
