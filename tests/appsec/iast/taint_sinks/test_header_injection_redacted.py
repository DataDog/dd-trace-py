from unittest.mock import ANY

import pytest

from ddtrace.appsec._iast._evidence_redaction._sensitive_handler import SensitiveHandler
from ddtrace.appsec._iast._evidence_redaction.header_injection_sensitive_analyzer import (
    header_injection_sensitive_analyzer,
)
from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking import str_to_origin
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast.constants import MAX_REDACTION_VALUE_LENGTH
from ddtrace.appsec._iast.constants import VULN_HEADER_INJECTION
from ddtrace.appsec._iast.reporter import IastSpanReporter
from ddtrace.appsec._iast.reporter import Location
from ddtrace.appsec._iast.reporter import Vulnerability
from ddtrace.appsec._iast.taint_sinks.header_injection import HeaderInjection
from tests.appsec.iast.iast_utils import _get_iast_data
from tests.appsec.iast.taint_sinks._taint_sinks_utils import _taint_pyobject_multiranges
from tests.appsec.iast.taint_sinks._taint_sinks_utils import get_parametrize


@pytest.mark.parametrize(
    "header_name, header_value",
    [
        ("test", "aaaaaaaaaaaaaa"),
        ("test2", "9944b09199c62bcf9418ad846dd0e4bbdfc6ee4b"),
    ],
)
def test_header_injection_redact_excluded(header_name, header_value, iast_context_defaults):
    header_value_tainted = taint_pyobject(pyobject=header_value, source_name="SomeName", source_value=header_value)
    ev = Evidence(value=add_aspect(header_name, add_aspect(": ", header_value_tainted)))
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_HEADER_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result == {
        "sources": [{"name": "SomeName", "origin": OriginType.PARAMETER, "value": header_value}],
        "vulnerabilities": [
            {
                "evidence": {"valueParts": [{"value": header_name + ": "}, {"source": 0, "value": header_value}]},
                "hash": ANY,
                "location": {"line": ANY, "path": "foobar.py", "spanId": ANY},
                "type": VULN_HEADER_INJECTION,
            }
        ],
    }


@pytest.mark.parametrize(
    "header_name, header_value, value_part",
    [
        (
            "WWW-Authenticate",
            'Basic realm="api"',
            [{"value": "WWW-Authenticate: "}, {"pattern": "abcdefghijklmnopq", "redacted": True, "source": 0}],
        ),
        (
            "Authorization",
            "Token 9944b09199c62bcf9418ad846dd0e4bbdfc6ee4b",
            [
                {"value": "Authorization: "},
                {
                    "pattern": "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRST",
                    "redacted": True,
                    "source": 0,
                },
            ],
        ),
    ],
)
def test_common_django_header_injection_redact(header_name, header_value, value_part, iast_context_defaults):
    header_value_tainted = taint_pyobject(pyobject=header_value, source_name="SomeName", source_value=header_value)
    ev = Evidence(value=add_aspect(header_name, add_aspect(": ", header_value_tainted)))
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_HEADER_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result == {
        "sources": [{"name": "SomeName", "origin": OriginType.PARAMETER, "pattern": ANY, "redacted": True}],
        "vulnerabilities": [
            {
                "evidence": {"valueParts": value_part},
                "hash": ANY,
                "location": {"line": ANY, "path": "foobar.py", "spanId": ANY},
                "type": VULN_HEADER_INJECTION,
            }
        ],
    }


@pytest.mark.parametrize(
    "evidence_input,sources_expected,vulnerabilities_expected,element",
    list(get_parametrize(VULN_HEADER_INJECTION)),
)
def test_header_injection_redaction_suite(
    iast_context_defaults, evidence_input, sources_expected, vulnerabilities_expected, element
):
    tainted_object = _taint_pyobject_multiranges(
        evidence_input["value"],
        [
            (
                input_ranges["iinfo"]["parameterName"],
                input_ranges["iinfo"]["parameterValue"],
                str_to_origin(input_ranges["iinfo"]["type"]),
                input_ranges["start"],
                input_ranges["end"] - input_ranges["start"],
            )
            for input_ranges in evidence_input["ranges"]
        ],
    )

    assert is_pyobject_tainted(tainted_object)

    HeaderInjection.report(tainted_object)

    data = _get_iast_data()

    vulnerability = list(data["vulnerabilities"])[0]
    source = list(data["sources"])[0]
    source["origin"] = origin_to_str(source["origin"])

    assert vulnerability["type"] == VULN_HEADER_INJECTION
    assert vulnerability["evidence"] == vulnerabilities_expected["evidence"]
    assert source == sources_expected


@pytest.mark.parametrize(
    "evidence_value,expected",
    [
        ("Authorization:", []),
        ("Authorization: ", []),
        ("password", []),
        (": Bearer secret_token", [{"start": 2, "end": 21}]),
        ("X-Custom: " + "a" * MAX_REDACTION_VALUE_LENGTH, []),
        (
            "X-Custom: " + "a" * (MAX_REDACTION_VALUE_LENGTH + 1),
            [{"start": 10, "end": 10 + MAX_REDACTION_VALUE_LENGTH + 1}],
        ),
        ("X-Custom: ok\r\nAuthorization: Bearer secret_token", [{"start": 10, "end": 48}]),
    ],
)
def test_header_analyzer_separator_and_boundary_cases(evidence_value, expected):
    handler = SensitiveHandler()
    ranges = header_injection_sensitive_analyzer(
        Evidence(value=evidence_value),
        handler._name_pattern,
        handler._value_pattern,
    )
    assert ranges == expected
