import re
import time

import pytest

from ddtrace.appsec._iast._evidence_redaction.sql_sensitive_analyzer import _postgresql_dollar_literals
from ddtrace.appsec._iast._evidence_redaction.sql_sensitive_analyzer import patterns
from ddtrace.appsec._iast._evidence_redaction.sql_sensitive_analyzer import sql_sensitive_analyzer
from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking import str_to_origin
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast.constants import DBAPI_PSYCOPG
from ddtrace.appsec._iast.constants import DBAPI_SQLITE
from ddtrace.appsec._iast.constants import VULN_SQL_INJECTION
from ddtrace.appsec._iast.reporter import IastSpanReporter
from ddtrace.appsec._iast.reporter import Location
from ddtrace.appsec._iast.reporter import Vulnerability
from ddtrace.appsec._iast.taint_sinks.sql_injection import SqlInjection
from tests.appsec.iast.iast_utils import _get_iast_data
from tests.appsec.iast.taint_sinks._taint_sinks_utils import _taint_pyobject_multiranges
from tests.appsec.iast.taint_sinks._taint_sinks_utils import get_parametrize
from tests.utils import override_global_config


# Known evidence mismatches (strict xfail):
# - sql_sensitive_analyzer dialect/escaping gaps: '' and MySQL \" quotes, Oracle q'...' and Postgres dollar-quoting
# - "Query with multiple ranges and literals": default MySQL dialect treats "super user id" as a string literal,
#   and its 60-char untainted prefix also exceeds SensitiveHandler's 45-char VALUE_MAX_LENGTH threshold
_SQL_EVIDENCE_XFAIL_DESCRIPTIONS = frozenset(
    {
        "Query with escaped string literal",
        "$1 query with escaped string literal",
        "$1 query with arbitrary escaped string literal",
        "$1 query with matched escaped string literal (< and >)",
        "$1 query with escaped string literal $2",
        "Query with multiple ranges and literals",
    }
)


@pytest.mark.parametrize(
    "evidence_input,sources_expected,vulnerabilities_expected,element",
    list(get_parametrize(VULN_SQL_INJECTION)),
)
def test_sqli_redaction_suite(
    evidence_input, sources_expected, vulnerabilities_expected, iast_context_defaults, element
):
    with override_global_config(dict(_iast_deduplication_enabled=False, _iast_max_vulnerabilities_per_requests=1000)):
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

        assert SqlInjection.report(tainted_object)

        data = _get_iast_data()
        vulnerability = list(data["vulnerabilities"])[0]
        source = list(data["sources"])[0]
        source["origin"] = origin_to_str(source["origin"])

        assert vulnerability["type"] == VULN_SQL_INJECTION
        assert source == sources_expected
        if element["description"] in _SQL_EVIDENCE_XFAIL_DESCRIPTIONS:
            if vulnerability["evidence"] != vulnerabilities_expected["evidence"]:
                pytest.xfail("Known SQL analyzer / VALUE_MAX_LENGTH evidence mismatch")
            pytest.fail(
                f"Expected evidence mismatch for {element['description']!r} now passes; "
                "remove it from _SQL_EVIDENCE_XFAIL_DESCRIPTIONS"
            )
        assert vulnerability["evidence"] == vulnerabilities_expected["evidence"]


@pytest.mark.parametrize("dialect", [DBAPI_SQLITE, DBAPI_PSYCOPG])
@pytest.mark.parametrize(
    "literal", ["12.345E3", "12.345E+3", "12.345E-3", "12E-3", "1e10", "1.e2", "-.5e+2", "+1.E-2", "1e2F", "1e2d"]
)
def test_sql_sensitive_analyzer_redacts_whole_exponent_literal(dialect, literal):
    prefix = "SELECT "
    evidence = Evidence(value=prefix + literal + " AS result", dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [{"start": len(prefix), "end": len(prefix) + len(literal)}]


@pytest.mark.parametrize("dialect", [DBAPI_SQLITE, DBAPI_PSYCOPG])
@pytest.mark.parametrize("suffix", ["E", "e+", "E-", "e10foo"])
def test_sql_sensitive_analyzer_does_not_extend_redaction_past_mantissa(dialect, suffix):
    prefix = "SELECT E10, name1e10, item_1E2, "
    evidence = Evidence(value=prefix + "1" + suffix, dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [{"start": len(prefix), "end": len(prefix) + 1}]


@pytest.mark.parametrize("dialect", [DBAPI_SQLITE, DBAPI_PSYCOPG])
def test_sql_sensitive_analyzer_redacts_a_closed_block_comment_then_literals_after_an_unclosed_one(dialect):
    evidence = Evidence(value="SELECT /* a */ 1 /* '2'", dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [
        {"start": 9, "end": 12},
        {"start": 15, "end": 16},
        {"start": 21, "end": 22},
    ]


@pytest.mark.parametrize("dialect", [DBAPI_SQLITE, DBAPI_PSYCOPG])
def test_sql_sensitive_analyzer_redacts_literals_after_an_unclosed_block_comment(dialect):
    evidence = Evidence(value="SELECT 1 /* a '2' /* 3", dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [
        {"start": 7, "end": 8},
        {"start": 15, "end": 16},
        {"start": 21, "end": 22},
    ]


@pytest.mark.parametrize("dialect", [DBAPI_SQLITE, DBAPI_PSYCOPG])
@pytest.mark.parametrize("value", ["x/*" * 20_000, "$" * 40_000], ids=["unclosed-comments", "dollars"])
def test_sql_sensitive_analyzer_takes_linear_time(dialect, value):
    start = time.perf_counter()
    sql_sensitive_analyzer(Evidence(value=value, dialect=dialect), None, None)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize("dialect", [DBAPI_SQLITE, DBAPI_PSYCOPG])
def test_sql_patterns_take_linear_time_on_their_own(dialect):
    start = time.perf_counter()
    patterns[dialect][0].sub("", "x/*" * 20_000)
    assert time.perf_counter() - start < 1


def _sql_ranges(query: str, dialect: str = DBAPI_PSYCOPG) -> list[dict[str, int]]:
    unused_pattern = re.compile("")
    return sql_sensitive_analyzer(Evidence(value=query, dialect=dialect), unused_pattern, unused_pattern)


@pytest.mark.parametrize(
    ("tag", "body"),
    [("$$", ""), ("$$", "first\nsecond"), ("$Tag_1$", "first$tag_1$\n$other$second$"), ("$é$", "sample")],
)
def test_postgresql_dollar_quoted_literal(tag: str, body: str) -> None:
    prefix = "SELECT " + tag
    query = prefix + body + tag + ", 7"
    assert _sql_ranges(query) == [
        {"start": len(prefix), "end": len(prefix) + len(body)},
        {"start": len(query) - 1, "end": len(query)},
    ]


def test_postgresql_unmatched_dollar_tag_preserves_later_ranges() -> None:
    query = "SELECT $open$, column$item$, \"column 7 $item$\", $item$sample$item$, 'last'"
    assert _sql_ranges(query) == [
        {"start": query.index(word), "end": query.index(word) + len(word)} for word in ("7", "sample", "last")
    ]


def test_postgresql_reused_tag_preserves_ordinary_ranges() -> None:
    query = "SELECT $q$first 42$q$, 'middle', $q$last$q$"
    assert _sql_ranges(query) == [
        {"start": query.index(word), "end": query.index(word) + len(word)} for word in ("first 42", "middle", "last")
    ]


@pytest.mark.parametrize(
    "fragment",
    [r"E'April\'s $q$label$q$'", "E'April'\n" + r"'May\'s $q$label$q$'", "/* outer /* inner */ $q$label$q$ */"],
)
def test_postgresql_labels_in_strings_and_comments_are_not_dollar_literals(fragment: str) -> None:
    assert _postgresql_dollar_literals(fragment) == []


@pytest.mark.parametrize("newline", ["\r", "\n", "\r\n"])
def test_postgresql_dollar_literal_after_line_comment(newline: str) -> None:
    prefix = "-- heading" + newline + "SELECT $$"
    assert _postgresql_dollar_literals(prefix + "label$$") == [
        (len(prefix) - 2, len(prefix), len(prefix) + len("label"), len(prefix) + len("label$$"))
    ]


def test_postgresql_dollar_literal_with_quote_does_not_desync_later_literals() -> None:
    query = (
        "select * from users where username = $$I'm an escaped string$$ "
        "and common_name = 'doe' or last_name = $TEST$I'm another escaped string$$$TEST$"
    )
    assert [query[r["start"] : r["end"]] for r in _sql_ranges(query)] == [
        "I'm an escaped string",
        "doe",
        "I'm another escaped string$$",
    ]


def test_dollar_quoted_literals_are_postgresql_only() -> None:
    assert _sql_ranges("SELECT $$sample$$", DBAPI_SQLITE) == []


def test_postgresql_dollar_quoted_literal_redacted_in_report(iast_context_defaults) -> None:
    tainted_secret = taint_pyobject(pyobject="secret", source_name="note", source_value="secret")
    query = add_aspect("SELECT $tag$", add_aspect(tainted_secret, "$tag$"))
    vuln = Vulnerability(
        type=VULN_SQL_INJECTION,
        evidence=Evidence(value=query, dialect=DBAPI_PSYCOPG),
        location=Location(path="foobar.py", line=35, spanId=123),
    )
    report = IastSpanReporter(vulnerabilities={vuln})
    report.add_ranges_to_evidence_and_extract_sources(vuln)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"][0]["evidence"] == {
        "valueParts": [
            {"value": "SELECT $tag$"},
            {"redacted": True, "source": 0, "pattern": "abcdef"},
            {"value": "$tag$"},
        ]
    }
    assert result["sources"] == [
        {"name": "note", "origin": OriginType.PARAMETER, "redacted": True, "pattern": "abcdef"}
    ]


def test_redacted_report_no_match(iast_context_defaults):
    string_evicence = taint_pyobject(
        pyobject="SomeEvidenceValue", source_name="source_name", source_value="SomeEvidenceValue"
    )
    ev = Evidence(value=string_evicence)
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {"valueParts": [{"source": 0, "value": "SomeEvidenceValue"}]}

    for v in result["sources"]:
        assert v == {"name": "source_name", "origin": OriginType.PARAMETER, "value": "SomeEvidenceValue"}


def test_redacted_report_source_name_match(iast_context_defaults):
    string_evicence = taint_pyobject(pyobject="'SomeEvidenceValue'", source_name="secret", source_value="SomeValue")
    ev = Evidence(value=string_evicence)
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {"valueParts": [{"pattern": "*******************", "redacted": True, "source": 0}]}

    for v in result["sources"]:
        assert v == {"name": "secret", "origin": OriginType.PARAMETER, "pattern": "abcdefghi", "redacted": True}


def test_redacted_report_source_value_match(iast_context_defaults):
    string_evicence = taint_pyobject(
        pyobject="'SomeEvidenceValue'", source_name="SomeName", source_value="somepassword"
    )
    ev = Evidence(value=string_evicence)
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {"valueParts": [{"pattern": "*******************", "redacted": True, "source": 0}]}

    for v in result["sources"]:
        assert v == {"name": "SomeName", "origin": OriginType.PARAMETER, "pattern": "abcdefghijkl", "redacted": True}


def test_redacted_report_evidence_value_match_also_redacts_source_value(iast_context_defaults):
    string_evicence = taint_pyobject(
        pyobject="'SomeSecretPassword'", source_name="SomeName", source_value="SomeSecretPassword"
    )
    ev = Evidence(value=string_evicence)
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {"valueParts": [{"pattern": "********************", "redacted": True, "source": 0}]}

    for v in result["sources"]:
        assert v == {
            "name": "SomeName",
            "origin": OriginType.PARAMETER,
            "pattern": "abcdefghijklmnopqr",
            "redacted": True,
        }


def test_redacted_report_valueparts(iast_context_defaults):
    string_evicence = taint_pyobject(pyobject="1234", source_name="SomeName", source_value="SomeValue")

    ev = Evidence(value=add_aspect("SELECT * FROM users WHERE password = '", add_aspect(string_evicence, ":{SHA1}'")))
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {
            "valueParts": [
                {"value": "SELECT * FROM users WHERE password = '"},
                {"pattern": "****", "redacted": True, "source": 0},
                {"redacted": True},
                {"value": "'"},
            ]
        }

    for v in result["sources"]:
        assert v == {"name": "SomeName", "origin": OriginType.PARAMETER, "pattern": "abcdefghi", "redacted": True}


def test_redacted_report_valueparts_username_not_tainted(iast_context_defaults):
    string_evicence = taint_pyobject(pyobject="secret", source_name="SomeName", source_value="SomeValue")

    string_tainted = add_aspect(
        "SELECT * FROM users WHERE username = '",
        add_aspect("pepito", add_aspect("' AND password = '", add_aspect(string_evicence, "'"))),
    )
    ev = Evidence(value=string_tainted, dialect="POSTGRES")
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {
            "valueParts": [
                {"value": "SELECT * FROM users WHERE username = '"},
                {"redacted": True},
                {"value": "' AND password = '"},
                {"pattern": "******", "redacted": True, "source": 0},
                {"value": "'"},
            ]
        }

    for v in result["sources"]:
        assert v == {"name": "SomeName", "origin": OriginType.PARAMETER, "pattern": "abcdefghi", "redacted": True}


@pytest.mark.parametrize("password_first", [True, False])
def test_redacted_report_only_clears_redacted_source_values(iast_context_defaults, password_first):
    password = taint_pyobject(
        pyobject="hunter", source_name="password", source_value="hunter", source_origin=OriginType.PARAMETER
    )
    order_by = taint_pyobject(
        pyobject="id", source_name="order_by", source_value="id", source_origin=OriginType.PARAMETER
    )

    if password_first:
        string_tainted = add_aspect(
            add_aspect(add_aspect("SELECT * FROM users WHERE password = '", password), "' ORDER BY "), order_by
        )
    else:
        string_tainted = add_aspect(
            add_aspect(add_aspect(add_aspect("SELECT ", order_by), " FROM users WHERE password = '"), password), "'"
        )
    ev = Evidence(value=string_tainted, dialect="POSTGRES")
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    sources = {source["name"]: source for source in result["sources"]}
    assert sources.keys() == {"password", "order_by"}
    assert sources["password"]["redacted"] is True
    assert "value" not in sources["password"]
    assert sources["order_by"] == {"name": "order_by", "origin": OriginType.PARAMETER, "value": "id"}


def test_redacted_report_valueparts_username_tainted(iast_context_defaults):
    string_evicence = taint_pyobject(pyobject="secret", source_name="SomeName", source_value="SomeValue")

    string_tainted = add_aspect(
        "SELECT * FROM users WHERE username = '",
        add_aspect(string_evicence, add_aspect("' AND password = '", add_aspect(string_evicence, "'"))),
    )
    ev = Evidence(value=string_tainted, dialect="POSTGRES")
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {
            "valueParts": [
                {"value": "SELECT * FROM users WHERE username = '"},
                {"pattern": "******", "redacted": True, "source": 0},
                {"value": "' AND password = '"},
                {"pattern": "******", "redacted": True, "source": 0},
                {"value": "'"},
            ]
        }

    for v in result["sources"]:
        assert v == {"name": "SomeName", "origin": OriginType.PARAMETER, "pattern": "abcdefghi", "redacted": True}


def test_regression_ci_failure(iast_context_defaults):
    string_evicence = taint_pyobject(pyobject="master", source_name="SomeName", source_value="master")

    string_tainted = add_aspect(
        "SELECT tbl_name FROM sqlite_", add_aspect(string_evicence, "WHERE tbl_name LIKE 'password'")
    )
    ev = Evidence(value=string_tainted, dialect="POSTGRES")
    loc = Location(path="foobar.py", line=35, spanId=123)
    v = Vulnerability(type=VULN_SQL_INJECTION, evidence=ev, location=loc)
    report = IastSpanReporter(vulnerabilities={v})
    report.add_ranges_to_evidence_and_extract_sources(v)
    result = report.build_and_scrub_value_parts()

    assert result["vulnerabilities"]

    for v in result["vulnerabilities"]:
        assert v["evidence"] == {
            "valueParts": [
                {"value": "SELECT tbl_name FROM sqlite_"},
                {"source": 0, "value": "master"},
                {"value": "WHERE tbl_name LIKE '"},
                {"redacted": True},
                {"value": "'"},
            ]
        }

    for v in result["sources"]:
        assert v == {"name": "SomeName", "origin": OriginType.PARAMETER, "value": "master"}
