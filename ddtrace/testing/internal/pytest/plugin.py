"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest.plugin``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import defaultdict as defaultdict  # noqa: F401
    from functools import lru_cache as lru_cache  # noqa: F401
    from io import StringIO as StringIO  # noqa: F401
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_coverage.util import is_file_level_coverage_enabled as is_file_level_coverage_enabled  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.settings._agentless import config as agentless_config  # noqa: F401
    from _ddtrace_internal.settings._telemetry import config as telemetry_config  # noqa: F401
    from _ddtrace_internal.utils import deprecations as deprecation_utils  # noqa: F401
    from _ddtrace_internal.utils.deprecations import (
        DDTraceDeprecationWarning as DDTraceDeprecationWarning,  # noqa: F401
    )
    from _ddtrace_internal.utils.inspection import undecorated as undecorated  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_parts as relative_parts  # noqa: F401
    from _ddtrace_testing.internal.ci import CITag as CITag  # noqa: F401
    from _ddtrace_testing.internal.constants import TAG_TRUE as TAG_TRUE  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        clear_coverage_instance as clear_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import (
        owns_coverage_instance as owns_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import stop_coverage as stop_coverage  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _is_pytest_cov_available as _is_pytest_cov_available,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import (
        _is_pytest_cov_enabled as _is_pytest_cov_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import (
        handle_coverage_report as handle_coverage_report,  # noqa: F401
    )
    from _ddtrace_testing.internal.errors import SetupError as SetupError  # noqa: F401
    from _ddtrace_testing.internal.git import get_workspace_path as get_workspace_path  # noqa: F401
    from _ddtrace_testing.internal.logging import (
        protect_ddtrace_stream_handlers as protect_ddtrace_stream_handlers,  # noqa: F401
    )
    from _ddtrace_testing.internal.logging import setup_logging as setup_logging  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import get_offline_mode as get_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import (
        is_discovery_mode_enabled as is_discovery_mode_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest._protocols import TestOptPluginProtocol as TestOptPluginProtocol  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        _CRASH_RETRY_READY_WORKER_INPUT as _CRASH_RETRY_READY_WORKER_INPUT,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        _CRASH_RETRY_STATE_WORKER_INPUT as _CRASH_RETRY_STATE_WORKER_INPUT,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import XdistTestOptPlugin as XdistTestOptPlugin  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import no_auto_retry_path as no_auto_retry_path  # noqa: F401
    from _ddtrace_testing.internal.pytest._xdist import (
        read_atr_crash_retry_state as read_atr_crash_retry_state,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.bdd import BddTestOptPlugin as BddTestOptPlugin  # noqa: F401
    from _ddtrace_testing.internal.pytest.benchmark import BenchmarkData as BenchmarkData  # noqa: F401
    from _ddtrace_testing.internal.pytest.benchmark import (
        get_benchmark_tags_and_metrics as get_benchmark_tags_and_metrics,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.hookspecs import TestOptHooks as TestOptHooks  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _EXTERNAL_RERUN_PLUGINS as _EXTERNAL_RERUN_PLUGINS  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _HAS_STASH as _HAS_STASH  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _HOOKIMPL_SUPPORTS_SPECNAME as _HOOKIMPL_SUPPORTS_SPECNAME,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import (
        _ORIGINAL_TEST_FUNCTION_ATTR as _ORIGINAL_TEST_FUNCTION_ATTR,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import _OSR_ENABLED_ENV as _OSR_ENABLED_ENV  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _OSR_MAX_TESTS as _OSR_MAX_TESTS  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _PYTEST_IGNORE_COLLECT_USES_COLLECTION_PATH as _PYTEST_IGNORE_COLLECT_USES_COLLECTION_PATH,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _STORE_PASSING_REPORTS_ENV as _STORE_PASSING_REPORTS_ENV,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import _UNKNOWN_AST_VALUE as _UNKNOWN_AST_VALUE  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        DISABLED_BY_TEST_MANAGEMENT_REASON as DISABLED_BY_TEST_MANAGEMENT_REASON,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import ITR_UNSKIPPABLE_REASON as ITR_UNSKIPPABLE_REASON  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        OUT_OF_SESSION_RETRY_PRETTY_NAME as OUT_OF_SESSION_RETRY_PRETTY_NAME,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        OUT_OF_SESSION_RETRY_REASON as OUT_OF_SESSION_RETRY_REASON,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import (
        SESSION_MANAGER_STASH_KEY as SESSION_MANAGER_STASH_KEY,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import SKIPPED_BY_ITR_REASON as SKIPPED_BY_ITR_REASON  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import TEST_FRAMEWORK as TEST_FRAMEWORK  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        XDIST_MANIFEST_STASH_KEY as XDIST_MANIFEST_STASH_KEY,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import RetryReports as RetryReports  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import TestOptPlugin as TestOptPlugin  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        TestOptPluginWithProtocol as TestOptPluginWithProtocol,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import TestPhase as TestPhase  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _ast_assign_name_targets as _ast_assign_name_targets,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import (
        _ast_call_is_itr_unskippable_skipif as _ast_call_is_itr_unskippable_skipif,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _ast_expr_contains_itr_unskippable_marker as _ast_expr_contains_itr_unskippable_marker,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _ast_is_skipif_factory as _ast_is_skipif_factory  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _ast_resolve_constant as _ast_resolve_constant  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _ast_update_static_bindings as _ast_update_static_bindings,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import (
        _ExcludedTestProtocolWrapper as _ExcludedTestProtocolWrapper,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import _get_exception_tags as _get_exception_tags  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _get_module_path_from_item as _get_module_path_from_item,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import (
        _get_relative_module_path_from_item as _get_relative_module_path_from_item,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_skipif_condition as _get_skipif_condition  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_source_lines as _get_source_lines  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_test_command as _get_test_command  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_test_custom_tags as _get_test_custom_tags  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_test_location_info as _get_test_location_info  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_test_original_name as _get_test_original_name  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _get_user_property as _get_user_property  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _is_enabled_early as _is_enabled_early  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _is_option_true as _is_option_true  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _is_test_optimization_disabled_by_kill_switch as _is_test_optimization_disabled_by_kill_switch,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _is_test_unskippable as _is_test_unskippable  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _Location as _Location  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _make_reports_dict as _make_reports_dict  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _maybe_collect_coverage as _maybe_collect_coverage  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _pytest_ignore_collect_collection_path as _pytest_ignore_collect_collection_path,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _pytest_ignore_collect_path as _pytest_ignore_collect_path,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import _ReportGroup as _ReportGroup  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _ReportTestStatus as _ReportTestStatus  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _source_has_itr_unskippable_marker as _source_has_itr_unskippable_marker,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _stash_get as _stash_get  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _stash_set as _stash_set  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import _test_file as _test_file  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        _use_new_test_class_instance as _use_new_test_class_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import ddspan as ddspan  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import ddtracer as ddtracer  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import log as log  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import pytest_addoption as pytest_addoption  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import pytest_configure as pytest_configure  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        pytest_load_initial_conftests as pytest_load_initial_conftests,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.plugin import pytest_sessionfinish as pytest_sessionfinish  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import pytest_unconfigure as pytest_unconfigure  # noqa: F401
    from _ddtrace_testing.internal.pytest.plugin import (
        setup_coverage_collection as setup_coverage_collection,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.report_links import (
        print_test_report_links as print_test_report_links,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.utils import (
        _get_test_parameters_json as _get_test_parameters_json,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.utils import item_to_test_ref as item_to_test_ref  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import XdistManifest as XdistManifest  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import cleanup_xdist_manifest as cleanup_xdist_manifest  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import generate_xdist_manifest as generate_xdist_manifest  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import (
        resolve_inherited_manifest_env as resolve_inherited_manifest_env,  # noqa: F401
    )
    from _ddtrace_testing.internal.retry_handlers import AutoTestRetriesHandler as AutoTestRetriesHandler  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import RetryHandler as RetryHandler  # noqa: F401
    from _ddtrace_testing.internal.session_manager import SessionManager as SessionManager  # noqa: F401
    from _ddtrace_testing.internal.source_info import get_relative_path as _cached_relative_path  # noqa: F401
    from _ddtrace_testing.internal.source_info import (
        get_source_lines_for_test_method as get_source_lines_for_test_method,
    )  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import Test as Test  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestModule as TestModule  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRun as TestRun  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSession as TestSession  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestStatus as TestStatus  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSuite as TestSuite  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import (
        enable_all_ddtrace_integrations as enable_all_ddtrace_integrations,
    )  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import (
        enable_log_correlation as enable_log_correlation,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.context import (
        enable_selenium_integration as enable_selenium_integration,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.context import get_tracer as get_tracer  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.context import (
        install_global_trace_filter as install_global_trace_filter,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.context import trace_context as trace_context  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import CoverageData as CoverageData  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import coverage_collection as coverage_collection  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        get_coverage_percentage as get_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.coverage import install_coverage as install_coverage  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        install_coverage_percentage as install_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.coverage import uninstall_coverage as uninstall_coverage  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        uninstall_coverage_percentage as uninstall_coverage_percentage,
    )  # noqa: F401
    from _ddtrace_testing.internal.utils import TestContext as TestContext  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
    from _ddtrace_testing.internal.writer import _get_async_flush_events as _get_async_flush_events  # noqa: F401
    from _pytest import hookspec as pytest_hookspec  # noqa: F401
    from _pytest.reports import TestReport as TestReport  # noqa: F401
    from _pytest.runner import runtestprotocol as runtestprotocol  # noqa: F401
    from _pytest.terminal import TerminalReporter as TerminalReporter  # noqa: F401
    from _pytest.unittest import TestCaseFunction as TestCaseFunction  # noqa: F401
    from pytest_timeout import _get_item_settings as _pytest_timeout_get_item_settings  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest.plugin")
