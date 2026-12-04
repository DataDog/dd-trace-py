"""Bridge: this module *is* ``_ddtrace_internal.packages``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from functools import lru_cache as cached  # noqa: F401
    from functools import partial as partial  # noqa: F401
    from functools import singledispatch as singledispatch  # noqa: F401
    from importlib.machinery import PathFinder as PathFinder  # noqa: F401
    from importlib.machinery import all_suffixes as all_suffixes  # noqa: F401
    from pathlib import Path as Path  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal import uwsgi as uwsgi  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.module import origin as origin  # noqa: F401
    from _ddtrace_internal.native_exceptions import is_panic_exception as is_panic_exception  # noqa: F401
    from _ddtrace_internal.packages import _BAD_DISTS_WARNED as _BAD_DISTS_WARNED  # noqa: F401
    from _ddtrace_internal.packages import _ENTRY_INDEX as _ENTRY_INDEX  # noqa: F401
    from _ddtrace_internal.packages import _ENTRY_RECORDS as _ENTRY_RECORDS  # noqa: F401
    from _ddtrace_internal.packages import _FINDER_QUERY as _FINDER_QUERY  # noqa: F401
    from _ddtrace_internal.packages import _IN_PREFETCH as _IN_PREFETCH  # noqa: F401
    from _ddtrace_internal.packages import _INSTALLED as _INSTALLED  # noqa: F401
    from _ddtrace_internal.packages import _INSTALLED_DISTRIBUTIONS_LOCK as _INSTALLED_DISTRIBUTIONS_LOCK  # noqa: F401
    from _ddtrace_internal.packages import _MAPPING_FAILURE_LOGGED as _MAPPING_FAILURE_LOGGED  # noqa: F401
    from _ddtrace_internal.packages import _NAME_SEPARATORS as _NAME_SEPARATORS  # noqa: F401
    from _ddtrace_internal.packages import _PREFETCH_DONE as _PREFETCH_DONE  # noqa: F401
    from _ddtrace_internal.packages import _PREFETCH_THREAD as _PREFETCH_THREAD  # noqa: F401
    from _ddtrace_internal.packages import _RESOLVED_SYS_PATH as _RESOLVED_SYS_PATH  # noqa: F401
    from _ddtrace_internal.packages import _SYS_PATH_HASH as _SYS_PATH_HASH  # noqa: F401
    from _ddtrace_internal.packages import LOG as LOG  # noqa: F401
    from _ddtrace_internal.packages import Distribution as Distribution  # noqa: F401
    from _ddtrace_internal.packages import _ as _  # noqa: F401
    from _ddtrace_internal.packages import _bad_dist_key as _bad_dist_key  # noqa: F401
    from _ddtrace_internal.packages import _cache_key as _cache_key  # noqa: F401
    from _ddtrace_internal.packages import _CacheKey as _CacheKey  # noqa: F401
    from _ddtrace_internal.packages import _clear_lookup_caches as _clear_lookup_caches  # noqa: F401
    from _ddtrace_internal.packages import _distribution_candidates as _distribution_candidates  # noqa: F401
    from _ddtrace_internal.packages import _distribution_records as _distribution_records  # noqa: F401
    from _ddtrace_internal.packages import _DistributionRecord as _DistributionRecord  # noqa: F401
    from _ddtrace_internal.packages import _effective_root as _effective_root  # noqa: F401
    from _ddtrace_internal.packages import _end_prefetch as _end_prefetch  # noqa: F401
    from _ddtrace_internal.packages import _entry_index as _entry_index  # noqa: F401
    from _ddtrace_internal.packages import _entry_records as _entry_records  # noqa: F401
    from _ddtrace_internal.packages import _find_distribution as _find_distribution  # noqa: F401
    from _ddtrace_internal.packages import _get_toplevel_name as _get_toplevel_name  # noqa: F401
    from _ddtrace_internal.packages import _Headers as _Headers  # noqa: F401
    from _ddtrace_internal.packages import _install_root_owner as _install_root_owner  # noqa: F401
    from _ddtrace_internal.packages import _Installed as _Installed  # noqa: F401
    from _ddtrace_internal.packages import _installed as _installed  # noqa: F401
    from _ddtrace_internal.packages import _installed_distributions as _installed_distributions  # noqa: F401
    from _ddtrace_internal.packages import _is_install_root as _is_install_root  # noqa: F401
    from _ddtrace_internal.packages import _is_regular_package as _is_regular_package  # noqa: F401
    from _ddtrace_internal.packages import _is_user_code_str as _is_user_code_str  # noqa: F401
    from _ddtrace_internal.packages import _meta_path_layout as _meta_path_layout  # noqa: F401
    from _ddtrace_internal.packages import _meta_path_segments as _meta_path_segments  # noqa: F401
    from _ddtrace_internal.packages import _mtime as _mtime  # noqa: F401
    from _ddtrace_internal.packages import _normalized_dist_name as _normalized_dist_name  # noqa: F401
    from _ddtrace_internal.packages import (
        _package_for_root_module_mapping as _package_for_root_module_mapping,  # noqa: F401
    )
    from _ddtrace_internal.packages import _prefetch as _prefetch  # noqa: F401
    from _ddtrace_internal.packages import _python_dist_records as _python_dist_records  # noqa: F401
    from _ddtrace_internal.packages import _read_headers as _read_headers  # noqa: F401
    from _ddtrace_internal.packages import _relative_to_known_root as _relative_to_known_root  # noqa: F401
    from _ddtrace_internal.packages import (
        _reset_installed_distributions as _reset_installed_distributions,  # noqa: F401
    )
    from _ddtrace_internal.packages import _reset_prefetch_after_fork as _reset_prefetch_after_fork  # noqa: F401
    from _ddtrace_internal.packages import _resolve_entry as _resolve_entry  # noqa: F401
    from _ddtrace_internal.packages import _root_module as _root_module  # noqa: F401
    from _ddtrace_internal.packages import _root_ships_distribution as _root_ships_distribution  # noqa: F401
    from _ddtrace_internal.packages import _scan_installed as _scan_installed  # noqa: F401
    from _ddtrace_internal.packages import _scans_sys_path as _scans_sys_path  # noqa: F401
    from _ddtrace_internal.packages import _shipped_distributions as _shipped_distributions  # noqa: F401
    from _ddtrace_internal.packages import _sys_path_entries as _sys_path_entries  # noqa: F401
    from _ddtrace_internal.packages import _third_party_packages as _third_party_packages  # noqa: F401
    from _ddtrace_internal.packages import _top_level_declared as _top_level_declared  # noqa: F401
    from _ddtrace_internal.packages import _topmost as _topmost  # noqa: F401
    from _ddtrace_internal.packages import _warn_bad_dist as _warn_bad_dist  # noqa: F401
    from _ddtrace_internal.packages import _WarnBadDist as _WarnBadDist  # noqa: F401
    from _ddtrace_internal.packages import filename_to_package as filename_to_package  # noqa: F401
    from _ddtrace_internal.packages import get_distributions as get_distributions  # noqa: F401
    from _ddtrace_internal.packages import (
        get_module_distribution_versions as get_module_distribution_versions,  # noqa: F401
    )
    from _ddtrace_internal.packages import get_package_distributions as get_package_distributions  # noqa: F401
    from _ddtrace_internal.packages import get_version_for_package as get_version_for_package  # noqa: F401
    from _ddtrace_internal.packages import is_distribution_available as is_distribution_available  # noqa: F401
    from _ddtrace_internal.packages import is_querying_finders as is_querying_finders  # noqa: F401
    from _ddtrace_internal.packages import is_stdlib as is_stdlib  # noqa: F401
    from _ddtrace_internal.packages import is_third_party as is_third_party  # noqa: F401
    from _ddtrace_internal.packages import is_user_code as is_user_code  # noqa: F401
    from _ddtrace_internal.packages import module_to_package as module_to_package  # noqa: F401
    from _ddtrace_internal.packages import platlib_path as platlib_path  # noqa: F401
    from _ddtrace_internal.packages import platstdlib_path as platstdlib_path  # noqa: F401
    from _ddtrace_internal.packages import prefetch_distributions as prefetch_distributions  # noqa: F401
    from _ddtrace_internal.packages import purelib_path as purelib_path  # noqa: F401
    from _ddtrace_internal.packages import resolve_sys_path as resolve_sys_path  # noqa: F401
    from _ddtrace_internal.packages import stdlib_path as stdlib_path  # noqa: F401
    from _ddtrace_internal.settings.third_party import config as tp_config  # noqa: F401
    from _ddtrace_internal.threads import Thread as Thread  # noqa: F401
    from _ddtrace_internal.threads import local as local  # noqa: F401
    from _ddtrace_internal.utils.cache import callonce as callonce  # noqa: F401
    from _ddtrace_internal.utils.paths import deepest_containing_root as deepest_containing_root  # noqa: F401
    from _ddtrace_internal.utils.paths import is_contained as is_contained  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_parts as relative_parts  # noqa: F401
    from _ddtrace_native import list_distributions as list_distributions  # noqa: F401
    from _ddtrace_native import read_distribution as read_distribution  # noqa: F401
    from _ddtrace_native import scan_distributions as scan_distributions  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.packages")
