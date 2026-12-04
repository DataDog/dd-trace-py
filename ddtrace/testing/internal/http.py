"""Bridge: this module *is* ``_ddtrace_testing.internal.http``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from abc import abstractmethod as abstractmethod  # noqa: F401
    from dataclasses import dataclass as dataclass  # noqa: F401
    from enum import Enum as Enum  # noqa: F401
    from http import HTTPStatus as HTTPStatus  # noqa: F401
    from urllib.parse import ParseResult as ParseResult  # noqa: F401
    from urllib.parse import urlparse as urlparse  # noqa: F401

    from _ddtrace_internal.http_client import HTTPClient as HTTPClient  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.settings._agentless import config as agentless_config  # noqa: F401
    from _ddtrace_native import ConnectionFailedError as ConnectionFailedError  # noqa: F401
    from _ddtrace_native import HttpIoError as HttpIoError  # noqa: F401
    from _ddtrace_native import HttpResponse as HttpResponse  # noqa: F401
    from _ddtrace_native import TimedOutError as TimedOutError  # noqa: F401
    from _ddtrace_testing.internal._protocols import (
        BackendConnectorSetupProtocol as BackendConnectorSetupProtocol,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import DEFAULT_AGENT_HOSTNAME as DEFAULT_AGENT_HOSTNAME  # noqa: F401
    from _ddtrace_testing.internal.constants import DEFAULT_AGENT_PORT as DEFAULT_AGENT_PORT  # noqa: F401
    from _ddtrace_testing.internal.constants import DEFAULT_AGENT_SOCKET_FILE as DEFAULT_AGENT_SOCKET_FILE  # noqa: F401
    from _ddtrace_testing.internal.constants import DEFAULT_ENV_NAME as DEFAULT_ENV_NAME  # noqa: F401
    from _ddtrace_testing.internal.constants import DEFAULT_SITE as DEFAULT_SITE  # noqa: F401
    from _ddtrace_testing.internal.errors import SetupError as SetupError  # noqa: F401
    from _ddtrace_testing.internal.http import _DEFAULT_TIMEOUT_SECONDS as _DEFAULT_TIMEOUT_SECONDS  # noqa: F401
    from _ddtrace_testing.internal.http import _MAX_TIMEOUT_SECONDS as _MAX_TIMEOUT_SECONDS  # noqa: F401
    from _ddtrace_testing.internal.http import _THREADPOOL_GRACE_SECONDS as _THREADPOOL_GRACE_SECONDS  # noqa: F401
    from _ddtrace_testing.internal.http import DEFAULT_TIMEOUT_SECONDS as DEFAULT_TIMEOUT_SECONDS  # noqa: F401
    from _ddtrace_testing.internal.http import MAX_ATTEMPTS as MAX_ATTEMPTS  # noqa: F401
    from _ddtrace_testing.internal.http import MAX_RETRY_AFTER_SECONDS as MAX_RETRY_AFTER_SECONDS  # noqa: F401
    from _ddtrace_testing.internal.http import RETRIABLE_ERRORS as RETRIABLE_ERRORS  # noqa: F401
    from _ddtrace_testing.internal.http import BackendConnector as BackendConnector  # noqa: F401
    from _ddtrace_testing.internal.http import (
        BackendConnectorAgentlessSetup as BackendConnectorAgentlessSetup,  # noqa: F401
    )
    from _ddtrace_testing.internal.http import (
        BackendConnectorEVPProxySetup as BackendConnectorEVPProxySetup,  # noqa: F401
    )
    from _ddtrace_testing.internal.http import BackendConnectorSetup as BackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.http import BackendError as BackendError  # noqa: F401
    from _ddtrace_testing.internal.http import BackendResult as BackendResult  # noqa: F401
    from _ddtrace_testing.internal.http import FileAttachment as FileAttachment  # noqa: F401
    from _ddtrace_testing.internal.http import NoOpBackendConnector as NoOpBackendConnector  # noqa: F401
    from _ddtrace_testing.internal.http import NoOpBackendConnectorSetup as NoOpBackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.http import Subdomain as Subdomain  # noqa: F401
    from _ddtrace_testing.internal.http import T as T  # noqa: F401
    from _ddtrace_testing.internal.http import (
        _call_without_blocking_gevent as _call_without_blocking_gevent,  # noqa: F401
    )
    from _ddtrace_testing.internal.http import _parse_timeout_millis as _parse_timeout_millis  # noqa: F401
    from _ddtrace_testing.internal.http import _reason as _reason  # noqa: F401
    from _ddtrace_testing.internal.http import _timeout_ms as _timeout_ms  # noqa: F401
    from _ddtrace_testing.internal.http import log as log  # noqa: F401
    from _ddtrace_testing.internal.telemetry import ErrorType as ErrorType  # noqa: F401
    from _ddtrace_testing.internal.telemetry import (
        TelemetryAPIRequestMetrics as TelemetryAPIRequestMetrics,  # noqa: F401
    )
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.http")
