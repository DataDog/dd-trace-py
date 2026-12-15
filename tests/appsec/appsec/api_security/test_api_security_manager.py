from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from ddtrace._trace.span import Span
from ddtrace.appsec._api_security.api_manager import APIManager
from ddtrace.appsec._asm_request_context import ASM_Environment
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.constants import AUTO_KEEP
from ddtrace.constants import AUTO_REJECT
from ddtrace.constants import USER_KEEP
from ddtrace.constants import USER_REJECT
from ddtrace.ext import http
from tests.utils import override_global_config


class TestApiSecurityManager:
    @pytest.fixture
    def api_manager(self):
        with override_global_config(
            values=dict(
                _asm_enabled=True,
                _api_security_enabled=True,
                apm_tracing_enabled=True,
                _api_security_parse_response_body=True,
            )
        ):
            manager = APIManager()
            manager._appsec_processor = MagicMock()
            manager._asm_context = MagicMock()
            manager._should_collect_schema = MagicMock(return_value=True)

            yield manager

    @pytest.fixture
    def mock_report_api_security(self):
        with patch("ddtrace.appsec._api_security.api_manager.report_api_security") as mock_report:
            yield mock_report

    @pytest.fixture
    def mock_environment(self) -> ASM_Environment:
        # Create a mock environment with required attributes
        env = MagicMock()
        entry_span = Span("test")
        env.span = MagicMock(spec=Span)
        env.entry_span = entry_span
        env.span.context.sampling_priority = None
        env.waf_addresses = {}
        env.waf_callable = MagicMock()
        env.blocked = None
        env.framework = "test"
        env.api_security_turned_away = False
        return env

    def test_schema_callback_no_span(self, api_manager, mock_environment, tracer):
        """Test that _schema_callback exits early when environment has no span.
        Expects that _should_collect_schema is not called.
        """
        env = mock_environment
        env.span = None

        api_manager._schema_callback(env)
        api_manager._should_collect_schema.assert_not_called()

    def test_schema_callback_turned_away_does_not_claim_the_sample(self, api_manager, mock_environment):
        mock_environment.api_security_turned_away = True
        api_manager._schema_callback(mock_environment)
        api_manager._should_collect_schema.assert_not_called()

    def test_schema_callback_feature_not_active(self, api_manager, mock_environment):
        """Test that _schema_callback exits early when API security feature is not active.
        Expects that _should_collect_schema is not called.
        """
        with override_global_config(values=dict(_api_security_enabled=False)):
            env = mock_environment
            env.span = MagicMock(spec=Span)

            api_manager._schema_callback(env)
            api_manager._should_collect_schema.assert_not_called()

    def test_schema_callback_already_collected(self, api_manager, mock_environment):
        """Test that _schema_callback exits early when schema data is already collected in the span.
        Expects that _should_collect_schema is not called.
        """
        entry_span = mock_environment.entry_span
        entry_span._set_attribute(api_manager.COLLECTED[0][1], "some_value")

        api_manager._schema_callback(mock_environment)
        api_manager._should_collect_schema.assert_not_called()

    @pytest.mark.parametrize("sampling_priority", [USER_REJECT, AUTO_REJECT])
    def test_schema_callback_sampling_priority_reject(self, api_manager, mock_environment, sampling_priority):
        """Test that _schema_callback doesn't collect schema when sampling priority indicates rejection.
        Expects that _should_collect_schema is called but call_waf_callback is not called.
        """
        entry_span = mock_environment.entry_span
        entry_span.context.sampling_priority = sampling_priority

        api_manager._should_collect_schema.return_value = False
        api_manager._schema_callback(mock_environment)

        api_manager._should_collect_schema.assert_called_once()
        mock_environment.waf_callable.assert_not_called()

    @pytest.mark.parametrize("sampling_priority", [USER_KEEP, AUTO_KEEP])
    def test_schema_callback_sampling_priority_keep(
        self, api_manager, mock_environment, sampling_priority, mock_report_api_security
    ):
        """Test that _schema_callback properly processes schemas when sampling priority indicates keep.
        Expects schema collection to occur and metadata to be added to the root span.
        """
        entry_span = mock_environment.entry_span
        entry_span.context.sampling_priority = sampling_priority

        mock_waf_result = MagicMock()
        mock_waf_result.api_security = {"_dd.appsec.s.req.body": {"type": "object"}}
        mock_environment.waf_callable.return_value = mock_waf_result

        mock_environment.waf_addresses = {
            SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES: {"Content-Type": "application/json"},
            SPAN_DATA_NAMES.REQUEST_BODY: {"key": "value"},
        }

        api_manager._schema_callback(mock_environment)

        api_manager._should_collect_schema.assert_called_once()
        mock_environment.waf_callable.assert_called_once()
        mock_report_api_security.assert_called_with(True, 1, "test")

        assert entry_span._has_attribute("_dd.appsec.s.req.body")

    @pytest.mark.parametrize("should_collect_return", [True, False, None])
    @pytest.mark.parametrize("sampling_priority", [USER_REJECT, AUTO_REJECT, AUTO_KEEP, USER_KEEP])
    def test_schema_callback_apm_tracing_disabled(
        self, api_manager, mock_environment, should_collect_return, sampling_priority
    ):
        """Test that _schema_callback manually keeps spans when APM tracing is disabled.
        Expects _asm_manual_keep to be called only when should_collect_schema returns True.
        """
        mock_waf_result = MagicMock()
        mock_waf_result.api_security = {
            "_dd.appsec.s.req.body": {"type": "object", "properties": {"name": {"type": "string"}}},
            "_dd.appsec.s.req.headers": {"type": "object"},
            "_dd.appsec.s.req.cookies": {"type": "object"},
            "_dd.appsec.s.req.query": {"type": "object"},
            "_dd.appsec.s.req.path_params": {"type": "object"},
            "_dd.appsec.s.res.headers": {"type": "object"},
            "_dd.appsec.s.res.body": {"type": "object", "properties": {"status": {"type": "string"}}},
        }
        mock_environment.waf_callable.return_value = mock_waf_result

        api_manager._should_collect_schema.return_value = should_collect_return
        mock_environment.entry_span.context.sampling_priority = sampling_priority

        with override_global_config(values=dict(apm_tracing_enabled=False)):
            with patch("ddtrace.appsec._api_security.api_manager._asm_manual_keep") as mock_keep:
                api_manager._schema_callback(mock_environment)

                # Verify manual keep was called only if should_collect_schema returns True
                if should_collect_return:
                    mock_keep.assert_called_once_with(mock_environment.entry_span)
                else:
                    mock_keep.assert_not_called()

    def test_schema_callback_with_valid_waf_addresses(self, api_manager, mock_environment, mock_report_api_security):
        """Test successful schema collection with valid WAF addresses for both request and response.
        Expects schemas to be processed and added to span metadata, with correct metrics reporting.
        """
        mock_waf_result = MagicMock()
        mock_waf_result.api_security = {
            "_dd.appsec.s.req.body": {"type": "object", "properties": {"name": {"type": "string"}}},
            "_dd.appsec.s.req.headers": {"type": "object"},
            "_dd.appsec.s.req.cookies": {"type": "object"},
            "_dd.appsec.s.req.query": {"type": "object"},
            "_dd.appsec.s.req.path_params": {"type": "object"},
            "_dd.appsec.s.res.headers": {"type": "object"},
            "_dd.appsec.s.res.body": {"type": "object", "properties": {"status": {"type": "string"}}},
        }
        mock_environment.waf_callable.return_value = mock_waf_result

        mock_environment.waf_addresses = {
            SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES: {"Content-Type": "application/json"},
            SPAN_DATA_NAMES.REQUEST_COOKIES: {"session": "abc123"},
            SPAN_DATA_NAMES.REQUEST_QUERY: {"search": "test"},
            SPAN_DATA_NAMES.REQUEST_PATH_PARAMS: {"id": "12345"},
            SPAN_DATA_NAMES.REQUEST_BODY: {"name": "test"},
            SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES: {"Content-Type": "application/json"},
            SPAN_DATA_NAMES.RESPONSE_BODY: lambda: {"status": "success"},
        }

        api_manager._schema_callback(mock_environment)

        api_manager._should_collect_schema.assert_called_once()
        mock_environment.waf_callable.assert_called_once()

        # Verify WAF payload includes all addresses
        call_args = mock_environment.waf_callable.call_args[0][0]
        for call_arg in [
            "PROCESSOR_SETTINGS",
            "REQUEST_HEADERS_NO_COOKIES",
            "REQUEST_COOKIES",
            "REQUEST_QUERY",
            "REQUEST_PATH_PARAMS",
            "REQUEST_BODY",
            "RESPONSE_HEADERS_NO_COOKIES",
            "RESPONSE_BODY",
        ]:
            assert call_arg in call_args

        entry_span = mock_environment.entry_span
        # Verify all schemas are stored in span metadata
        expected_schemas = [
            "_dd.appsec.s.req.body",
            "_dd.appsec.s.req.headers",
            "_dd.appsec.s.req.cookies",
            "_dd.appsec.s.req.query",
            "_dd.appsec.s.req.path_params",
            "_dd.appsec.s.res.headers",
            "_dd.appsec.s.res.body",
        ]
        assert len(entry_span._get_str_attributes()) == 7
        for meta in expected_schemas:
            assert entry_span._has_attribute(meta)

        mock_report_api_security.assert_called_with(True, 7, "test")

    def test_schema_callback_oversized_schema(self, api_manager, mock_environment, mock_report_api_security):
        """Test that _schema_callback handles oversized schemas correctly.
        Expects that an exception is caught when schema size exceeds limits and no schemas are reported.
        """
        mock_waf_result = MagicMock()
        large_schema = {"type": "object", "properties": {f"prop_{i}": {"type": "string"} for i in range(10000)}}
        mock_waf_result.api_security = {"_dd.appsec.s.req.body": large_schema}
        mock_environment.waf_callable.return_value = mock_waf_result

        with patch("gzip.compress") as mock_compress:
            mock_compress.return_value = b"x" * 100000  # data exceeding MAX_SPAN_META_VALUE_LEN
            mock_environment.waf_addresses = {SPAN_DATA_NAMES.REQUEST_BODY: {"name": "test"}}

            with patch("ddtrace.appsec._api_security.api_manager.log") as mock_log:
                api_manager._schema_callback(mock_environment)

            mock_log.warning.assert_called_once()
            entry_span = mock_environment.entry_span
            assert len(entry_span._get_str_attributes()) == 0
            mock_report_api_security.assert_called_with(True, 0, "test")

    def test_schema_callback_parse_response_body_disabled(
        self, api_manager, mock_environment, caplog, mock_report_api_security
    ):
        """Test that _schema_callback respects the api_security_parse_response_body configuration.
        Expects that when disabled, response body is not included in WAF payload and response schema is not collected.
        """

        with override_global_config(values=dict(_api_security_parse_response_body=False)):
            mock_waf_result = MagicMock()
            mock_environment.waf_callable.return_value = mock_waf_result
            mock_environment.waf_addresses = {
                SPAN_DATA_NAMES.RESPONSE_BODY: {"status": "success"},  # This should be ignored
            }

            api_manager._schema_callback(mock_environment)

            call_args = mock_environment.waf_callable.call_args[0][0]
            assert "RESPONSE_BODY" not in call_args

            assert len(mock_environment.entry_span._get_str_attributes()) == 0
            mock_report_api_security.assert_called_with(True, 0, "test")

    def test_should_collect_schema_route_fallbacks_to_endpoint(self, mock_environment):
        """Test that _should_collect_schema falls back to endpoint tags when route is missing."""
        with override_global_config(
            values=dict(
                _asm_enabled=True,
                _api_security_enabled=True,
                apm_tracing_enabled=True,
                _api_security_parse_response_body=True,
            )
        ):
            manager = APIManager()
            manager._appsec_processor = MagicMock()
            manager._asm_context = MagicMock()

            mock_environment.entry_span.set_tag(http.ENDPOINT, "/span-endpoint")
            mock_environment.waf_addresses = {
                SPAN_DATA_NAMES.REQUEST_ROUTE: None,
                SPAN_DATA_NAMES.REQUEST_METHOD: "GET",
                SPAN_DATA_NAMES.RESPONSE_STATUS: 200,
            }

            # First request should collect
            assert manager._should_collect_schema(mock_environment, USER_KEEP)
            # Second one should discarded
            assert not manager._should_collect_schema(mock_environment, USER_KEEP)

    def test_should_collect_schema_route_missing_computes_endpoint(self, mock_environment):
        """Test that _should_collect_schema computes the endpoint value when route and endpoint tags are missing."""
        with override_global_config(
            values=dict(
                _asm_enabled=True,
                _api_security_enabled=True,
                apm_tracing_enabled=True,
                _api_security_parse_response_body=True,
            )
        ):
            manager = APIManager()
            manager._appsec_processor = MagicMock()
            manager._asm_context = MagicMock()

            mock_environment.entry_span.set_tag(http.URL, "https://ddtrace.dog/span-endpoint")
            mock_environment.waf_addresses = {
                SPAN_DATA_NAMES.REQUEST_ROUTE: None,
                SPAN_DATA_NAMES.REQUEST_METHOD: "GET",
                SPAN_DATA_NAMES.RESPONSE_STATUS: 200,
            }

            # First request should collect
            assert manager._should_collect_schema(mock_environment, USER_KEEP)
            # Second one should be discarded
            assert not manager._should_collect_schema(mock_environment, USER_KEEP)

    @pytest.mark.parametrize("status_code", [404, "404"])
    def test_should_not_collect_schema_on_404(self, mock_environment, status_code):
        """Test that _should_collect_schema computes the endpoint value when route and endpoint tags are missing."""
        with override_global_config(
            values=dict(
                _asm_enabled=True,
                _api_security_enabled=True,
                apm_tracing_enabled=True,
                _api_security_parse_response_body=True,
            )
        ):
            manager = APIManager()
            manager._appsec_processor = MagicMock()
            manager._asm_context = MagicMock()

            mock_environment.entry_span.set_tag(http.URL, "https://ddtrace.dog/span-endpoint")
            mock_environment.waf_addresses = {
                SPAN_DATA_NAMES.REQUEST_ROUTE: None,
                SPAN_DATA_NAMES.REQUEST_METHOD: "GET",
                SPAN_DATA_NAMES.RESPONSE_STATUS: status_code,
            }

            assert not manager._should_collect_schema(mock_environment, USER_KEEP)


def test_may_collect_schema_does_not_consume_the_sample():
    with override_global_config(
        values=dict(_asm_enabled=True, _api_security_enabled=True, _api_security_sample_delay=30.0)
    ):
        manager = APIManager()
        env = MagicMock()
        env.entry_span = Span("test")
        env.span = env.entry_span
        env.blocked = None
        env.waf_addresses = {
            SPAN_DATA_NAMES.REQUEST_ROUTE: "/route",
            SPAN_DATA_NAMES.REQUEST_METHOD: "GET",
            SPAN_DATA_NAMES.RESPONSE_STATUS: 200,
        }

        assert manager._may_collect_schema(env)
        assert manager._may_collect_schema(env)
        assert manager._should_collect_schema(env, USER_KEEP)
        assert manager._may_collect_schema(env) is False

        env.waf_addresses = {SPAN_DATA_NAMES.REQUEST_METHOD: "GET"}
        assert manager._may_collect_schema(env) is None


@pytest.mark.parametrize(
    "priority,expected", [(None, True), (AUTO_REJECT, None), (USER_REJECT, None), (USER_KEEP, True)]
)
def test_may_collect_schema_skips_known_rejected_traces(priority, expected):
    with override_global_config(values=dict(_asm_enabled=True, _api_security_enabled=True, apm_tracing_enabled=True)):
        manager = APIManager()
        env = MagicMock()
        env.entry_span = Span("test")
        env.span = env.entry_span
        if priority is not None:
            env.entry_span.context.sampling_priority = priority
        env.blocked = None
        env.waf_addresses = {
            SPAN_DATA_NAMES.REQUEST_ROUTE: "/route",
            SPAN_DATA_NAMES.REQUEST_METHOD: "GET",
            SPAN_DATA_NAMES.RESPONSE_STATUS: 200,
        }
        assert manager._may_collect_schema(env) is expected
