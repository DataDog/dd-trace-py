"""Bridge: this module *is* ``_ddtrace_internal.process_tags``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal._service_state import is_user_provided_service as is_user_provided_service  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.process_tags import _ALLOWED_CHARS as _ALLOWED_CHARS  # noqa: F401
    from _ddtrace_internal.process_tags import (
        _CONSECUTIVE_UNDERSCORES_PATTERN as _CONSECUTIVE_UNDERSCORES_PATTERN,  # noqa: F401
    )
    from _ddtrace_internal.process_tags import ENTRYPOINT_BASEDIR_TAG as ENTRYPOINT_BASEDIR_TAG  # noqa: F401
    from _ddtrace_internal.process_tags import ENTRYPOINT_NAME_TAG as ENTRYPOINT_NAME_TAG  # noqa: F401
    from _ddtrace_internal.process_tags import ENTRYPOINT_TYPE_MODULE as ENTRYPOINT_TYPE_MODULE  # noqa: F401
    from _ddtrace_internal.process_tags import ENTRYPOINT_TYPE_SCRIPT as ENTRYPOINT_TYPE_SCRIPT  # noqa: F401
    from _ddtrace_internal.process_tags import ENTRYPOINT_TYPE_TAG as ENTRYPOINT_TYPE_TAG  # noqa: F401
    from _ddtrace_internal.process_tags import ENTRYPOINT_WORKDIR_TAG as ENTRYPOINT_WORKDIR_TAG  # noqa: F401
    from _ddtrace_internal.process_tags import MAX_LENGTH as MAX_LENGTH  # noqa: F401
    from _ddtrace_internal.process_tags import SVC_AUTO_TAG as SVC_AUTO_TAG  # noqa: F401
    from _ddtrace_internal.process_tags import SVC_USER_TAG as SVC_USER_TAG  # noqa: F401
    from _ddtrace_internal.process_tags import __getattr__ as __getattr__  # noqa: F401
    from _ddtrace_internal.process_tags import _compute_process_tag as _compute_process_tag  # noqa: F401
    from _ddtrace_internal.process_tags import _container_tags_hash as _container_tags_hash  # noqa: F401
    from _ddtrace_internal.process_tags import _get_entrypoint_name as _get_entrypoint_name  # noqa: F401
    from _ddtrace_internal.process_tags import _get_entrypoint_type as _get_entrypoint_type  # noqa: F401
    from _ddtrace_internal.process_tags import _initialize_process_tags as _initialize_process_tags  # noqa: F401
    from _ddtrace_internal.process_tags import _recompute_base_hash as _recompute_base_hash  # noqa: F401
    from _ddtrace_internal.process_tags import base_hash as base_hash  # noqa: F401
    from _ddtrace_internal.process_tags import base_hash_bytes as base_hash_bytes  # noqa: F401
    from _ddtrace_internal.process_tags import compute_base_hash as compute_base_hash  # noqa: F401
    from _ddtrace_internal.process_tags import generate_process_tags as generate_process_tags  # noqa: F401
    from _ddtrace_internal.process_tags import log as log  # noqa: F401
    from _ddtrace_internal.process_tags import normalize_tag_value as normalize_tag_value  # noqa: F401
    from _ddtrace_internal.settings.process_tags import process_tags_config as process_tags_config  # noqa: F401
    from _ddtrace_internal.utils.fnv import fnv1_64 as fnv1_64  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.process_tags")
