"""Keep the legacy import path for :mod:`_ddtrace_internal._runtime_id`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import logging as logging
    import typing as t  # noqa: F401
    import uuid as uuid

    from _ddtrace_internal._runtime_id import _ANCESTOR_RUNTIME_ID as _ANCESTOR_RUNTIME_ID
    from _ddtrace_internal._runtime_id import _ENV_PARENT_SESSION_ID as _ENV_PARENT_SESSION_ID
    from _ddtrace_internal._runtime_id import _ENV_ROOT_SESSION_ID as _ENV_ROOT_SESSION_ID
    from _ddtrace_internal._runtime_id import _IDENTITY_REFRESH_HOOK_REFRESH_LOCK as _IDENTITY_REFRESH_HOOK_REFRESH_LOCK
    from _ddtrace_internal._runtime_id import _IDENTITY_REFRESH_HOOK_REFRESHED as _IDENTITY_REFRESH_HOOK_REFRESHED
    from _ddtrace_internal._runtime_id import _ON_RUNTIME_ID_CHANGE as _ON_RUNTIME_ID_CHANGE
    from _ddtrace_internal._runtime_id import _ON_RUNTIME_IDENTITY_REFRESH as _ON_RUNTIME_IDENTITY_REFRESH
    from _ddtrace_internal._runtime_id import _PARENT_RUNTIME_ID as _PARENT_RUNTIME_ID
    from _ddtrace_internal._runtime_id import _RUNTIME_ID as _RUNTIME_ID
    from _ddtrace_internal._runtime_id import _generate_runtime_id as _generate_runtime_id
    from _ddtrace_internal._runtime_id import _notify_runtime_id_callbacks as _notify_runtime_id_callbacks
    from _ddtrace_internal._runtime_id import (
        _notify_runtime_identity_refresh_callbacks as _notify_runtime_identity_refresh_callbacks,
    )
    from _ddtrace_internal._runtime_id import _refresh_identity_after_restore as _refresh_identity_after_restore
    from _ddtrace_internal._runtime_id import _refresh_runtime_id as _refresh_runtime_id
    from _ddtrace_internal._runtime_id import _set_runtime_id as _set_runtime_id
    from _ddtrace_internal._runtime_id import get_ancestor_runtime_id as get_ancestor_runtime_id
    from _ddtrace_internal._runtime_id import get_parent_runtime_id as get_parent_runtime_id
    from _ddtrace_internal._runtime_id import get_process_role as get_process_role
    from _ddtrace_internal._runtime_id import get_runtime_id as get_runtime_id
    from _ddtrace_internal._runtime_id import get_runtime_propagation_envs as get_runtime_propagation_envs
    from _ddtrace_internal._runtime_id import log as log
    from _ddtrace_internal._runtime_id import maybe_refresh_identity as maybe_refresh_identity
    from _ddtrace_internal._runtime_id import on_runtime_id_change as on_runtime_id_change
    from _ddtrace_internal._runtime_id import on_runtime_identity_refresh as on_runtime_identity_refresh
    from _ddtrace_internal._runtime_id import refresh_identity as refresh_identity
    from _ddtrace_internal._runtime_id import register_snapstart_restore_hook as register_snapstart_restore_hook
    from _ddtrace_internal._runtime_id import remove_runtime_identity_refresh as remove_runtime_identity_refresh

    from ddtrace.internal.logger import logger_name as logger_name
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD as MICROVM_RUN_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH as MICROVM_RUN_HOOK_PATH
    from ddtrace.internal.serverless import in_aws_lambda_microvm as in_aws_lambda_microvm
    from ddtrace.internal.settings import env as env

    from . import forksafe as forksafe
else:
    sys.modules[__name__] = import_module("_ddtrace_internal._runtime_id")
