"""Keep the legacy import path for :mod:`_ddtrace_internal.packages`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import collections as collections
    from functools import lru_cache as cached  # noqa: F401
    from functools import partial as partial
    from functools import singledispatch as singledispatch
    from importlib.machinery import PathFinder as PathFinder
    from importlib.machinery import all_suffixes as all_suffixes
    import inspect as inspect
    import logging as logging
    import os as os
    from pathlib import Path as Path
    import re as re
    import sys as sys
    import sysconfig as sysconfig
    from types import ModuleType as ModuleType
    import typing as t  # noqa: F401

    from _ddtrace_internal.packages import _BAD_DISTS_WARNED as _BAD_DISTS_WARNED
    from _ddtrace_internal.packages import _ENTRY_INDEX as _ENTRY_INDEX
    from _ddtrace_internal.packages import _ENTRY_RECORDS as _ENTRY_RECORDS
    from _ddtrace_internal.packages import _FINDER_QUERY as _FINDER_QUERY
    from _ddtrace_internal.packages import _IN_PREFETCH as _IN_PREFETCH
    from _ddtrace_internal.packages import _INSTALLED as _INSTALLED
    from _ddtrace_internal.packages import _INSTALLED_DISTRIBUTIONS_LOCK as _INSTALLED_DISTRIBUTIONS_LOCK
    from _ddtrace_internal.packages import _MAPPING_FAILURE_LOGGED as _MAPPING_FAILURE_LOGGED
    from _ddtrace_internal.packages import _NAME_SEPARATORS as _NAME_SEPARATORS
    from _ddtrace_internal.packages import _PREFETCH_DONE as _PREFETCH_DONE
    from _ddtrace_internal.packages import _PREFETCH_THREAD as _PREFETCH_THREAD
    from _ddtrace_internal.packages import _RESOLVED_SYS_PATH as _RESOLVED_SYS_PATH
    from _ddtrace_internal.packages import _SYS_PATH_HASH as _SYS_PATH_HASH
    from _ddtrace_internal.packages import LOG as LOG
    from _ddtrace_internal.packages import Distribution as Distribution
    from _ddtrace_internal.packages import _ as _
    from _ddtrace_internal.packages import _bad_dist_key as _bad_dist_key
    from _ddtrace_internal.packages import _cache_key as _cache_key
    from _ddtrace_internal.packages import _CacheKey as _CacheKey
    from _ddtrace_internal.packages import _clear_lookup_caches as _clear_lookup_caches
    from _ddtrace_internal.packages import _distribution_candidates as _distribution_candidates
    from _ddtrace_internal.packages import _distribution_records as _distribution_records
    from _ddtrace_internal.packages import _DistributionRecord as _DistributionRecord
    from _ddtrace_internal.packages import _effective_root as _effective_root
    from _ddtrace_internal.packages import _end_prefetch as _end_prefetch
    from _ddtrace_internal.packages import _entry_index as _entry_index
    from _ddtrace_internal.packages import _entry_records as _entry_records
    from _ddtrace_internal.packages import _find_distribution as _find_distribution
    from _ddtrace_internal.packages import _get_toplevel_name as _get_toplevel_name
    from _ddtrace_internal.packages import _Headers as _Headers
    from _ddtrace_internal.packages import _install_root_owner as _install_root_owner
    from _ddtrace_internal.packages import _Installed as _Installed
    from _ddtrace_internal.packages import _installed as _installed
    from _ddtrace_internal.packages import _installed_distributions as _installed_distributions
    from _ddtrace_internal.packages import _is_install_root as _is_install_root
    from _ddtrace_internal.packages import _is_regular_package as _is_regular_package
    from _ddtrace_internal.packages import _is_user_code_str as _is_user_code_str
    from _ddtrace_internal.packages import _meta_path_layout as _meta_path_layout
    from _ddtrace_internal.packages import _meta_path_segments as _meta_path_segments
    from _ddtrace_internal.packages import _mtime as _mtime
    from _ddtrace_internal.packages import _normalized_dist_name as _normalized_dist_name
    from _ddtrace_internal.packages import _package_for_root_module_mapping as _package_for_root_module_mapping
    from _ddtrace_internal.packages import _prefetch as _prefetch
    from _ddtrace_internal.packages import _python_dist_records as _python_dist_records
    from _ddtrace_internal.packages import _read_headers as _read_headers
    from _ddtrace_internal.packages import _relative_to_known_root as _relative_to_known_root
    from _ddtrace_internal.packages import _reset_installed_distributions as _reset_installed_distributions
    from _ddtrace_internal.packages import _reset_prefetch_after_fork as _reset_prefetch_after_fork
    from _ddtrace_internal.packages import _resolve_entry as _resolve_entry
    from _ddtrace_internal.packages import _root_module as _root_module
    from _ddtrace_internal.packages import _root_ships_distribution as _root_ships_distribution
    from _ddtrace_internal.packages import _scan_installed as _scan_installed
    from _ddtrace_internal.packages import _scans_sys_path as _scans_sys_path
    from _ddtrace_internal.packages import _shipped_distributions as _shipped_distributions
    from _ddtrace_internal.packages import _sys_path_entries as _sys_path_entries
    from _ddtrace_internal.packages import _third_party_packages as _third_party_packages
    from _ddtrace_internal.packages import _top_level_declared as _top_level_declared
    from _ddtrace_internal.packages import _topmost as _topmost
    from _ddtrace_internal.packages import _warn_bad_dist as _warn_bad_dist
    from _ddtrace_internal.packages import _WarnBadDist as _WarnBadDist
    from _ddtrace_internal.packages import filename_to_package as filename_to_package
    from _ddtrace_internal.packages import get_distributions as get_distributions
    from _ddtrace_internal.packages import get_module_distribution_versions as get_module_distribution_versions
    from _ddtrace_internal.packages import get_package_distributions as get_package_distributions
    from _ddtrace_internal.packages import get_version_for_package as get_version_for_package
    from _ddtrace_internal.packages import is_distribution_available as is_distribution_available
    from _ddtrace_internal.packages import is_querying_finders as is_querying_finders
    from _ddtrace_internal.packages import is_stdlib as is_stdlib
    from _ddtrace_internal.packages import is_third_party as is_third_party
    from _ddtrace_internal.packages import is_user_code as is_user_code
    from _ddtrace_internal.packages import module_to_package as module_to_package
    from _ddtrace_internal.packages import platlib_path as platlib_path
    from _ddtrace_internal.packages import platstdlib_path as platstdlib_path
    from _ddtrace_internal.packages import prefetch_distributions as prefetch_distributions
    from _ddtrace_internal.packages import purelib_path as purelib_path
    from _ddtrace_internal.packages import resolve_sys_path as resolve_sys_path
    from _ddtrace_internal.packages import stdlib_path as stdlib_path

    from ddtrace.internal import forksafe as forksafe
    from ddtrace.internal import uwsgi as uwsgi
    from ddtrace.internal.logger import logger_name as logger_name
    from ddtrace.internal.module import origin as origin
    from ddtrace.internal.native import list_distributions as list_distributions
    from ddtrace.internal.native import read_distribution as read_distribution
    from ddtrace.internal.native import scan_distributions as scan_distributions
    from ddtrace.internal.native_exceptions import is_panic_exception as is_panic_exception
    from ddtrace.internal.settings.third_party import config as tp_config  # noqa: F401
    from ddtrace.internal.threads import Thread as Thread
    from ddtrace.internal.threads import local as local
    from ddtrace.internal.utils.cache import callonce as callonce
    from ddtrace.internal.utils.entry_points import FIRST_PARTY_DISTRIBUTIONS as FIRST_PARTY_DISTRIBUTIONS
    from ddtrace.internal.utils.paths import deepest_containing_root as deepest_containing_root
    from ddtrace.internal.utils.paths import is_contained as is_contained
    from ddtrace.internal.utils.paths import relative_parts as relative_parts
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.packages")
