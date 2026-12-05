"""Unit tests for SensitiveHandler: sensitive/tainted range overlap and the default value pattern."""

import copy
import json
import re
import time
import tracemalloc

import pytest

from ddtrace.appsec._iast._evidence_redaction._sensitive_handler import SensitiveHandler
from ddtrace.appsec._iast._evidence_redaction._sensitive_handler import sensitive_handler
from ddtrace.appsec._iast._evidence_redaction.default_sensitive_analyzer import default_sensitive_analyzer
from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast._utils import _get_source_index
from ddtrace.appsec._iast.constants import MAX_REDACTION_VALUE_LENGTH
from ddtrace.appsec._iast.constants import VULN_SQL_INJECTION
from ddtrace.appsec._iast.reporter import IastSpanReporter
from ddtrace.appsec._iast.reporter import Location
from ddtrace.appsec._iast.reporter import Source
from ddtrace.appsec._iast.reporter import Vulnerability
from ddtrace.internal.settings.asm import config as asm_config
from tests.appsec.iast.taint_sinks._taint_sinks_utils import _taint_pyobject_multiranges


def _make_source(name="param", value="tainted_value", origin="http.request.parameter"):
    return Source(origin=origin, name=name, value=value)


def test_default_sensitive_analyzer_without_value():
    handler = SensitiveHandler()
    assert default_sensitive_analyzer(Evidence(), handler._name_pattern, handler._value_pattern) == []


class TestSensitiveFullyInsideTainted:
    """Sensitive range is fully inside a tainted range — the credential must be redacted."""

    def test_sensitive_inside_tainted_redacts_credential(self):
        handler = SensitiveHandler()
        evidence_value = "postgresql://user:password123@host:5432/db"
        source = _make_source(name="connstr", value=evidence_value)

        tainted_ranges = [{"start": 0, "end": len(evidence_value), "source": source}]
        sensitive = [{"start": 17, "end": 28}]  # "password123"
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        has_redacted = False
        for part in parts:
            if part.get("redacted"):
                has_redacted = True
            if "value" in part:
                full_text += part["value"]

        assert has_redacted, "Expected at least one redacted value part"
        assert "password123" not in full_text, "Credential leaked unredacted in value parts"

    def test_multiple_sensitives_inside_single_tainted(self):
        handler = SensitiveHandler()
        evidence_value = "user=admin&password=secret123&token=abc"
        source = _make_source(name="query", value=evidence_value)

        tainted_ranges = [{"start": 0, "end": len(evidence_value), "source": source}]
        sensitive = [
            {"start": 5, "end": 10},  # "admin"
            {"start": 20, "end": 29},  # "secret123"
            {"start": 36, "end": 39},  # "abc"
        ]
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        for part in parts:
            if "value" in part:
                full_text += part["value"]

        assert "admin" not in full_text
        assert "secret123" not in full_text
        assert "abc" not in full_text
        assert 0 in result["redacted_sources"]


class TestSensitiveSpanningTaintedBoundary:
    """Sensitive range extends beyond a tainted range — residual must still be redacted."""

    def test_sensitive_spans_past_tainted_end(self):
        handler = SensitiveHandler()
        evidence_value = "SELECT * FROM t WHERE password='secret' AND x=1"
        source = _make_source(name="input", value="secret")

        tainted_start = 31
        tainted_end = 37  # "secret"
        sensitive_start = 22
        sensitive_end = 38  # "password='secret'"

        tainted_ranges = [{"start": tainted_start, "end": tainted_end, "source": source}]
        sensitive = [{"start": sensitive_start, "end": sensitive_end}]
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        for part in parts:
            if "value" in part:
                full_text += part["value"]

        assert "password" not in full_text, "Sensitive prefix 'password' leaked unredacted"

    def test_sensitive_contains_tainted_range(self):
        """Sensitive range fully contains a tainted range — both pre-tainted and post-tainted
        parts of the sensitive range must be redacted.
        """
        handler = SensitiveHandler()
        evidence_value = "BEGIN password='secret123' END rest"
        source = _make_source(name="input", value="secret123")

        tainted_start = 16
        tainted_end = 25  # "secret123"
        sensitive_start = 6
        sensitive_end = 26  # "password='secret123'"

        tainted_ranges = [{"start": tainted_start, "end": tainted_end, "source": source}]
        sensitive = [{"start": sensitive_start, "end": sensitive_end}]
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        redacted_count = 0
        for part in parts:
            if part.get("redacted"):
                redacted_count += 1
            if "value" in part:
                full_text += part["value"]

        assert "password" not in full_text, "Sensitive prefix 'password=' leaked unredacted in value parts"
        assert "secret123" not in full_text, "Credential leaked unredacted"
        assert redacted_count >= 2, (
            f"Expected at least 2 redacted parts (pre-tainted + tainted sensitive), got {redacted_count}"
        )

    def test_sensitive_across_two_tainted_ranges(self):
        """Sensitive range starts before the first tainted range and extends into the second."""
        handler = SensitiveHandler()
        evidence_value = "key=password123&token=abc"
        source1 = _make_source(name="p1", value="password")
        source2 = _make_source(name="p2", value="123&token")

        tainted_ranges = [
            {"start": 4, "end": 12, "source": source1},  # "password"
            {"start": 12, "end": 21, "source": source2},  # "123&token"
        ]
        sensitive = [{"start": 4, "end": 15}]  # "password123"
        sources = [source1, source2]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        for part in parts:
            if "value" in part:
                full_text += part["value"]

        assert "password" not in full_text, "Sensitive content leaked across tainted boundary"
        assert "123" not in full_text, "Sensitive suffix leaked across second tainted range"
        assert "&token" in full_text
        assert result["redacted_sources"] == [0, 1]


class TestRangeRedactionEdgeCases:
    """Overlap, bounds, and multi-source edge cases in SensitiveHandler.to_redacted_json."""

    @pytest.mark.parametrize(
        "evidence,sensitive,tainted,source_value,expected_parts",
        [
            # Sensitive range starts before a transformed tainted range.
            (
                "X-Custom: Bearer secret",
                [{"start": 10, "end": 23}],
                [(11, 13)],
                "hello",
                [
                    {"value": "X-Custom: "},
                    {"redacted": True},
                    {"redacted": True, "source": 0, "pattern": "**"},
                    {"redacted": True},
                ],
            ),
            # Partial left overlap with transformed taint extending past sensitive end.
            (
                "Bearer secret",
                [{"start": 0, "end": 7}],
                [(5, 10)],
                "hello",
                [
                    {"redacted": True},
                    {"redacted": True, "source": 0, "pattern": "**"},
                    {"source": 0, "value": "sec"},
                    {"value": "ret"},
                ],
            ),
            # The pattern uses the matching chunk's offset in the source, not its offset in the evidence.
            (
                "xy!",
                [{"start": 0, "end": 1}, {"start": 1, "end": 2}],
                [(0, 3)],
                "xay---xy",
                [{"redacted": True, "source": 0, "pattern": "gh"}, {"source": 0, "value": "!"}],
            ),
            # Empty sensitive marker inside tainted delimiters.
            (
                "SELECT ''",
                [{"start": 8, "end": 8}],
                [(7, 9)],
                "''",
                [
                    {"value": "SELECT "},
                    {"value": "'", "source": 0},
                    {"redacted": True},
                    {"value": "'", "source": 0},
                ],
            ),
            # Out-of-order, overlapping, inverted, and negative-start sensitive ranges.
            (
                "abcd",
                [{"start": 1, "end": 4}, {"start": -1, "end": 1}, {"start": 3, "end": 2}],
                [],
                "",
                [{"redacted": True}],
            ),
            # Out-of-bounds, empty, inverted, and clipped tainted ranges.
            (
                "abcd",
                [],
                [(-2, 1), (1, 1), (3, 2), (5, 7), (2, 6)],
                "abcd",
                [{"value": "a", "source": 0}, {"value": "b"}, {"value": "cd", "source": 0}],
            ),
        ],
    )
    def test_overlap_and_normalization_cases(self, evidence, sensitive, tainted, source_value, expected_parts):
        handler = SensitiveHandler()
        src = _make_source(name="q", value=source_value)
        sensitive_copy = copy.deepcopy(sensitive)
        tainted_ranges = [{"start": s, "end": e, "source": src} for s, e in tainted]
        tainted_copy = [r.copy() for r in tainted_ranges]
        result = handler.to_redacted_json(evidence, sensitive, tainted_ranges, [src] if tainted else [])

        assert sensitive == sensitive_copy
        assert tainted_ranges == tainted_copy
        assert result["redacted_value_parts"] == expected_parts

    @pytest.mark.parametrize(
        "s0_kwargs,s1_kwargs",
        [
            (
                {"name": "q", "value": "hello", "origin": OriginType.HEADER},
                {"name": "user", "value": "world", "origin": OriginType.QUERY},
            ),
            (
                {"name": "p", "value": "first", "origin": OriginType.PARAMETER},
                {"name": "p", "value": "xy", "origin": OriginType.PARAMETER},
            ),
        ],
    )
    def test_multi_source_overlap_redacts_matching_source(self, s0_kwargs, s1_kwargs):
        handler = SensitiveHandler()
        s0, s1 = _make_source(**s0_kwargs), _make_source(**s1_kwargs)
        result = handler.to_redacted_json(
            "-- zxy!",
            [{"start": 3, "end": 6}],
            [{"start": 4, "end": 6, "source": s1}],
            [s0, s1],
        )

        assert result["redacted_sources"] == [1]
        assert not s0.redacted
        assert s1.redacted
        plain = "".join(p["value"] for p in result["redacted_value_parts"] if "value" in p)
        assert "xy" not in plain

    @pytest.mark.parametrize(
        "sensitive,tainted,source_name",
        [
            ([{"start": 0, "end": 3}], (0, 3), "missing"),
            ([{"start": 0, "end": 5}], (2, 4), "missing"),
            ([], (0, 3), "password"),
            ([], (0, 3), "param"),
        ],
    )
    def test_unresolved_source_fails_closed(self, sensitive, tainted, source_name):
        handler = SensitiveHandler()
        missing = _make_source(name=source_name, value="abc")
        result = handler.to_redacted_json(
            "abcde",
            sensitive,
            [{"start": tainted[0], "end": tainted[1], "source": missing}],
            [],
        )

        assert all(p.get("source") != -1 for p in result["redacted_value_parts"])
        assert "abc" not in "".join(p["value"] for p in result["redacted_value_parts"] if "value" in p)

    @pytest.mark.parametrize("known_value,expect_redacted", [("abc", True), ("ac", False)])
    def test_unresolved_range_takes_precedence_over_known_range(self, known_value: str, expect_redacted: bool) -> None:
        known = _make_source(name="first", value=known_value)
        unknown = _make_source(name="second", value="b")
        ranges = [{"start": 0, "end": 3, "source": known}, {"start": 1, "end": 2, "source": unknown}]

        result = SensitiveHandler().to_redacted_json("abc", [], ranges, [known])

        assert result["redacted_value_parts"] == [
            {"value": "a", "source": 0},
            {"redacted": True},
            {"value": "c", "source": 0},
        ]
        assert result["redacted_sources"] == ([0] if expect_redacted else [])
        assert bool(known.redacted) is expect_redacted

    def test_same_name_conflicting_value_does_not_misresolve(self):
        handler = SensitiveHandler()
        registered = _make_source(name="q", value="safe", origin=OriginType.PARAMETER)
        missing = _make_source(name="q", value="secret", origin=OriginType.PARAMETER)

        assert _get_source_index([registered], missing) == -1
        result = handler.to_redacted_json(
            "secret",
            [],
            [{"start": 0, "end": 6, "source": missing}],
            [registered],
        )
        assert result["redacted_value_parts"] == [{"redacted": True}]
        assert result["redacted_sources"] == []

    def test_get_source_index_disambiguates_none_value(self):
        s_val = Source(origin=OriginType.BODY, name="p", value="secret")
        s_none = Source(origin=OriginType.BODY, name="p", value=None, redacted=True, pattern="")
        lookup_none = Source(origin=OriginType.BODY, name="p", value=None)
        lookup_cleared = Source(origin=OriginType.BODY, name="p", value="other")

        assert _get_source_index([s_val, s_none], lookup_none) == 1
        assert _get_source_index([s_val, s_none], lookup_cleared) == 1

    @pytest.mark.parametrize(
        "name,range_value,evidence,expected_parts",
        [
            ("password", "crimson", "crimson", [{"redacted": True, "source": 0, "pattern": "*******"}]),
            ("p", "Bearer tok123", "Bearer tok123", [{"redacted": True, "source": 0, "pattern": "*************"}]),
            ("p", None, "crimson", [{"redacted": True}]),
            ("p", "blue", "blue", [{"value": "blue", "source": 0}]),
        ],
        ids=["sensitive-name", "sensitive-range-value", "missing-value-fail-closed", "benign-range-value"],
    )
    def test_cleared_canonical_source_does_not_downgrade_sensitive_input(
        self, name, range_value, evidence, expected_parts
    ):
        cleared = Source(origin=OriginType.BODY, name=name, value=None, redacted=True, pattern="")
        tr_source = Source(origin=OriginType.BODY, name=name, value=range_value)
        result = SensitiveHandler().to_redacted_json(
            evidence, [], [{"start": 0, "end": len(evidence), "source": tr_source}], [cleared]
        )
        assert result["redacted_value_parts"] == expected_parts

    def test_is_sensible_source_empty_name_vs_absent_and_invalid_utf8_bytes(self):
        handler = SensitiveHandler()
        handler.set_redaction_patterns(redaction_name_pattern=r"^$")
        assert handler.is_sensible_source(Source(origin=OriginType.PARAMETER, name="", value="blue")) is True
        assert handler.is_sensible_source(Source(origin=OriginType.PARAMETER, name=None, value="blue")) is False
        assert handler.is_sensible_source(Source(origin=OriginType.PARAMETER, name="label", value=b"\xff\xfe")) is True

    @pytest.mark.parametrize("reverse_order", [False, True])
    @pytest.mark.parametrize(
        "evidence,taint_specs,expected_parts,expected_redacted",
        [
            # Equal start: shorter ordinary taint must not shadow sensitive taint.
            (
                "PINX",
                [(0, 4, "password", "PIN"), (0, 3, "q", "tag")],
                [{"redacted": True, "source": 0, "pattern": "****"}],
                {0},
            ),
            # Partial overlap (as produced by decoded byte strings): sensitive suffix stays redacted.
            (
                "tagPINX",
                [(0, 7, "q", "tag"), (3, 7, "password", "PINX")],
                [{"value": "tag", "source": 0}, {"redacted": True, "source": 1, "pattern": "abcd"}],
                {1},
            ),
            # Complete containment of sensitive taint inside ordinary taint.
            (
                "abPWcd",
                [(0, 6, "q", "abPWcd"), (2, 4, "password", "PW")],
                [
                    {"value": "ab", "source": 0},
                    {"redacted": True, "source": 1, "pattern": "ab"},
                    {"value": "cd", "source": 0},
                ],
                {0, 1},
            ),
            # Transformed evidence where outer ordinary source retains the inner sensitive raw value (str/bytes).
            (
                "ABPWCD",
                [(0, 6, "q", "abpwcd"), (2, 4, "password", "pw")],
                [
                    {"value": "AB", "source": 0},
                    {"redacted": True, "source": 1, "pattern": "**"},
                    {"value": "CD", "source": 0},
                ],
                {0, 1},
            ),
            (
                "ABPWCD",
                [(0, 6, "q", "abpwcd"), (2, 4, "password", b"pw")],
                [
                    {"value": "AB", "source": 0},
                    {"redacted": True, "source": 1, "pattern": "**"},
                    {"value": "CD", "source": 0},
                ],
                {0, 1},
            ),
            (
                "ABPWCD",
                [(0, 6, "q", b"abpwcd"), (2, 4, "password", "pw")],
                [
                    {"value": "AB", "source": 0},
                    {"redacted": True, "source": 1, "pattern": "**"},
                    {"value": "CD", "source": 0},
                ],
                {0, 1},
            ),
        ],
    )
    def test_overlapping_tainted_ranges_preserve_sensitive_redaction(
        self, evidence, taint_specs, expected_parts, expected_redacted, reverse_order
    ):
        handler = SensitiveHandler()
        sources = [_make_source(name=name, value=val) for _, _, name, val in taint_specs]
        tainted_ranges = [{"start": s, "end": e, "source": src} for (s, e, _, _), src in zip(taint_specs, sources)]
        if reverse_order:
            tainted_ranges = list(reversed(tainted_ranges))

        result = handler.to_redacted_json(evidence, [], tainted_ranges, sources)

        assert result["redacted_value_parts"] == expected_parts
        assert set(result["redacted_sources"]) == expected_redacted
        assert all(bool(src.redacted) is (i in expected_redacted) for i, src in enumerate(sources))

    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_overlapping_shadowed_sources_are_all_marked_redacted(self, reverse_order):
        handler = SensitiveHandler()
        pwd1 = _make_source(name="password", value="ABCD")
        pwd2 = _make_source(name="secret", value="BC")
        ranges = [{"start": 0, "end": 4, "source": pwd1}, {"start": 1, "end": 3, "source": pwd2}]
        if reverse_order:
            ranges = list(reversed(ranges))
        res_pwd = handler.to_redacted_json("ABCD", [], ranges, [pwd1, pwd2])
        assert set(res_pwd["redacted_sources"]) == {0, 1}
        assert pwd1.redacted and pwd2.redacted

        q1 = _make_source(name="q1", value="ABCD")
        q2 = _make_source(name="q2", value="BCDEF")
        q_ranges = [{"start": 0, "end": 4, "source": q1}, {"start": 1, "end": 6, "source": q2}]
        if reverse_order:
            q_ranges = list(reversed(q_ranges))
        res_q = handler.to_redacted_json("ABCDEF", [{"start": 0, "end": 4}], q_ranges, [q1, q2])
        assert set(res_q["redacted_sources"]) == {0, 1}
        assert q1.redacted and q2.redacted

    def test_sensible_source_substring_slices_source_pattern(self):
        handler = SensitiveHandler()
        src = _make_source(name="password", value="PREFIX_secret")
        result = handler.to_redacted_json(
            "SELECT * FROM secret",
            [],
            [{"start": 14, "end": 20, "source": src}],
            [src],
        )

        assert result["redacted_value_parts"] == [
            {"value": "SELECT * FROM "},
            {"redacted": True, "source": 0, "pattern": "hijklm"},
        ]

    @pytest.mark.parametrize(
        "source_name,second_prefix,second_suffix",
        [
            ("param", "SELECT '", "'"),
            ("password", "SELECT * FROM t ORDER BY ", ""),
        ],
    )
    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_shared_source_redacted_across_multiple_vulnerabilities(
        self, iast_context_defaults, source_name, second_prefix, second_suffix, reverse_order
    ):
        t1 = taint_pyobject(
            pyobject="QX", source_name=source_name, source_value="QXMN", source_origin=OriginType.PARAMETER
        )
        t2 = taint_pyobject(
            pyobject="MN", source_name=source_name, source_value="QXMN", source_origin=OriginType.PARAMETER
        )
        v1 = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=add_aspect("SELECT '", add_aspect(t1, "'"))),
            location=Location(path="a.py", line=1, spanId=1),
        )
        v2 = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=add_aspect(second_prefix, add_aspect(t2, second_suffix))),
            location=Location(path="a.py", line=2, spanId=1),
        )
        vulns = [v2, v1] if reverse_order else [v1, v2]
        report = IastSpanReporter(vulnerabilities=set(vulns))
        for v in vulns:
            report.add_ranges_to_evidence_and_extract_sources(v)
        report.vulnerabilities = vulns
        result = report.build_and_scrub_value_parts()

        assert len(result["sources"]) == 1
        assert result["sources"][0]["redacted"] is True
        assert "value" not in result["sources"][0]
        patterns = set()
        for vuln in result["vulnerabilities"]:
            plain = "".join(p["value"] for p in vuln["evidence"]["valueParts"] if "value" in p)
            assert "QX" not in plain and "MN" not in plain
            patterns.update(p["pattern"] for p in vuln["evidence"]["valueParts"] if "pattern" in p)
        assert patterns == {"ab", "cd"}

    @pytest.mark.parametrize("reverse_order", [False, True])
    @pytest.mark.parametrize(
        "evidence_value,range_specs,color_redacted,expected_parts,name_pattern",
        [
            pytest.param(
                "SELECT * FROM bluecrimson ORDER BY id",
                [("color", "blue", OriginType.PARAMETER, 14, 11), ("password", "crimson", OriginType.PARAMETER, 18, 7)],
                False,
                [
                    {"value": "SELECT * FROM "},
                    {"value": "blue", "source": "color"},
                    {"redacted": True, "source": "password", "pattern": "abcdefg"},
                    {"value": " ORDER BY id"},
                ],
                None,
                id="distinct-tail",
            ),
            pytest.param(
                "SELECT * FROM bluecrimsonred ORDER BY id",
                [
                    ("color", "bluecrimsonred", OriginType.PARAMETER, 14, 14),
                    ("password", "crimson", OriginType.PARAMETER, 18, 7),
                ],
                True,
                [
                    {"value": "SELECT * FROM "},
                    {"value": "blue", "source": "color"},
                    {"redacted": True, "source": "password", "pattern": "abcdefg"},
                    {"value": "red", "source": "color"},
                    {"value": " ORDER BY id"},
                ],
                None,
                id="containing-outer",
            ),
            pytest.param(
                "SELECT * FROM BLUECRIMSONRED ORDER BY id",
                [
                    ("color", "bluecrimsonred", OriginType.PARAMETER, 14, 14),
                    ("password", "crimson", OriginType.PARAMETER, 18, 7),
                ],
                True,
                [
                    {"value": "SELECT * FROM "},
                    {"value": "BLUE", "source": "color"},
                    {"redacted": True, "source": "password", "pattern": "*******"},
                    {"value": "RED", "source": "color"},
                    {"value": " ORDER BY id"},
                ],
                None,
                id="containing-outer-transformed",
            ),
            pytest.param(
                "SELECT 'amber' FROM bluecrimsonred ORDER BY amber",
                [
                    ("label", "amber", OriginType.PARAMETER, 8, 5),
                    ("color", "bluered", OriginType.PARAMETER, 20, 14),
                    ("password", "crimson", OriginType.PARAMETER, 24, 7),
                    ("label", "amber", OriginType.PARAMETER, 44, 5),
                ],
                False,
                [
                    {"value": "SELECT '"},
                    {"redacted": True, "source": "label", "pattern": "abcde"},
                    {"value": "' FROM "},
                    {"value": "blue", "source": "color"},
                    {"redacted": True, "source": "password", "pattern": "abcdefg"},
                    {"value": "red", "source": "color"},
                    {"value": " ORDER BY "},
                    {"value": "amber", "source": "label"},
                ],
                None,
                id="distinct-containment-and-neutral-literal",
            ),
            pytest.param(
                "SELECT * FROM bluecrimsonred ORDER BY id",
                [
                    ("color", "bluecrimsonred", OriginType.PARAMETER, 14, 14),
                    ("", "crimson", OriginType.PARAMETER, 18, 7),
                ],
                True,
                [
                    {"value": "SELECT * FROM "},
                    {"value": "blue", "source": "color"},
                    {"redacted": True, "source": "", "pattern": "abcdefg"},
                    {"value": "red", "source": "color"},
                    {"value": " ORDER BY id"},
                ],
                r"^$",
                id="empty-name-containing",
            ),
            pytest.param(
                "SELECT * FROM bluecrimson ORDER BY id",
                [("color", "blue", OriginType.PARAMETER, 14, 11), ("", "crimson", OriginType.PARAMETER, 18, 7)],
                False,
                [
                    {"value": "SELECT * FROM "},
                    {"value": "blue", "source": "color"},
                    {"redacted": True, "source": "", "pattern": "abcdefg"},
                    {"value": " ORDER BY id"},
                ],
                r"^$",
                id="empty-name-distinct",
            ),
        ],
    )
    def test_reporter_serialization_overlapping_ordinary_and_sensitive_sources(
        self,
        iast_context_defaults,
        monkeypatch,
        evidence_value,
        range_specs,
        color_redacted,
        expected_parts,
        name_pattern,
        reverse_order,
    ):
        if name_pattern is not None:
            monkeypatch.setattr(sensitive_handler, "_name_pattern", re.compile(name_pattern))
        sensitive_name = "" if name_pattern == r"^$" else "password"
        ordered_specs = list(reversed(range_specs)) if reverse_order else list(range_specs)
        overlap_vuln = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=_taint_pyobject_multiranges(evidence_value, ordered_specs)),
            location=Location(path="overlap.py", line=1, spanId=1),
        )
        safe_theme = taint_pyobject(
            pyobject="green", source_name="theme", source_value="green", source_origin=OriginType.PARAMETER
        )
        safe_vuln = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=add_aspect("SELECT * FROM ", add_aspect(safe_theme, " ORDER BY name"))),
            location=Location(path="safe.py", line=2, spanId=1),
        )
        vulns = [safe_vuln, overlap_vuln] if reverse_order else [overlap_vuln, safe_vuln]
        report = IastSpanReporter(vulnerabilities=set(vulns))
        for vuln in vulns:
            report.add_ranges_to_evidence_and_extract_sources(vuln)
        report.vulnerabilities = vulns

        dict_report = report.build_and_scrub_value_parts()
        json_report = report._to_str(dict_report)
        assert "crimson" not in json.dumps(dict_report, default=str).lower()
        assert "crimson" not in json_report.lower()

        for payload in (dict_report, json.loads(json_report)):
            sources = {src["name"]: (idx, src) for idx, src in enumerate(payload["sources"])}
            by_path = {v["location"]["path"]: v["evidence"] for v in payload["vulnerabilities"]}

            assert sources[sensitive_name][1]["redacted"] is True and "value" not in sources[sensitive_name][1]
            assert sources["theme"][1]["value"] == "green" and "redacted" not in sources["theme"][1]
            color_src = sources["color"][1]
            if color_redacted:
                assert color_src["redacted"] is True and "value" not in color_src
            else:
                assert color_src["value"] == next(val for n, val, *_ in range_specs if n == "color")
                assert "redacted" not in color_src
            if "label" in sources:
                assert sources["label"][1]["redacted"] is True and "value" not in sources["label"][1]

            resolved_parts = [{**p, "source": sources[p["source"]][0]} if "source" in p else p for p in expected_parts]
            assert by_path["overlap.py"]["valueParts"] == resolved_parts and "value" not in by_path["overlap.py"]
            assert by_path["safe.py"]["valueParts"] == [
                {"value": "SELECT * FROM "},
                {"value": "green", "source": sources["theme"][0]},
                {"value": " ORDER BY name"},
            ]

    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_reporter_serialization_preserves_touching_same_source_parts_after_overlap(
        self, iast_context_defaults, monkeypatch, reverse_order
    ):
        monkeypatch.setattr(asm_config, "_iast_truncation_max_value_length", 8)
        evidence_value = "SELECT crimsonazureamber ORDER BY id"
        range_specs = [
            ("password", "crimson", OriginType.PARAMETER, 7, 7),
            ("color", "azureamber", OriginType.PARAMETER, 7, 12),
            ("color", "azureamber", OriginType.PARAMETER, 19, 5),
        ]
        ordered_specs = list(reversed(range_specs)) if reverse_order else list(range_specs)
        vuln = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=_taint_pyobject_multiranges(evidence_value, ordered_specs)),
            location=Location(path="adjacent.py", line=1, spanId=1),
        )
        report = IastSpanReporter(vulnerabilities={vuln})
        report.add_ranges_to_evidence_and_extract_sources(vuln)

        dict_report = report.build_and_scrub_value_parts()
        json_report = report._to_str(dict_report)
        assert "crimson" not in json.dumps(dict_report, default=str).lower()
        assert "crimson" not in json_report.lower()

        for payload in (dict_report, json.loads(json_report)):
            sources = {src["name"]: (idx, src) for idx, src in enumerate(payload["sources"])}
            assert sources["password"][1]["redacted"] is True and "value" not in sources["password"][1]
            assert sources["color"][1]["value"] == "azureamber" and "redacted" not in sources["color"][1]

            evidence = payload["vulnerabilities"][0]["evidence"]
            assert "value" not in evidence
            assert evidence["valueParts"] == [
                {"value": "SELECT "},
                {"redacted": True, "source": sources["password"][0], "pattern": "abcdefg"},
                {"value": "azure", "source": sources["color"][0]},
                {"value": "amber", "source": sources["color"][0]},
                {"value": " ORDER B"},
            ]


_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


class TestJwtValuePattern:
    """The JWT branch of the default value pattern detects tokens in linear time."""

    def test_default_value_pattern_uses_linear_jwt_branch(self):
        pattern = asm_config._iast_redaction_value_pattern
        assert r"ey[I-L][\w=-]+\.ey[I-L]" not in pattern
        assert r"ey[I-L](?:(?!ey[I-L][\w=-])[\w=-])+\.ey[I-L][\w=-]+(\.[\w.+\/=-]+)?" in pattern

    @pytest.mark.parametrize(
        "value",
        [
            _JWT,
            _JWT.rsplit(".", 1)[0],
            _JWT.rsplit(".", 1)[0] + ".",
            "EYJA.EYLB",
            "Bearer " + _JWT,
            "a=1&jwt=" + _JWT + "&b=2",
            '{"id_token":"' + _JWT + '"}',
            "line1\n" + _JWT + "\nline3",
            "x" + _JWT,
            "eyJaeyJb.eyJc",
            "eyJZLeyj.EYLay",
        ],
        ids=[
            "three-segments",
            "two-segments",
            "trailing-dot",
            "upper-case",
            "bearer",
            "query",
            "json",
            "lines",
            "glued",
            "header-with-inner-start",
            "header-ending-in-start",
        ],
    )
    def test_jwt_value_is_sensitive(self, value):
        handler = SensitiveHandler()
        assert handler.is_sensible_value(value)
        ranges = default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern)
        assert ranges == [{"start": 0, "end": len(value)}]

    @pytest.mark.parametrize(
        "value",
        ["eyJ" * 1000, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJabc.notjwt", "hello world"],
        ids=["repeated-header-start", "header-only", "second-segment-not-jwt", "plain-text"],
    )
    def test_non_jwt_value_is_not_sensitive(self, value):
        handler = SensitiveHandler()
        assert not handler.is_sensible_value(value)
        assert default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern) == []

    # Both sizes stay within MAX_REDACTION_VALUE_LENGTH so the JWT pattern runs. Bounds sit well above the
    # linear pattern (about 1 ms) and below the old quadratic one (about 0.1 s and 0.4 s locally).
    @pytest.mark.parametrize("size,bound", [(16_384, 0.05), (32_768, 0.2)], ids=["16384", "32768"])
    def test_jwt_value_redaction_takes_linear_time(self, size, bound):
        handler = SensitiveHandler()
        value = ("eyJ" * (size // 3 + 1))[:size]
        start = time.perf_counter()
        handler.is_sensible_value(value)
        default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern)
        assert time.perf_counter() - start < bound

    def test_value_over_max_length_is_redacted_without_regex(self):
        handler = SensitiveHandler()
        value = "eyJ" + "a" * MAX_REDACTION_VALUE_LENGTH
        tracemalloc.start()
        try:
            assert handler.is_sensible_value(value)
            ranges = default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert ranges == [{"start": 0, "end": len(value)}]
        # The value pattern would allocate several MiB on this input; skipping it keeps the peak small.
        assert peak < 1024 * 1024

    def test_value_at_max_length_still_uses_regex(self):
        handler = SensitiveHandler()
        assert not handler.is_sensible_value("a" * MAX_REDACTION_VALUE_LENGTH)
