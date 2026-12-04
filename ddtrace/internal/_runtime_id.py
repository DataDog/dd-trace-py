"""Bridge: this module *is* ``_ddtrace_internal._runtime_id``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal._runtime_id import _ANCESTOR_RUNTIME_ID as _ANCESTOR_RUNTIME_ID  # noqa: F401
    from _ddtrace_internal._runtime_id import _ENV_PARENT_SESSION_ID as _ENV_PARENT_SESSION_ID  # noqa: F401
    from _ddtrace_internal._runtime_id import _ENV_ROOT_SESSION_ID as _ENV_ROOT_SESSION_ID  # noqa: F401
    from _ddtrace_internal._runtime_id import (
        _IDENTITY_REFRESH_HOOK_REFRESH_LOCK as _IDENTITY_REFRESH_HOOK_REFRESH_LOCK,  # noqa: F401
    )
    from _ddtrace_internal._runtime_id import (
        _IDENTITY_REFRESH_HOOK_REFRESHED as _IDENTITY_REFRESH_HOOK_REFRESHED,  # noqa: F401
    )
    from _ddtrace_internal._runtime_id import _ON_RUNTIME_ID_CHANGE as _ON_RUNTIME_ID_CHANGE  # noqa: F401
    from _ddtrace_internal._runtime_id import _ON_RUNTIME_IDENTITY_REFRESH as _ON_RUNTIME_IDENTITY_REFRESH  # noqa: F401
    from _ddtrace_internal._runtime_id import _PARENT_RUNTIME_ID as _PARENT_RUNTIME_ID  # noqa: F401
    from _ddtrace_internal._runtime_id import _RUNTIME_ID as _RUNTIME_ID  # noqa: F401
    from _ddtrace_internal._runtime_id import _generate_runtime_id as _generate_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import _notify_runtime_id_callbacks as _notify_runtime_id_callbacks  # noqa: F401
    from _ddtrace_internal._runtime_id import (
        _notify_runtime_identity_refresh_callbacks as _notify_runtime_identity_refresh_callbacks,
    )  # noqa: F401
    from _ddtrace_internal._runtime_id import _refresh_runtime_id as _refresh_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import _set_runtime_id as _set_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import get_ancestor_runtime_id as get_ancestor_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import get_parent_runtime_id as get_parent_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import get_process_role as get_process_role  # noqa: F401
    from _ddtrace_internal._runtime_id import get_runtime_id as get_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import get_runtime_propagation_envs as get_runtime_propagation_envs  # noqa: F401
    from _ddtrace_internal._runtime_id import log as log  # noqa: F401
    from _ddtrace_internal._runtime_id import maybe_refresh_identity as maybe_refresh_identity  # noqa: F401
    from _ddtrace_internal._runtime_id import on_runtime_id_change as on_runtime_id_change  # noqa: F401
    from _ddtrace_internal._runtime_id import on_runtime_identity_refresh as on_runtime_identity_refresh  # noqa: F401
    from _ddtrace_internal._runtime_id import refresh_identity as refresh_identity  # noqa: F401
    from _ddtrace_internal._runtime_id import (
        remove_runtime_identity_refresh as remove_runtime_identity_refresh,  # noqa: F401
    )
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.serverless import MICROVM_RUN_HOOK_METHOD as MICROVM_RUN_HOOK_METHOD  # noqa: F401
    from _ddtrace_internal.serverless import MICROVM_RUN_HOOK_PATH as MICROVM_RUN_HOOK_PATH  # noqa: F401
    from _ddtrace_internal.serverless import in_aws_lambda_microvm as in_aws_lambda_microvm  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal._runtime_id")
