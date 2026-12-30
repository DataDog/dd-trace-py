"""Keep the legacy import path for :mod:`_ddtrace_internal.process_tags`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import os as os
    from pathlib import Path as Path
    import re as re
    import struct as struct
    import sys as sys
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Optional as Optional

    from _ddtrace_internal.process_tags import _ALLOWED_CHARS as _ALLOWED_CHARS
    from _ddtrace_internal.process_tags import _CONSECUTIVE_UNDERSCORES_PATTERN as _CONSECUTIVE_UNDERSCORES_PATTERN
    from _ddtrace_internal.process_tags import ENTRYPOINT_BASEDIR_TAG as ENTRYPOINT_BASEDIR_TAG
    from _ddtrace_internal.process_tags import ENTRYPOINT_NAME_TAG as ENTRYPOINT_NAME_TAG
    from _ddtrace_internal.process_tags import ENTRYPOINT_TYPE_MODULE as ENTRYPOINT_TYPE_MODULE
    from _ddtrace_internal.process_tags import ENTRYPOINT_TYPE_SCRIPT as ENTRYPOINT_TYPE_SCRIPT
    from _ddtrace_internal.process_tags import ENTRYPOINT_TYPE_TAG as ENTRYPOINT_TYPE_TAG
    from _ddtrace_internal.process_tags import ENTRYPOINT_WORKDIR_TAG as ENTRYPOINT_WORKDIR_TAG
    from _ddtrace_internal.process_tags import MAX_LENGTH as MAX_LENGTH
    from _ddtrace_internal.process_tags import SVC_AUTO_TAG as SVC_AUTO_TAG
    from _ddtrace_internal.process_tags import SVC_USER_TAG as SVC_USER_TAG
    from _ddtrace_internal.process_tags import __getattr__ as __getattr__
    from _ddtrace_internal.process_tags import _compute_process_tag as _compute_process_tag
    from _ddtrace_internal.process_tags import _container_tags_hash as _container_tags_hash
    from _ddtrace_internal.process_tags import _get_entrypoint_name as _get_entrypoint_name
    from _ddtrace_internal.process_tags import _get_entrypoint_type as _get_entrypoint_type
    from _ddtrace_internal.process_tags import _initialize_process_tags as _initialize_process_tags
    from _ddtrace_internal.process_tags import _recompute_base_hash as _recompute_base_hash
    from _ddtrace_internal.process_tags import base_hash as base_hash
    from _ddtrace_internal.process_tags import base_hash_bytes as base_hash_bytes
    from _ddtrace_internal.process_tags import compute_base_hash as compute_base_hash
    from _ddtrace_internal.process_tags import generate_process_tags as generate_process_tags
    from _ddtrace_internal.process_tags import log as log
    from _ddtrace_internal.process_tags import normalize_tag_value as normalize_tag_value
    from _ddtrace_internal.process_tags import process_tags as process_tags
    from _ddtrace_internal.process_tags import process_tags_list as process_tags_list

    from ddtrace.internal._service_state import is_user_provided_service as is_user_provided_service
    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.settings.process_tags import process_tags_config as process_tags_config
    from ddtrace.internal.utils.fnv import fnv1_64 as fnv1_64
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.process_tags")
