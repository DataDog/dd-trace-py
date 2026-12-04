"""Bridge: this module *is* ``_ddtrace_testing.internal.writer``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from abc import ABC as ABC  # noqa: F401
    from abc import abstractmethod as abstractmethod  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.time import StopWatch as StopWatch  # noqa: F401
    from _ddtrace_native._msgpack import packb as msgpack_packb  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.http import BackendConnectorSetup as BackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.http import FileAttachment as FileAttachment  # noqa: F401
    from _ddtrace_testing.internal.http import Subdomain as Subdomain  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import write_payload_file as write_payload_file  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestItem as TestItem  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestModule as TestModule  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRun as TestRun  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSession as TestSession  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestStatus as TestStatus  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSuite as TestSuite  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
    from _ddtrace_testing.internal.writer import _MAX_META_TAG_VALUE_LENGTH as _MAX_META_TAG_VALUE_LENGTH  # noqa: F401
    from _ddtrace_testing.internal.writer import _TAIL_TRUNCATED_META_KEYS as _TAIL_TRUNCATED_META_KEYS  # noqa: F401
    from _ddtrace_testing.internal.writer import BaseWriter as BaseWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import Event as Event  # noqa: F401
    from _ddtrace_testing.internal.writer import EventSerializer as EventSerializer  # noqa: F401
    from _ddtrace_testing.internal.writer import PayloadFileCoverageWriter as PayloadFileCoverageWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import PayloadFileTestOptWriter as PayloadFileTestOptWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import TestCoverageWriter as TestCoverageWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import TestOptWriter as TestOptWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import TSerializable as TSerializable  # noqa: F401
    from _ddtrace_testing.internal.writer import (
        _calculate_async_flush_events as _calculate_async_flush_events,  # noqa: F401
    )
    from _ddtrace_testing.internal.writer import _get_async_flush_events as _get_async_flush_events  # noqa: F401
    from _ddtrace_testing.internal.writer import _get_min_flush_events as _get_min_flush_events  # noqa: F401
    from _ddtrace_testing.internal.writer import _get_partial_flush_env as _get_partial_flush_env  # noqa: F401
    from _ddtrace_testing.internal.writer import _parse_positive_int_env as _parse_positive_int_env  # noqa: F401
    from _ddtrace_testing.internal.writer import _truncate_event_meta as _truncate_event_meta  # noqa: F401
    from _ddtrace_testing.internal.writer import _truncate_events_meta as _truncate_events_meta  # noqa: F401
    from _ddtrace_testing.internal.writer import (
        _truncate_meta_string_values as _truncate_meta_string_values,  # noqa: F401
    )
    from _ddtrace_testing.internal.writer import _truncate_payload_metadata as _truncate_payload_metadata  # noqa: F401
    from _ddtrace_testing.internal.writer import log as log  # noqa: F401
    from _ddtrace_testing.internal.writer import serialize_module as serialize_module  # noqa: F401
    from _ddtrace_testing.internal.writer import serialize_session as serialize_session  # noqa: F401
    from _ddtrace_testing.internal.writer import serialize_suite as serialize_suite  # noqa: F401
    from _ddtrace_testing.internal.writer import serialize_test_run as serialize_test_run  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.writer")
