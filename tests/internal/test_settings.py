from collections.abc import Sequence
import json
import os

import pytest

from ddtrace._trace.product import apm_tracing_rc
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings._core import DDConfig
from tests.utils import remote_config_build_payload as build_payload
from tests.utils import scoped_tracer


@pytest.fixture(autouse=True)
def config():
    import ddtrace

    original_config = ddtrace.config
    ddtrace.config = Config()
    with scoped_tracer():
        yield ddtrace.config
    # Reset the config to its original state
    ddtrace.config = original_config


def _base_rc_config(cfg):
    return [
        build_payload(
            "APM_TRACING",
            # this flare data can often come in and we want to make sure we're pulling the
            # actual lib_config data out correctly regardless
            {
                "internal_order": [
                    "flare-log-level.trace",
                    "flare-log-level.debug",
                    "flare-log-level.info",
                    "flare-log-level.warn",
                    "flare-log-level.error",
                    "flare-log-level.critical",
                    "flare-log-level.off",
                ],
                "order": [],
            },
            "config",
        ),
        build_payload(
            "APM_TRACING",
            {
                "action": "enable",
                "service_target": {"service": None, "env": None},
                "lib_config": cfg,
            },
            "config",
            sha_hash="1234",
        ),
    ]


def _deleted_rc_config():
    return [build_payload("APM_TRACING", None, "config", sha_hash="1234")]


def call_apm_tracing_rc(payloads: Sequence[Payload], g_config):
    for payload in payloads:
        if payload.content is None:
            continue
        if (lib_config := payload.content.get("lib_config")) is not None:
            apm_tracing_rc(lib_config, g_config)


@pytest.mark.parametrize(
    "testcase",
    [
        {
            "expected": {
                "_trace_sampling_rules": "",
                "_logs_injection": True,
                "_trace_http_header_tags": {},
            },
            "expected_source": {
                "_trace_sampling_rules": "default",
                "_logs_injection": "default",
                "_trace_http_header_tags": "default",
            },
        },
        {
            "env": {"DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.91}]'},
            "expected": {"_trace_sampling_rules": '[{"sample_rate":0.91}]'},
            "expected_source": {"_trace_sampling_rules": "env_var"},
        },
        {
            "env": {"DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.92}]'},
            "code": {"_trace_sampling_rules": '[{"sample_rate":0.82}]'},
            "expected": {"_trace_sampling_rules": '[{"sample_rate":0.82}]'},
            "expected_source": {"_trace_sampling_rules": "code"},
        },
        {
            "env": {"DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.93}]'},
            "code": {"_trace_sampling_rules": '[{"sample_rate":0.83}]'},
            "rc": {
                "tracing_sampling_rules": [
                    {
                        "sample_rate": 0.73,
                        "service": "*",
                        "name": "*",
                        "resource": "*",
                        "tags": [],
                        "provenance": "customer",
                    }
                ]
            },
            "expected": {
                "_trace_sampling_rules": '[{"sample_rate": 0.73, "service": "*", "name": "*", '
                '"resource": "*", "tags": {}, "provenance": "customer"}]',
            },
            "expected_source": {"_trace_sampling_rules": "remote_config"},
        },
        {
            "env": {"DD_LOGS_INJECTION": "false"},
            "expected": {"_logs_injection": False},
            "expected_source": {"_logs_injection": "env_var"},
        },
        {
            "env": {"DD_LOGS_INJECTION": "true"},
            "code": {"_logs_injection": "false"},
            "expected": {"_logs_injection": "false"},
            "expected_source": {"_logs_injection": "code"},
        },
        {
            "env": {"DD_TRACE_HEADER_TAGS": "X-Header-Tag-1:header_tag_1,X-Header-Tag-2:header_tag_2"},
            "expected": {
                "_trace_http_header_tags": {"X-Header-Tag-1": "header_tag_1", "X-Header-Tag-2": "header_tag_2"}
            },
            "expected_source": {"_trace_http_header_tags": "env_var"},
        },
        {
            "env": {"DD_TRACE_HEADER_TAGS": "X-Header-Tag-1:header_tag_1,X-Header-Tag-2:header_tag_2"},
            "code": {"_trace_http_header_tags": {"header": "value"}},
            "expected": {"_trace_http_header_tags": {"header": "value"}},
            "expected_source": {"_trace_http_header_tags": "code"},
        },
        {
            "env": {"DD_TRACE_HEADER_TAGS": "X-Header-Tag-1,X-Header-Tag-2,X-Header-Tag-3:specific_tag3"},
            "expected": {
                "_trace_http_header_tags": {
                    "X-Header-Tag-1": "",
                    "X-Header-Tag-2": "",
                    "X-Header-Tag-3": "specific_tag3",
                }
            },
            "expected_source": {"_trace_http_header_tags": "env_var"},
        },
        {
            "env": {"DD_TRACE_HEADER_TAGS": "X-Header-Tag-1:header_tag_1,X-Header-Tag-2:header_tag_2"},
            "rc": {
                "tracing_header_tags": [
                    {"header": "X-Header-Tag-69", "tag_name": "header_tag_69"},
                    {"header": "X-Header-Tag-70", "tag_name": ""},
                ]
            },
            "code": {"_trace_http_header_tags": {"header": "value"}},
            "expected": {
                "_trace_http_header_tags": {
                    "X-Header-Tag-69": "header_tag_69",
                    "X-Header-Tag-70": "",
                }
            },
            "expected_source": {"_trace_http_header_tags": "remote_config"},
        },
        {
            "env": {"DD_TAGS": "key:value,key2:value2"},
            "expected": {"tags": {"key": "value", "key2": "value2"}},
            "expected_source": {"tags": "env_var"},
        },
        {
            "env": {"DD_TAGS": "key:value,key2:value2"},
            "code": {"tags": {"k": "v", "k2": "v2"}},
            "expected": {"tags": {"k": "v", "k2": "v2"}},
            "expected_source": {"tags": "code"},
        },
        {
            "env": {"DD_TAGS": "key:value,key2:value2"},
            "code": {"tags": {"k": "v", "k2": "v2"}},
            "rc": {"tracing_tags": ["key1:val2", "key2:val3"]},
            "expected": {"tags": {"key1": "val2", "key2": "val3"}},
            "expected_source": {"tags": "remote_config"},
        },
        {
            "env": {"DD_TRACE_ENABLED": "true"},
            "code": {"_tracing_enabled": True},
            "rc": {"tracing_enabled": "true"},
            "expected": {"_tracing_enabled": True},
            "expected_source": {"_tracing_enabled": "remote_config"},
        },
        {
            "env": {"DD_TRACE_ENABLED": "true"},
            "code": {"_tracing_enabled": True},
            "rc": {"tracing_enabled": "false"},
            "expected": {"_tracing_enabled": False},
            "expected_source": {"_tracing_enabled": "remote_config"},
        },
        {
            "env": {"DD_TRACE_ENABLED": "false"},
            "expected": {"_tracing_enabled": False},
            "expected_source": {"_tracing_enabled": "env_var"},
        },
    ],
)
def test_settings_parametrized(testcase, config, monkeypatch):
    for env_name, env_value in testcase.get("env", {}).items():
        monkeypatch.setenv(env_name, env_value)
        config._reset()

    expected_name = list(testcase["expected"].keys())[0]
    for code_name, code_value in testcase.get("code", {}).items():
        setattr(config, code_name, code_value)

    rc_items = testcase.get("rc", {})
    if rc_items:
        call_apm_tracing_rc(_base_rc_config(rc_items), config)

    for expected_name, expected_value in testcase["expected"].items():
        assert getattr(config, expected_name) == expected_value

    for expected_name, expected_source in testcase.get("expected_source", {}).items():
        assert config._config[expected_name].source() == expected_source


def test_settings_missing_lib_config(config, monkeypatch):
    testcase = {
        "env": {"DD_TRACE_ENABLED": "true"},
        "code": {"_tracing_enabled": True},
        "rc": {},
        "expected": {"_tracing_enabled": True},
        "expected_source": {"_tracing_enabled": "code"},
    }
    for env_name, env_value in testcase.get("env", {}).items():
        monkeypatch.setenv(env_name, env_value)
        config._reset()

    for code_name, code_value in testcase.get("code", {}).items():
        setattr(config, code_name, code_value)

    base_rc_config = _base_rc_config({})

    # Delete "lib_config" from the remote config
    del base_rc_config[1].content["lib_config"]
    assert "lib_config" not in base_rc_config[0].content

    call_apm_tracing_rc(base_rc_config, config)

    for expected_name, expected_value in testcase["expected"].items():
        assert getattr(config, expected_name) == expected_value

    for expected_name, expected_source in testcase.get("expected_source", {}).items():
        assert config._config[expected_name].source() == expected_source


def test_remoteconfig_sampling_rules(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    env.update({"DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.1, "name":"test"}]'})

    _, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace import config, tracer
from ddtrace._trace.sampler import DatadogSampler
from tests.internal.test_settings import _base_rc_config, _deleted_rc_config, call_apm_tracing_rc

# Span is sampled using sampling rules from env var
with tracer.trace("test") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.1
assert span.get_tag("_dd.p.dm") == "-3"

call_apm_tracing_rc(_base_rc_config({"tracing_sampling_rules":[
        {
            "service": "*",
            "name": "test",
            "resource": "*",
            "provenance": "customer",
            "sample_rate": 0.2,
        }
        ]}), config)
# Span is sampled using sampling rules from the agent
with tracer.trace("test") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.2
assert span.get_tag("_dd.p.dm") == "-11"
# Span is sampling using default sampling rate
with tracer.trace("does_not_match_remote_rules") as span:
    pass
assert span.get_tag("_dd.p.dm") == "-0"
assert span.context.sampling_priority == 1

# Agent sampling rules do not contain any sampling rules
call_apm_tracing_rc(_base_rc_config({}), config)
# Span is sampled using sampling rules from env var
with tracer.trace("test") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.1

# Agent sampling rules are set to match service, name, and resource
call_apm_tracing_rc(_base_rc_config({"tracing_sampling_rules":[
        {
            "service": "ok",
            "name": "test",
            "resource": "hello",
            "provenance": "customer",
            "sample_rate": 0.4,
        }
        ]}), config)
# Span is sampled using sampling rules from the agent
with tracer.trace("test", service="ok", resource="hello") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.4
assert span.get_tag("_dd.p.dm") == "-11"
# Span is sampling using default sampling rate (does not match new rules)
with tracer.trace("test") as span:
    pass
assert span.get_tag("_dd.p.dm") == "-0"
assert span.context.sampling_priority == 1
        """,
        env=env,
    )
    assert status == 0, err.decode("utf-8")


def test_remoteconfig_global_sample_rate_and_rules(ddtrace_run_python_code_in_subprocess):
    """There is complex logic regarding the interaction between setting new
    sample rates and rules with remote config.
    """
    env = os.environ.copy()
    env.update({"DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.9, "name":"rules"}, {"sample_rate":0.8}]'})

    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace import config, tracer
from ddtrace._trace.sampler import DatadogSampler
from tests.internal.test_settings import _base_rc_config, _deleted_rc_config, call_apm_tracing_rc

# Ensure that sampling rule with operation name "rules" is used
with tracer.trace("rules") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.9
assert span.get_tag("_dd.p.dm") == "-3"
# Ensure that the global sampling rule is used
with tracer.trace("sample_rate") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.8
assert span.get_tag("_dd.p.dm") == "-3"
# Override all sampling rules set via env var with a new rule
call_apm_tracing_rc(_base_rc_config({"tracing_sampling_rules":[
        {
            "service": "*",
            "name": "rules",
            "resource": "*",
            "provenance": "customer",
            "sample_rate": 0.7,
        }
        ]}), config)
# Ensure that the sampling rule from the remote config is used
with tracer.trace("rules") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.7
assert span.get_tag("_dd.p.dm") == "-11"
# Ensure that the default sampling rate of 0.9 is overwritten by rc
with tracer.trace("sample_rate") as span:
    pass
assert span.get_metric("_dd.rule_psr") is None
assert span.get_tag("_dd.p.dm") == "-0"

# Set a new default sampling rate via rc
call_apm_tracing_rc(_base_rc_config({"tracing_sampling_rate": 0.2}), config)
# Ensure that the new default sampling rate is used
with tracer.trace("sample_rate") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.2
assert span.get_tag("_dd.p.dm") == "-3"
# Ensure the previous sampling rule with operation name "rules" is not used
with tracer.trace("rules") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.2
assert span.get_tag("_dd.p.dm") == "-3"

# Set a new sampling rules via rc
call_apm_tracing_rc(_base_rc_config({"tracing_sampling_rate": 0.3}), config)
# Ensure that the new default sampling rate is used
with tracer.trace("sample_rate") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.3
assert span.get_tag("_dd.p.dm") == "-3"
# Ensure the previous sampling rule with operation name "rules" is not used
with tracer.trace("rules") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.3
assert span.get_tag("_dd.p.dm") == "-3"

# Remove all sampling rules from remote config
call_apm_tracing_rc(_base_rc_config({}), config)
# Ensure that the default sampling rate set via env vars is used
with tracer.trace("rules") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.9
assert span.get_tag("_dd.p.dm") == "-3"
# Ensure that the sampling rule matching operation names set via env vars is used
with tracer.trace("sample_rate") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.8
assert span.get_tag("_dd.p.dm") == "-3"

# Test swtting dynamic and customer sampling rules
call_apm_tracing_rc(_base_rc_config({"tracing_sampling_rules":[
        {
            "service": "*",
            "name": "rules_dynamic",
            "resource": "*",
            "provenance": "dynamic",
            "sample_rate": 0.1,
        },
        {
            "service": "*",
            "name": "rules_customer",
            "resource": "*",
            "provenance": "customer",
            "sample_rate": 0.6,
        }
        ]}), config)
# Test sampling rule with dynamic providence
with tracer.trace("rules_dynamic") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.1
assert span.get_tag("_dd.p.dm") == "-12"
# Test sampling rule with customer providence
with tracer.trace("rules_customer") as span:
    pass
assert span.get_metric("_dd.rule_psr") == 0.6
assert span.get_tag("_dd.p.dm") == "-11"
# Test span that does not match any sampling rule
with tracer.trace("sample_rate") as span:
    pass
assert span.get_metric("_dd.rule_psr") is None
assert span.get_tag("_dd.p.dm") == "-0"
         """,
        env=env,
    )
    assert status == 0, err.decode("utf-8")


def test_remoteconfig_custom_tags(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    env.update({"DD_TAGS": "team:apm"})
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace import config, tracer
from tests.internal.test_settings import _base_rc_config, call_apm_tracing_rc

with tracer.trace("test") as span:
    pass
assert span.get_tag("team") == "apm"

call_apm_tracing_rc(_base_rc_config({"tracing_tags": ["team:onboarding"]}), config)

with tracer.trace("test") as span:
    pass
assert span.get_tag("team") == "onboarding", span._meta

call_apm_tracing_rc(_base_rc_config({}), config)
with tracer.trace("test") as span:
    pass
assert span.get_tag("team") == "apm"
        """,
        env=env,
    )
    assert status == 0, f"err={err.decode('utf-8')} out={out.decode('utf-8')}"


def test_remoteconfig_tracing_enabled(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    env.update({"DD_TRACE_ENABLED": "true"})
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace import config, tracer
from tests.internal.test_settings import _base_rc_config, call_apm_tracing_rc

assert tracer.enabled is True

call_apm_tracing_rc(_base_rc_config({"tracing_enabled": "false"}), config)

assert tracer.enabled is False

call_apm_tracing_rc(_base_rc_config({"tracing_enabled": "true"}), config)

assert tracer.enabled is False
        """,
        env=env,
    )
    assert status == 0, f"err={err.decode('utf-8')} out={out.decode('utf-8')}"


def test_remoteconfig_logs_injection_jsonlogger(ddtrace_run_python_code_in_subprocess):
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
import logging
from pythonjsonlogger import jsonlogger
from ddtrace import config, tracer
from tests.internal.test_settings import _base_rc_config, call_apm_tracing_rc

log = logging.getLogger()
log.level = logging.CRITICAL
logHandler = logging.StreamHandler(); logHandler.setFormatter(jsonlogger.JsonFormatter())
log.addHandler(logHandler)
# Enable logs injection
call_apm_tracing_rc(_base_rc_config({"log_injection_enabled": True}), config)
with tracer.trace("test") as span:
    print(span.trace_id)
    log.critical("Hello, World!")
# Disable logs injection
call_apm_tracing_rc(_base_rc_config({"log_injection_enabled": False}), config)
with tracer.trace("test") as span:
    print(span.trace_id)
    log.critical("Hello, World!")
"""
    )

    assert status == 0, err
    trace_id = "{:032x}".format(int(out.decode("utf-8").strip().split("\n")[0]))
    log_enabled, log_disabled = map(json.loads, err.decode("utf-8").strip().split("\n")[0:2])
    assert log_enabled["dd.trace_id"] == trace_id
    assert "dd.trace_id" not in log_disabled


def test_remoteconfig_logs_injection_std_logger(ddtrace_run_python_code_in_subprocess):
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
import logging
from ddtrace import config, tracer
from tests.internal.test_settings import _base_rc_config, call_apm_tracing_rc

# The correlation fields (dd.service, dd.trace_id, ...) are filled in by the tracer's log injection.
DD_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] [%(filename)s:%(lineno)d] {}- %(message)s".format(
    "[dd.service=%(dd.service)s dd.env=%(dd.env)s dd.version=%(dd.version)s"
    " dd.trace_id=%(dd.trace_id)s dd.span_id=%(dd.span_id)s] "
)
logging.basicConfig(format=DD_LOG_FORMAT, level=logging.CRITICAL)
log = logging.getLogger()
# Enable logs injection
call_apm_tracing_rc(_base_rc_config({"log_injection_enabled": True}), config)
# Generate a new log
log.critical("Hello, World!")
# Disable logs injection
call_apm_tracing_rc(_base_rc_config({"log_injection_enabled": False}), config)
# Unset the DD_LOG_FORMAT formatter
for handler in logging.root.handlers:
    handler.setFormatter(logging.Formatter())
# Generate a new log
log.critical("Hi Friend!")
"""
    )

    assert status == 0, err
    err_str = err.decode("utf-8").splitlines()
    assert len(err_str) == 2, err_str
    for val in ("dd.service=", "dd.env=", "dd.version=", "dd.trace_id=", "dd.span_id="):
        assert val in err_str[0], f"log injection should be enabled here: {val} is in {err_str[0]}"
        assert val not in err_str[1], f"log injection should NOT be enabled: {val} is not in {err_str[1]}"


def test_remoteconfig_header_tags(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    env.update({"DD_TRACE_HEADER_TAGS": "X-Header-Tag-419:env_set_tag_name"})
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace import config, tracer
from ddtrace.contrib import trace_utils
from tests.internal.test_settings import _base_rc_config, call_apm_tracing_rc

with tracer.trace("test") as span:
    trace_utils.set_http_meta(span,
                              config.falcon,  # randomly chosen http integration config
                              request_headers={"X-Header-Tag-420": "foobarbanana", "X-Header-Tag-419": "helloworld"})
assert span.get_tag("header_tag_420") is None
assert span.get_tag("env_set_tag_name") == "helloworld"

config._http._reset()
config._header_tag_name.cache_clear()
call_apm_tracing_rc(_base_rc_config({"tracing_header_tags":
    [{"header": "X-Header-Tag-420", "tag_name":"header_tag_420"}]}), config)

with tracer.trace("test_rc_override") as span2:
    trace_utils.set_http_meta(span2,
                              config.falcon,  # randomly chosen http integration config
                              request_headers={"X-Header-Tag-420": "foobarbanana", "X-Header-Tag-419": "helloworld"})
assert span2.get_tag("header_tag_420") == "foobarbanana", span2._meta
assert span2.get_tag("env_set_tag_name") is None

config._http._reset()
config._header_tag_name.cache_clear()
call_apm_tracing_rc(_base_rc_config({}), config)

with tracer.trace("test") as span3:
    trace_utils.set_http_meta(span3,
                              config.falcon,  # randomly chosen http integration config
                              request_headers={"X-Header-Tag-420": "foobarbanana", "X-Header-Tag-419": "helloworld"})
assert span3.get_tag("header_tag_420") is None
assert span3.get_tag("env_set_tag_name") == "helloworld"
        """,
        env=env,
    )
    assert status == 0, f"err={err.decode('utf-8')} out={out.decode('utf-8')}"


def test_config_public_properties_and_methods():
    # Regression test to prevent unexpected changes to public attributes in Config
    # By default most attributes should be private and set via Environment Variables
    from ddtrace.internal.settings._config import Config

    public_attrs = set()
    c = Config()
    # Check for public attributes in Config
    for attr in dir(c):
        if not attr.startswith("_") and not attr.startswith("__"):
            public_attrs.add(attr)
    # Check for public keys in Config._config
    for key in c._config:
        if not key.startswith("_"):
            public_attrs.add(key)

    assert public_attrs == {
        "service",
        "service_mapping",
        "env",
        "tags",
        "version",
    }, public_attrs


@pytest.mark.subprocess()
def test_remoteconfig_debug_logging():
    from unittest import mock

    with mock.patch("ddtrace._trace.product.log") as mock_log:
        from ddtrace import config
        import ddtrace.auto  # noqa: F401
        from tests.internal.test_settings import _base_rc_config
        from tests.internal.test_settings import call_apm_tracing_rc

        rc_configs = {
            "log_injection_enabled": False,
            "tracing_sampling_rate": 0.3,
            "tracing_enabled": "false",
            "tracing_header_tags": [{"header": "X-Header-Tag-420", "tag_name": "header_tag_420"}],
            "tracing_tags": ["team:onboarding"],
        }

        for _ in range(3):
            # Attempt to set the same RC Configurations multiple times. This mimics the behavior
            # of the agent where all the current RC configurations are returned periodically.
            call_apm_tracing_rc(
                _base_rc_config(rc_configs),
                config,
            )
    # Ensure APM Tracing Remote Config debug logs are generated
    expected_logs = [
        # Tracer configurations are only updated once (calls with duplicate values should be ignored)
        mock.call(
            "Updated tracer sampler (id: %s, rules: %s) sampling rules via remote_config: %s.",
            mock.ANY,
            mock.ANY,
            '[{"sample_rate": 0.3}]',
        ),
        mock.call("Updated tracer tags via remote_config: %s", {"team": "onboarding"}),
        mock.call("Tracing disabled via remote_config. Config: %s Value: %s", "_tracing_enabled", False),
        mock.call(
            "Updated HTTP header tags configuration via remote_config: %s", {"X-Header-Tag-420": "header_tag_420"}
        ),
        mock.call("Updated logs injection configuration via remote_config: %s", False),
        # 3 payloads should be received generating 3 debug logs.
        mock.call(
            "APM Tracing Received: %s from the Agent",
            rc_configs,
        ),
        mock.call(
            "APM Tracing Received: %s from the Agent",
            rc_configs,
        ),
        mock.call(
            "APM Tracing Received: %s from the Agent",
            rc_configs,
        ),
    ]
    assert sorted(mock_log.debug.call_args_list) == sorted(expected_logs), (
        f"expected: {expected_logs} got: {mock_log.debug.call_args_list}"
    )


class _TestConfig(DDConfig):
    __prefix__ = "ddtest"

    flag = DDConfig.v(bool, "flag", default=False)
    count = DDConfig.v(int, "count", default=0)


class _TestParentConfig(DDConfig):
    __prefix__ = "ddtestparent"

    class _TestSubConfig(DDConfig):
        __prefix__ = "sub"
        __item__ = "sub"

        flag = DDConfig.v(bool, "flag", default=False)


def test_parsed_reflects_stable_source_values(monkeypatch):
    monkeypatch.setenv("DDTEST_FLAG", "true")
    monkeypatch.setenv("DDTEST_COUNT", "42")

    cfg = _TestConfig()

    assert getattr(cfg, "flag") is True
    assert getattr(cfg, "count") == 42
    assert cfg.parsed.flag is True
    assert cfg.parsed.count == 42


def test_parsed_unaffected_by_runtime_override(monkeypatch):
    monkeypatch.setenv("DDTEST_FLAG", "true")
    monkeypatch.setenv("DDTEST_COUNT", "7")

    cfg = _TestConfig()

    setattr(cfg, "flag", False)
    setattr(cfg, "count", 99)

    assert getattr(cfg, "flag") is False
    assert getattr(cfg, "count") == 99
    assert cfg.parsed.flag is True
    assert cfg.parsed.count == 7


def test_parsed_uses_defaults_when_env_not_set():
    cfg = _TestConfig()

    assert cfg.parsed.flag is False
    assert cfg.parsed.count == 0


def test_parsed_nested_config_accessed_via_sub_config():
    # parsed only holds scalar (EnvVariable / DerivedVariable) items defined
    # directly on the config class.  Nested sub-configs are not included.
    # Their original values must be reached through the sub-config's own
    # .parsed namespace, not through the parent's .parsed.
    cfg = _TestParentConfig()
    sub = cfg.sub
    parent_parsed = cfg.parsed

    # The sub-config's parsed namespace reflects its original values.
    assert sub.parsed.flag is False

    # A runtime override on the live sub-config does not affect its parsed snapshot.
    sub.flag = True
    assert sub.flag is True
    assert sub.parsed.flag is False

    # The parent's parsed namespace has no sub attribute — nested configs are
    # intentionally excluded.
    with pytest.raises(AttributeError):
        _ = parent_parsed.sub


@pytest.mark.subprocess(env={"DD_VERSION": "b"})
def test_get_configuration_from_disk_managed_stable_config_priority():
    """
    Verify the order:
    local stable config < environment variables < managed stable config
    """
    import os
    import tempfile

    # Create managed config
    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="managed_config") as managed_config:
        managed_config.write(
            b"""
config_id: "123"
apm_configuration_default:
  DD_VERSION: "c"
"""
        )
        managed_config.flush()

        # Create local config
        with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="local_config") as local_config:
            local_config.write(
                b"""
apm_configuration_default:
  DD_VERSION: "a"
  """
            )
            local_config.flush()
            # Ensure managed and local configs can be discovered via envars
            os.environ["_DD_SC_LOCAL_FILE_OVERRIDE"] = local_config.name
            os.environ["_DD_SC_MANAGED_FILE_OVERRIDE"] = managed_config.name
            # Import ddtrace to apply configuration
            from ddtrace import config

            # Ensure managed configuration takes precedence over local config and envars
            assert config.version == "c", f"Expected DD_VERSION to be 'c' but got {config.version}"


@pytest.mark.subprocess(parametrize={"DD_TRACE_DEBUG": ["TRUE", "1"]}, err=None)
def test_get_configuration_debug_logs():
    """
    Verify stable config debug log enablement
    """
    import os
    import sys
    import tempfile

    from tests.utils import call_program

    # Create managed config
    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="managed_config") as managed_config:
        managed_config.write(
            b"""
apm_configuration_default:
  DD_VERSION: "c"
"""
        )
        managed_config.flush()

        env = os.environ.copy()
        env["_DD_SC_MANAGED_FILE_OVERRIDE"] = managed_config.name

        _, err, status, _ = call_program(sys.executable, "-c", "import ddtrace", env=env)
        assert status == 0, err
        assert b"Read the following static config: StableConfig" in err
        assert b'ConfigMap([("DD_VERSION", "c")]), tags: {}, rules: [] }' in err
        assert b"configurator: Configurator { debug_logs: true }" in err


@pytest.mark.subprocess(parametrize={"DD_VERSION": ["b", None]})
def test_get_configuration_from_disk_local_config_priority():
    """
    Verify the order:
    local stable config < environment variables
    """
    import os
    import tempfile

    # Create local config
    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="local_config") as local_config:
        local_config.write(
            b"""
apm_configuration_default:
  DD_VERSION: "a"
"""
        )
        local_config.flush()
        # Ensure managed and local configs can be discovered via envars
        os.environ["_DD_SC_LOCAL_FILE_OVERRIDE"] = local_config.name
        # Import ddtrace to apply configuration
        from ddtrace import config

        # Ensure environment variables takes precedence over local config and envars
        if "DD_VERSION" in os.environ:
            assert config.version == "b", f"Expected DD_VERSION to be 'b' but got {config.version}"
        else:
            assert config.version == "a", f"Expected DD_VERSION to be 'a' but got {config.version}"


@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://collector:4318/v1/logs"})
def test_get_configuration_from_disk_empty_otel_setting_is_unset():
    """
    Verify that an empty OpenTelemetry setting in a stable configuration file is unset, like an empty
    OpenTelemetry environment variable, so it doesn't hide the value of the environment
    """
    import os
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="managed_config") as managed_config:
        managed_config.write(
            b"""
apm_configuration_default:
  OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: ""
  DD_VERSION: ""
"""
        )
        managed_config.flush()
        os.environ["_DD_SC_MANAGED_FILE_OVERRIDE"] = managed_config.name

        from ddtrace.internal.settings._core import FLEET_CONFIG
        from ddtrace.internal.telemetry import get_config

        assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in FLEET_CONFIG, FLEET_CONFIG
        # An empty Datadog setting keeps its value
        assert FLEET_CONFIG["DD_VERSION"] == "", FLEET_CONFIG
        endpoint = get_config("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", report_telemetry=False)
        assert endpoint == "http://collector:4318/v1/logs", endpoint


@pytest.mark.subprocess()
def test_get_configuration_from_disk__host_selector():
    """
    Verify local configurations can be read from a file
    """
    import os
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="local_config") as local_config:
        local_config.write(
            b"""
apm_configuration_default:
  DD_RUNTIME_METRICS_ENABLED: true
"""
        )
        local_config.flush()
        # Provide the local config via an environment variable
        os.environ["_DD_SC_LOCAL_FILE_OVERRIDE"] = local_config.name
        # Ensure runtime metrics is enabled (default value is False)
        from ddtrace import config

        assert config._runtime_metrics_enabled is True, (
            f"Expected _runtime_metrics_enabled to be True but got {config._runtime_metrics_enabled}"
        )


@pytest.mark.subprocess()
def test_get_configuration_from_disk__service_selector_match():
    # First test -- config matches & should be returned
    import os
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="local_config") as local_config:
        local_config.write(
            b"""
rules:
  - selectors:
    - origin: language
      matches:
        - python
      operator: equals
    configuration:
      DD_VERSION: my-version
"""
        )
        local_config.flush()
        os.environ["_DD_SC_LOCAL_FILE_OVERRIDE"] = local_config.name

        from ddtrace import config

        assert config.version == "my-version", f"Expected DD_VERSION to be 'my-version' but got {config.version}"


@pytest.mark.subprocess()
def test_get_configuration_from_disk__service_selector_not_matched():
    # Second test -- config does not match & should not be returned
    import os
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".yaml", prefix="local_config") as local_config:
        local_config.write(
            b"""
rules:
  - selectors:
    - origin: language
      matches:
        - nodejs
      operator: equals
    configuration:
      DD_VERSION: my-version
"""
        )
        local_config.flush()
        os.environ["_DD_SC_LOCAL_FILE_OVERRIDE"] = local_config.name

        from ddtrace import config

        assert config.version != "my-version", f"Expected DD_VERSION to be 'my-version' but got {config.version}"
