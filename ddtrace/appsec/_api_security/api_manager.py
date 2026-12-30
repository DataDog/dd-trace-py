import base64
import collections
from collections.abc import Mapping
import gzip
import json
import time
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union

import ddtrace.appsec._asm_request_context as _asm_request_context
from ddtrace.appsec._asm_request_context import ASM_Environment
from ddtrace.appsec._constants import API_SECURITY
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._metrics import report_api_security
from ddtrace.appsec._trace_utils import _asm_manual_keep
import ddtrace.constants as constants
from ddtrace.ext import http
from ddtrace.internal import logger as ddlogger
from ddtrace.internal._limits import MAX_SPAN_META_VALUE_LEN
from ddtrace.internal.compat import NumericType
from ddtrace.internal.service import Service
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.utils.endpoint import SimplifiedEndpointComputer
from ddtrace.internal.utils.endpoint import path_source_tag_value


log = ddlogger.get_logger(__name__)
API_SECURITY_LOGS = "api_security_callback"
ddlogger.set_tag_rate_limit(API_SECURITY_LOGS, ddlogger.HOUR)

_sentinel = object()


# Max number of endpoint hashes to keep in the hashtable
MAX_HASHTABLE_SIZE = 4096

M_INFINITY = float("-inf")


class TooLargeSchemaException(Exception):
    pass


PathParams = Union[Mapping[str, Any], list[Any], tuple[Any, ...]]


def path_param_transform(v: PathParams) -> Union[dict[str, Any], list[Any]]:
    if isinstance(v, (list, tuple)):
        return list(v)
    return dict(v)


class APIManager(Service):
    BLOCK_COLLECTED: list[tuple[str, str, Optional[Callable[[Any], Any]]]] = [
        ("REQUEST_HEADERS_NO_COOKIES", API_SECURITY.REQUEST_HEADERS_NO_COOKIES, dict),
        ("REQUEST_COOKIES", API_SECURITY.REQUEST_COOKIES, dict),
        ("REQUEST_QUERY", API_SECURITY.REQUEST_QUERY, dict),
        ("REQUEST_PATH_PARAMS", API_SECURITY.REQUEST_PATH_PARAMS, path_param_transform),
        ("REQUEST_BODY", API_SECURITY.REQUEST_BODY, None),
    ]
    COLLECTED: list[tuple[str, str, Optional[Callable[[Any], Any]]]] = BLOCK_COLLECTED + [
        ("RESPONSE_HEADERS_NO_COOKIES", API_SECURITY.RESPONSE_HEADERS_NO_COOKIES, dict),
        ("RESPONSE_BODY", API_SECURITY.RESPONSE_BODY, lambda f: f() if callable(f) else f),
    ]

    _instance: Optional["APIManager"] = None

    @classmethod
    def enable(cls) -> None:
        if cls._instance is not None:
            log.debug("%s already enabled", cls.__name__)
            return

        asm_config._api_security_active = True
        log.debug("Enabling %s", cls.__name__)
        cls._instance = cls()
        cls._instance.start()

        log.debug("%s enabled", cls.__name__)

    @classmethod
    def disable(cls) -> None:
        if cls._instance is None:
            log.debug("%s not enabled", cls.__name__)
            return

        asm_config._api_security_active = False
        log.debug("Disabling %s", cls.__name__)
        cls._instance.stop()
        cls._instance = None
        log.debug("%s disabled", cls.__name__)

    def __init__(self) -> None:
        super().__init__()

        log.debug("%s initialized", self.__class__.__name__)
        self._hashtable: collections.OrderedDict[int, float] = collections.OrderedDict()
        self.simplified_endpoint_computer = SimplifiedEndpointComputer()

    def _stop_service(self) -> None:
        _asm_request_context.API_SEC_CALLBACK = None
        _asm_request_context.API_SEC_MAY_COLLECT = None
        self._hashtable.clear()

    def _start_service(self) -> None:
        _asm_request_context.API_SEC_CALLBACK = self._schema_callback
        _asm_request_context.API_SEC_MAY_COLLECT = self._may_collect_schema

    def _endpoint_key(self, env: ASM_Environment) -> tuple[Any, Any, Optional[Union[str, int]]]:
        method = env.waf_addresses.get(SPAN_DATA_NAMES.REQUEST_METHOD)
        status: Optional[Union[str, int]] = env.waf_addresses.get(SPAN_DATA_NAMES.RESPONSE_STATUS)
        is_404 = status == "404" or status == 404

        route = env.waf_addresses.get(SPAN_DATA_NAMES.REQUEST_ROUTE)
        if route is None and env.blocked is None and not is_404:
            endpoint = env.entry_span._get_str_attribute(http.ENDPOINT)
            if endpoint is None:
                url = path_source_tag_value(env.entry_span)
                endpoint = self.simplified_endpoint_computer.from_url(url)
            route = endpoint
        return method, route, status

    @staticmethod
    def _known_priority(env: ASM_Environment) -> Optional[NumericType]:
        root = env.entry_span
        if root.context.sampling_priority is None and env.span.context.sampling_priority is None:
            return None
        priorities = (root.context.sampling_priority or 0, env.span.context.sampling_priority or 0)
        if constants.USER_KEEP in priorities:
            return constants.USER_KEEP
        if constants.USER_REJECT in priorities:
            return constants.USER_REJECT
        return max(priorities)

    def _sample_slot_is_free(self, end_point_hash: int, current_time: float) -> bool:
        previous_time = self._hashtable.get(end_point_hash, M_INFINITY)
        return bool(previous_time < current_time - asm_config._api_security_sample_delay)

    def _may_collect_schema(self, env: ASM_Environment) -> Optional[bool]:
        priority = self._known_priority(env)
        if priority is not None and priority <= 0 and standalone_config.apm_tracing_enabled:
            return None
        method, route, status = self._endpoint_key(env)
        if method is None or route is None or status is None:
            return None
        return self._sample_slot_is_free(hash((route, method, status)), time.monotonic())

    def _should_collect_schema(self, env: ASM_Environment, priority: NumericType) -> Optional[bool]:
        """
        Rate limit per route.

        Returns:
            None: if missing route, method or status
            False: if sampled
            True: if we should collect
        """
        if priority <= 0 and standalone_config.apm_tracing_enabled:
            return False

        method, route, status = self._endpoint_key(env)
        if method is None or route is None or status is None:
            if status == "404" or status == 404 or env.blocked:
                # We should not report missing route on 404 or blocked requests
                return False
            log.debug(
                "unsupported groupkey for api security [method %s] [route %s] [status %s]",
                bool(method),
                bool(route),
                bool(status),
            )
            return None
        end_point_hash = hash((route, method, status))
        current_time = time.monotonic()
        if not self._sample_slot_is_free(end_point_hash, current_time):
            return False
        previous_time = self._hashtable.get(end_point_hash, M_INFINITY)
        if previous_time is M_INFINITY:
            if len(self._hashtable) >= MAX_HASHTABLE_SIZE:
                self._hashtable.popitem(last=False)
        else:
            self._hashtable.move_to_end(end_point_hash)
        self._hashtable[end_point_hash] = current_time
        return True

    def _schema_callback(self, env: ASM_Environment) -> None:
        if env.span is None or not asm_config._api_security_feature_active or env.api_security_turned_away:
            return
        root = env.entry_span
        collected = self.BLOCK_COLLECTED if env.blocked else self.COLLECTED
        if not root or any(root._has_attribute(meta_name) for _, meta_name, _ in collected):
            return

        try:
            # check both current span and root span for sampling priority
            # if sampling has not yet run for the span, we default to treating it as sampled
            known_priority = self._known_priority(env)
            priority: NumericType = 1 if known_priority is None else known_priority
            should_collect = self._should_collect_schema(env, priority)
            if should_collect is None:
                report_api_security(False, 0, env.framework)
                return
            if not should_collect:
                return
        except Exception:
            extra = {"product": "appsec", "exec_limit": 6, "more_info": ":sample_request_failure"}
            log.warning(API_SECURITY_LOGS, extra=extra, exc_info=True)
            return

        waf_payload = {"PROCESSOR_SETTINGS": {"extract-schema": True}}
        for address, _, transform in collected:
            if not asm_config._api_security_parse_response_body and address == "RESPONSE_BODY":
                continue
            value = env.waf_addresses.get(SPAN_DATA_NAMES[address], _sentinel)
            if value is _sentinel:
                log.debug("no value for %s", address)
                continue
            if transform is not None:
                value = transform(value)
            waf_payload[address] = value

        waf_callable = env.waf_callable
        if waf_callable is None:
            return
        result = waf_callable(waf_payload)
        if result is None:
            return
        nb_schemas = 0
        for meta, schema in result.api_security.items():
            b64_gzip_content = ""
            try:
                b64_gzip_content = base64.b64encode(
                    gzip.compress(json.dumps(schema, separators=(",", ":")).encode())
                ).decode()
                if len(b64_gzip_content) >= MAX_SPAN_META_VALUE_LEN:
                    raise TooLargeSchemaException
                root._set_attribute(meta, b64_gzip_content)
                nb_schemas += 1
            except Exception:
                extra = {"product": "appsec", "exec_limit": 6, "more_info": f":schema_failure:{meta}"}
                log.warning(API_SECURITY_LOGS, extra=extra, exc_info=True)
        env.api_security_reported = nb_schemas
        report_api_security(True, nb_schemas, env.framework)

        # If we have a schema and APM tracing is disabled, force keep the trace
        if nb_schemas > 0 and not standalone_config.apm_tracing_enabled:
            _asm_manual_keep(root)
