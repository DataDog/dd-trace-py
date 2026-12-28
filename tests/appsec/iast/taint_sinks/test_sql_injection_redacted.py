import random
import time

import pytest

from ddtrace.appsec._iast._evidence_redaction._sensitive_handler import SensitiveHandler
from ddtrace.appsec._iast._evidence_redaction.sql_sensitive_analyzer import sql_sensitive_analyzer
from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking import str_to_origin
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast.constants import DBAPI_MARIADB
from ddtrace.appsec._iast.constants import DBAPI_MYSQL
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
# - ("Query with multiple ranges and literals", None): 60-char untainted prefix exceeds SensitiveHandler's
#   45-char VALUE_MAX_LENGTH threshold (double-quoted "super user id" itself is preserved under ANSI)
# - ("$1 query with escaped string literal", "SQLITE"): SQLite conservatively masks odd-backslash quotes to EOF
#   (matching dd-trace-js, which dropped SQLITE from this fixture)
_SQL_EVIDENCE_XFAIL_CASES = frozenset(
    {
        ("Query with multiple ranges and literals", None),
        ("$1 query with escaped string literal", "SQLITE"),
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

        assert SqlInjection.report(tainted_object, dialect=evidence_input.get("dialect"))

        data = _get_iast_data()
        vulnerability = list(data["vulnerabilities"])[0]
        source = list(data["sources"])[0]
        source["origin"] = origin_to_str(source["origin"])

        assert vulnerability["type"] == VULN_SQL_INJECTION
        assert source == sources_expected
        case_key = (element["description"], evidence_input.get("dialect"))
        if case_key in _SQL_EVIDENCE_XFAIL_CASES:
            if vulnerability["evidence"] != vulnerabilities_expected["evidence"]:
                pytest.xfail("Known VALUE_MAX_LENGTH / SQLITE fixture mismatch")
            pytest.fail(f"Expected evidence mismatch for {case_key!r} now passes; remove it from xfail list")
        assert vulnerability["evidence"] == vulnerabilities_expected["evidence"]


@pytest.mark.parametrize("dialect", [DBAPI_MYSQL, DBAPI_SQLITE, DBAPI_PSYCOPG])
@pytest.mark.parametrize(
    "literal", ["12.345E3", "12.345E+3", "12.345E-3", "12E-3", "1e10", "1.e2", "-.5e+2", "+1.E-2", "1e2F", "1e2d"]
)
def test_sql_sensitive_analyzer_redacts_whole_exponent_literal(dialect, literal):
    prefix = "SELECT "
    evidence = Evidence(value=prefix + literal + " AS result", dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [{"start": len(prefix), "end": len(prefix) + len(literal)}]


@pytest.mark.parametrize("dialect", [DBAPI_MYSQL, DBAPI_SQLITE, DBAPI_PSYCOPG])
@pytest.mark.parametrize("suffix", ["E", "e+", "E-", "e10foo"])
def test_sql_sensitive_analyzer_does_not_extend_redaction_past_mantissa(dialect, suffix):
    prefix = "SELECT E10, name1e10, item_1E2, "
    evidence = Evidence(value=prefix + "1" + suffix, dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [{"start": len(prefix), "end": len(prefix) + 1}]


@pytest.mark.parametrize("dialect", [DBAPI_MYSQL, DBAPI_SQLITE, DBAPI_PSYCOPG])
def test_sql_sensitive_analyzer_redacts_a_closed_block_comment_then_literals_after_an_unclosed_one(dialect):
    evidence = Evidence(value="SELECT /* a */ 1 /* '2'", dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [
        {"start": 9, "end": 12},
        {"start": 15, "end": 16},
        {"start": 21, "end": 22},
    ]


@pytest.mark.parametrize("dialect", [DBAPI_MYSQL, DBAPI_SQLITE, DBAPI_PSYCOPG])
def test_sql_sensitive_analyzer_redacts_literals_after_an_unclosed_block_comment(dialect):
    evidence = Evidence(value="SELECT 1 /* a '2' /* 3", dialect=dialect)

    assert sql_sensitive_analyzer(evidence, None, None) == [
        {"start": 7, "end": 8},
        {"start": 15, "end": 16},
        {"start": 21, "end": 22},
    ]


@pytest.mark.parametrize("dialect", [DBAPI_MYSQL, DBAPI_SQLITE, DBAPI_PSYCOPG])
@pytest.mark.parametrize(
    "value",
    [
        "x/*" * 20_000,
        "$" * 40_000,
        r"\'" * 20_000,
        " ".join(f"$t{i}$" for i in range(10_000)) + " $ok$val$ok$",
        "1E" + "5" * 40_000 + "x",
        "-x'" + "a" * 40_000 + "g",
        "a" + "1" * 40_000,
        '"' * 40_001,
    ],
    ids=[
        "unclosed-comments",
        "dollars",
        "escaped-quotes",
        "distinct-dollar-tags",
        "long-rejected-exponent",
        "long-rejected-hex-literal",
        "long-identifier-with-digits",
        "unclosed-quoted-identifiers",
    ],
)
def test_sql_sensitive_analyzer_takes_linear_time(dialect, value):
    start = time.perf_counter()
    sql_sensitive_analyzer(Evidence(value=value, dialect=dialect), None, None)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    ("dialect", "query", "expected"),
    [
        (None, None, []),
        (None, "", []),
        (None, "SELECT id AS \"super user id\", 'O''Brien'", ["O''Brien"]),
        (None, """SELECT "foo'bar", 'secret'""", ["secret"]),
        (None, """SELECT "foo""'bar", 'secret' """, ["secret"]),
        (None, """SELECT "unclosed'quote, 'secret'""", [""""unclosed'quote, 'secret'"""]),
        ("django-database", "SELECT 'a''b', \"col\"", ["a''b"]),
        (DBAPI_MARIADB, r"""SELECT 'a\'b', "c\"d", 'e''f', 'g\\'""", [r"a\'b", r"c\"d", "e''f", r"g\\"]),
        (DBAPI_MYSQL, "SELECT `foo'bar`, 'secret'", ["secret"]),
        (DBAPI_MYSQL, 'SELECT `foo``\'bar`, "secret"', ["secret"]),
        (DBAPI_MYSQL, "SELECT `unclosed'quote, 'secret'", ["`unclosed'quote, 'secret'"]),
        (DBAPI_MYSQL, "SELECT 1 # secret\nWHERE a = 'ok'", ["1", " secret", "ok"]),
        (DBAPI_MYSQL, "SELECT 'alpha''", ["'alpha''"]),
        (DBAPI_MYSQL, "SELECT 'alpha'' ", ["'alpha'' "]),
        (DBAPI_MYSQL, r"SELECT 'unterminated\'", [r"'unterminated\'"]),
        (DBAPI_SQLITE, """SELECT 'b''c', "e""f", 'g\\\\' """, ["b''c", 'e""f', r"g\\"]),
        (DBAPI_SQLITE, r"SELECT 'first\' || 'second-secret'", [r"'first\' || 'second-secret'"]),
        (DBAPI_SQLITE, "SELECT $$sample$$", []),
        ("oracle", "SELECT q'<I'm ok>', q'[br]', q'!bang!', q' plain '", ["I'm ok", "br", "bang", " plain "]),
        ("oracle", "SELECT q'<unterminated", ["q'<unterminated"]),
        (
            DBAPI_PSYCOPG,
            "SELECT $$$$, $$a\nb$$, $Tag_1$x$tag_1$\n$other$y$$Tag_1$, $é$ok$é$, 7",
            ["", "a\nb", "x$tag_1$\n$other$y$", "ok", "7"],
        ),
        (
            DBAPI_PSYCOPG,
            "select * from users where username = $$I'm an escaped string$$ "
            "and common_name = 'doe' or last_name = $TEST$I'm another escaped string$$$TEST$",
            ["I'm an escaped string", "doe", "I'm another escaped string$$"],
        ),
        (
            DBAPI_PSYCOPG,
            "SELECT column$item$, $1, $item$sample$item$, 'last'",
            ["1", "sample", "last"],
        ),
        (DBAPI_PSYCOPG, "SELECT $open$, 'last'", ["$open$, 'last'"]),
        (DBAPI_PSYCOPG, "SELECT col$1$tag$, 'left$tag$right' FROM t", ["left$tag$right"]),
        (DBAPI_PSYCOPG, "SELECT 1 AS column0x1$q$, 'alpha$q$omega'", ["1", "alpha$q$omega"]),
        (DBAPI_PSYCOPG, "SELECT 1 AS 😀1$q$, 'alpha$q$omega'", ["1", "alpha$q$omega"]),
        (DBAPI_PSYCOPG, "SELECT $ok$$other$ok$", ["$other"]),
        (DBAPI_PSYCOPG, r"SELECT E'April\'s $q$label$q$'", [r"April\'s $q$label$q$"]),
        (DBAPI_PSYCOPG, r"SELECT namE'a\'", ["a\\"]),
        (DBAPI_PSYCOPG, r"SELECT E'unclosed\'", [r"E'unclosed\'"]),
        (DBAPI_PSYCOPG, "SELECT 1 AS \"$t$\", '$t$s3cr3t'", ["1", "$t$s3cr3t"]),
        (DBAPI_PSYCOPG, "SELECT \"a/*\", 'secret'", ["secret"]),
        (DBAPI_PSYCOPG, "-- heading\r\nSELECT $$label$$", [" heading\r", "label"]),
    ],
)
def test_sql_sensitive_analyzer_dialect_literals(dialect, query, expected):
    ranges = sql_sensitive_analyzer(Evidence(value=query, dialect=dialect), None, None)
    assert [(query or "")[r["start"] : r["end"]] for r in ranges] == expected


def test_postgresql_empty_dollar_literal_exact_offset():
    assert sql_sensitive_analyzer(Evidence(value="SELECT $$$$", dialect=DBAPI_PSYCOPG), None, None) == [
        {"start": 9, "end": 9}
    ]


@pytest.mark.parametrize("dialect", [None, DBAPI_MYSQL, DBAPI_SQLITE, DBAPI_PSYCOPG, "oracle"])
def test_sql_redaction_randomized_secrets_never_leak(dialect):
    rng = random.Random(0)
    handler = SensitiveHandler()
    identifiers = [
        "users",
        "col_1",
        "name1e10",
        "col$1$tag$",
        "column0x1$q$",
        "namE",
        "😀1$q$",
    ]
    quoted_ident_bodies = ["foo'bar", "$tag$", "a/*b", "a--b", "x'y$t$"]
    dollar_tags = ["$$", "$tag$", "$Tag_1$", "$é$"]
    oracle_delims = [("<", ">"), ("(", ")"), ("[", "]"), ("{", "}"), ("!", "!"), ("%", "%")]

    for case in range(100):
        parts = ["SELECT"]
        secrets = []
        for idx in range(rng.randint(1, 6)):
            tok = f"SECRET_{case}_{idx}"
            kind = rng.choice(
                [
                    "single",
                    "double",
                    "number",
                    "block",
                    "line",
                    "hash",
                    "dollar",
                    "pg_escape",
                    "oracle",
                    "quoted_ident",
                    "ident",
                ]
            )
            if kind == "single":
                if dialect == DBAPI_MYSQL:
                    body = rng.choice([tok, rf"a\'{tok}", rf"{tok}''x", rf"{tok}\\"])
                else:
                    body = rng.choice([tok, f"{tok}''x", rf"{tok}\\"])
                parts.append(f"'{body}'")
                secrets.append(tok)
            elif kind == "double" and dialect in (DBAPI_MYSQL, DBAPI_SQLITE):
                esc = rf"\"{tok}" if dialect == DBAPI_MYSQL else f'""{tok}'
                parts.append(f'"{esc}"')
                secrets.append(tok)
            elif kind == "number":
                num = str(rng.randint(10000, 99999))
                parts.append(num)
                secrets.append(num)
            elif kind == "block":
                parts.append(f"/* {tok} */")
                secrets.append(tok)
            elif kind == "line":
                parts.append(f"-- {tok}\n")
                secrets.append(tok)
            elif kind == "hash" and dialect == DBAPI_MYSQL:
                parts.append(f"# {tok}\n")
                secrets.append(tok)
            elif kind == "dollar" and dialect == DBAPI_PSYCOPG:
                tag = rng.choice(dollar_tags)
                parts.append(f"{tag}it's {tok}{tag}")
                secrets.append(tok)
            elif kind == "pg_escape" and dialect == DBAPI_PSYCOPG:
                parts.append(rf"E'a\'{tok}'")
                secrets.append(tok)
            elif kind == "oracle" and dialect == "oracle":
                opener, closer = rng.choice(oracle_delims)
                parts.append(f"q'{opener}it's {tok}{closer}'")
                secrets.append(tok)
            elif kind == "quoted_ident":
                q = "`" if dialect in (DBAPI_MYSQL, DBAPI_SQLITE) else '"'
                body = rng.choice(quoted_ident_bodies)
                parts.append(f"{q}{body}{q}")
            else:
                parts.append(rng.choice(identifiers))

        query = " ".join(parts)
        evidence = Evidence(value=query, dialect=dialect)
        ranges = sql_sensitive_analyzer(evidence, None, None)
        assert all(0 <= r["start"] <= r["end"] <= len(query) for r in ranges)
        assert all(a["end"] <= b["start"] for a, b in zip(ranges, ranges[1:]))

        scrubbed = handler.scrub_evidence(VULN_SQL_INJECTION, evidence, [], [])
        plain = "".join(part.get("value", "") for part in scrubbed["redacted_value_parts"])
        for secret in secrets:
            assert secret not in plain, f"Leaked {secret!r} in {query!r} (dialect={dialect!r})"


@pytest.mark.parametrize(
    ("dialect", "prefix", "secret", "suffix"),
    [
        (DBAPI_MYSQL, "SELECT '", r"a\'secret", "'"),
        (DBAPI_PSYCOPG, "SELECT $tag$", "secret", "$tag$"),
    ],
    ids=["mysql-escaped-quote", "postgresql-dollar-quote"],
)
def test_sql_dialect_literals_redacted_in_report(iast_context_defaults, dialect, prefix, secret, suffix):
    tainted = taint_pyobject(pyobject=secret, source_name="val", source_value=secret)
    query = add_aspect(prefix, add_aspect(tainted, suffix))
    vuln = Vulnerability(
        type=VULN_SQL_INJECTION,
        evidence=Evidence(value=query, dialect=dialect),
        location=Location(path="foobar.py", line=35, spanId=123),
    )
    report = IastSpanReporter(vulnerabilities={vuln})
    report.add_ranges_to_evidence_and_extract_sources(vuln)
    result = report.build_and_scrub_value_parts()

    expected_pattern = "abcdefghi"[: len(secret)]
    assert result["vulnerabilities"][0]["evidence"] == {
        "valueParts": [
            {"value": prefix},
            {"redacted": True, "source": 0, "pattern": expected_pattern},
            {"value": suffix},
        ]
    }
    assert result["sources"] == [
        {"name": "val", "origin": OriginType.PARAMETER, "redacted": True, "pattern": expected_pattern}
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
