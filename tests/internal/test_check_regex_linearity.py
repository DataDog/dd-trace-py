"""Tests for the regex linearity checker."""

from __future__ import annotations

import ast
import importlib.util
import json
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import time
import types

import pytest


_SCRIPT_PATH: pathlib.Path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "check_regex_linearity.py"
_SPEC = importlib.util.spec_from_file_location("check_regex_linearity", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE: types.ModuleType = importlib.util.module_from_spec(_SPEC)
sys.modules["check_regex_linearity"] = _MODULE
_SPEC.loader.exec_module(_MODULE)


def _write(root: pathlib.Path, name: str, source: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


def _collect(root: pathlib.Path) -> list[tuple[object, int, str]]:
    regexes, unresolved = _MODULE.collect_regexes(root, ["pkg"])
    assert not [location for location in unresolved if _MODULE.INTERNAL_ERROR in location]
    return sorted((regex.pattern, regex.flags, regex.mode) for regex in regexes if isinstance(regex.pattern, str))


def test_resolves_patterns_built_from_constants(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        "pkg/patterns.py",
        """
        import re
        import re as regex
        from re import compile as build
        from re import IGNORECASE

        WORD = r"[a-z]+"
        NAMES = ["a.b", "c"]
        CHOICES = ["x", "y"]
        SINGLES = ["u+", "v+"]
        REPEATED = ["w+", "z+"]
        PAIRS = (("&", "&amp;"), ("<", "&lt;"))
        CONCATENATED = re.compile(WORD + r"\\d", re.I | re.M)
        FORMATTED = re.compile(f"^{WORD}$")
        JOINED = re.compile("|".join(CHOICES))
        ESCAPED = re.compile("|".join(map(re.escape, NAMES)))
        UNPACKED = re.compile("|".join(re.escape(old) for old, _ in PAIRS))
        METHOD = re.compile("{}+".format("f"))
        PERCENT = re.compile("%s+" % "g")
        FLAGGED = re.compile("%s+" % re.I)
        TUPLE = re.compile("(%s)+" % ("j+",))
        LISTED = re.compile("(%s)+" % ["k+"])
        ALIASED = regex.compile("h+")
        IMPORTED = build("i+", IGNORECASE)
        COMPILED = [re.compile(p) for p in SINGLES]
        REBOUND = [p for p in ("t",)]
        for loop_pattern in REPEATED:
            re.compile(loop_pattern)
        ONCE = map(re.escape, NAMES)
        EXHAUSTIBLE = re.compile("|".join(ONCE))
        JOINS = ["s"]
        re.sub("s+", "", "x", count=len("".join(JOINS).join(JOINS)))
        for header in ("hd+",):
            if found := re.search(header, "x"):
                break
        """,
    )

    (tmp_path / "pkg" / "latin.py").write_bytes(b'# -*- coding: latin-1 -*-\nimport re\nre.compile("\xe9t\xe9+")\n')
    assert _collect(tmp_path) == sorted(
        [
            (r"[a-z]+\d", re.I | re.M, "finditer"),
            ("^[a-z]+$", 0, "finditer"),
            ("x|y", 0, "finditer"),
            (r"a\.b|c", 0, "finditer"),
            (r"\&|<", 0, "finditer"),
            ("f+", 0, "finditer"),
            ("g+", 0, "finditer"),
            ("re.IGNORECASE+", 0, "finditer"),
            ("(j+)+", 0, "finditer"),
            ("(['k+'])+", 0, "finditer"),
            ("h+", 0, "finditer"),
            ("i+", re.I, "finditer"),
            ("u+", 0, "finditer"),
            ("v+", 0, "finditer"),
            ("w+", 0, "finditer"),
            ("z+", 0, "finditer"),
            ("s+", 0, "finditer"),
            ("hd+", 0, "search"),
            ("\xe9t\xe9+", 0, "finditer"),
        ]
    )


def test_resolves_bytes_patterns(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "pkg/raw.py", 'import re\n\nRAW = re.compile(b"[0-9]+", flags=re.ASCII)\n')

    regexes, _ = _MODULE.collect_regexes(tmp_path, ["pkg"])

    assert [(r.pattern, r.flags, r.mode) for r in regexes] == [(b"[0-9]+", re.ASCII, "finditer")]


def test_times_a_regex_with_the_methods_it_is_called_with(tmp_path: pathlib.Path) -> None:
    source = """
        import re

        MATCHED = re.compile("m+")
        ANCHORED = re.compile("a+")
        SEARCHED = re.compile("s+")
        BOTH = re.compile("b+")
        PASSED = re.compile("p+")
        KEPT = re.compile("k+")
        BOUNDED = re.compile("t+")
        FILTERED = re.compile("q+")
        ENDED = re.compile("e+")
        STORED = re.compile("x+").match
        LATER = re.compile("lt+")
        ROWS_MATCHED = re.compile("rm+")
        LIMIT = 8
        TABLE = {}
        TABLE["key"] = re.compile("tb+")


        class Holder:
            PATTERN = re.compile("h+")
            if True:
                NESTED = re.compile("g+")

            def __init__(self):
                self._rx = re.compile("u+")

            def check(self, value):
                return self.PATTERN.fullmatch(value), self._rx.match(value), self.NESTED.search(value)


        def use(value, other):
            ENDED.match(value, endpos=8)
            re.compile("y+").match(value, 0, 8)
            re.compile("en+").match(value, endpos=options.LIMIT)
            re.compile("j+").match(value, 0, 4096)
            Holder.PATTERN.search(value)
            re.sub("i+", "", value, count=2)
            filter(FILTERED.match, value)
            filter(re.compile("l+").search, value)
            re.sub("z+", "", value, 0)
            KEPT.fullmatch(value)
            other(KEPT)
            BOUNDED.split(value, 1)
            re.sub("o+", "", value, count=1)
            re.compile("d+", re.DEBUG).search(value)
            MATCHED.match(value)
            ANCHORED.match(value)
            ANCHORED.fullmatch(value)
            SEARCHED.match(value)
            SEARCHED.search(value)
            SEARCHED.match(value, 1)
            LATER.search(value, 1)
            filter(ROWS_MATCHED.match, *ROWS)
            BOTH.fullmatch(value)
            BOTH.search(value)
            other(PASSED)
            re.compile("c+").search(value)
            re.fullmatch("f+", value)
            re.sub("r+", "", value)
        """
    _write(tmp_path, "pkg/modes.py", source)

    partly_timed = ("SEARCHED", "STORED", "LATER", "ROWS_MATCHED")
    lines = enumerate(textwrap.dedent(source).splitlines(), 1)
    listed = sorted(f"pkg/modes.py:{n}" for n, line in lines if line.split(" = ")[0] in partly_timed)
    assert sorted(_MODULE.collect_regexes(tmp_path, ["pkg"])[1]) == listed
    assert _collect(tmp_path) == sorted(
        [
            ("m+", 0, "match"),
            ("a+", 0, "fullmatch"),
            ("a+", 0, "match"),
            ("s+", 0, "search"),
            ("b+", 0, "fullmatch"),
            ("b+", 0, "search"),
            ("p+", 0, "finditer"),
            ("k+", 0, "finditer"),
            ("k+", 0, "fullmatch"),
            ("t+", 0, "search"),
            ("q+", 0, "match"),
            ("x+", 0, "match"),
            ("lt+", 0, "search"),
            ("rm+", 0, "match"),
            ("tb+", 0, "finditer"),
            ("h+", 0, "fullmatch"),
            ("h+", 0, "search"),
            ("g+", 0, "search"),
            ("u+", 0, "match"),
            ("en+", 0, "match"),
            ("j+", 0, "match"),
            ("i+", 0, "finditer"),
            ("l+", 0, "search"),
            ("z+", 0, "finditer"),
            ("o+", 0, "search"),
            ("d+", 0, "search"),
            ("c+", 0, "search"),
            ("f+", 0, "fullmatch"),
            ("r+", 0, "finditer"),
        ]
    )


def test_reports_unresolved_patterns_and_skips_vendored_code(tmp_path: pathlib.Path) -> None:
    source = textwrap.dedent(
        """
        import re
        from os import sep as SEP
        from re import VERBOSE
        from re import MULTILINE as FLAG
        from re import IGNORECASE as CASED
        from re import search as find
        from re import match as find
        import re as rx
        import string

        try:
            from regex import fullmatch
        except ImportError:
            from re import fullmatch

        PATTERN = r"^[a-z]+"
        PATTERN += r"(\\w+\\s?)+$"
        AUGMENTED = re.compile(PATTERN)
        pattern = r"  A  "
        pattern = pattern.strip()
        pattern = pattern.lower()
        CYCLIC = re.compile(pattern)
        SHADOWED = r"x+"
        SEP = "/"
        IMPORTED = re.compile(SEP + "+")
        HANDLE = "a+"
        with open(__file__) as HANDLE:
            pass
        WITH = re.compile(HANDLE)
        ERROR = "b+"
        try:
            pass
        except Exception as ERROR:
            pass
        EXCEPT = re.compile(ERROR)
        LOOPED = "c+"
        for LOOPED in ("d+",):
            pass
        LOOP = re.compile(LOOPED)
        VERBOSE = 0
        REBOUND = re.compile("e+", VERBOSE)
        EXPANDED = re.compile("g+", **{"flags": re.I})
        STARRED = re.search("y+", *REST)
        FALLBACK = fullmatch("w+", "x")
        rx = re.compile("ra+")
        ALIASED = rx.compile("q+")
        CONSTANT = "c+"
        ATTRIBUTE = re.compile(CONFIG.CONSTANT)
        ITEMS = ["i+"]
        ITEMS[0] = "j+"
        SUBSCRIPTED = re.compile("|".join(ITEMS))
        APPENDED = ["k+"]
        APPENDED.append("l+")
        GROWN = re.compile("|".join(APPENDED))
        DELETED = ["d+"]
        del DELETED[0]
        REMOVED = re.compile("|".join(DELETED))
        SOURCE = ["so+"]
        COPY = SOURCE
        COPY[0] = "cp+"
        COPIED = re.compile("|".join(SOURCE))
        FILLED = ["fl+"]
        fill(FILLED)
        HANDED = re.compile("|".join(FILLED))
        SPENT = (part for part in ["sn+"])
        EXHAUSTED = re.compile("|".join(SPENT))
        GROUPS = (["gr+"],)
        for group in GROUPS:
            group.append("gs+")
        GROUPED = re.compile("|".join("".join(piece) for piece in GROUPS))
        CHAINED = LINKED = ["ch+"]
        LINKED.append("ci+")
        CHAIN = re.compile("|".join(CHAINED))
        MAPPED_LIST = ["ml+"]
        map(None, MAPPED_LIST)
        SHADOWED_MAP = re.compile("|".join(MAPPED_LIST))
        HANDED_ON = ["ho+"]
        "{:s}".format(b"x").join(HANDED_ON)
        JOINED_ELSEWHERE = re.compile("|".join(HANDED_ON))
        OVERFLOW = re.compile(b"%c" % 256)
        WIDE = re.compile("%0100000d" % 1)
        STAR = re.compile("%*d" % (2000, 1))
        ATTRIBUTE_FIELD = re.compile("{0.real}+".format(5))
        WIDE_FORMAT = re.compile("{:01000}".format(1))
        NESTED_FIELD = re.compile("{:{}}".format(1, "0999"))
        G1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        G2 = "{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}{0}".format(G1)
        G3 = G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2 + G2
        LONG = re.compile(G3)
        ADDED = re.compile(G3 + G3)
        FORMATTED_LARGE = re.compile("{0}{0}{0}{0}".format(G2))
        JOINED_LARGE = re.compile("".join([G3, G3]))
        LISTED_LARGE = [re.compile(p) for p in (G2, G2, G2, G2, G2, G2, G2, G2, G2, G2, G2, G2, G2, G2, G2, G2)]
        Q = ("", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "")
        STEPS = re.compile("".join(["".join(["".join(["".join(["" for a in Q]) for b in Q]) for c in Q]) for d in Q]))
        GENERATED = re.compile("(%s)+$" % (p for p in ["f"]))
        FORMATTED_GENERATOR = re.compile("({})+$".format(p for p in ["g"]))
        FILTERED = [re.fullmatch(p, "v") for p in ("fi+",) if p]
        FIRST = any(re.search(p, "v") for p in ("ge+",))
        for GUARDED in ("gd+",):
            if GUARDED:
                re.compile(GUARDED)
        for OPERAND in ("op+",):
            OPERAND and re.compile(OPERAND)
        for WALRUS in ("wa+",):
            [WALRUS := "wb+", re.compile(WALRUS)]
        POSITIONED = re.compile("ps+")
        POSITIONED.match("x", 1)
        KEYWORD_POSITIONED = re.compile("kp+")
        KEYWORD_POSITIONED.match("x", pos=1)
        TWICE = [re.compile(p) for p in ("tw+",) for p in ("tx+",)]
        for EARLY in ("ea+",):
            re.compile(EARLY)
            break
        for RAISED in ("ra+",):
            re.compile(RAISED)
            raise ValueError
        for OUTER in ("ou+",):
            re.compile(OUTER)
            for _ in ():
                pass
            else:
                break
        from .re import VERBOSE as RELATIVE
        RELATIVE_FLAGS = re.compile("rl+", RELATIVE)
        for WHILE in ("wh+",):
            while not re.fullmatch(WHILE, "x"):
                WHILE = "wi+"
        SHARED = re.compile("sh+")
        MIXED = (2,)
        MIXED = (re.I,)
        FORMATTED = re.compile("%s+" % MIXED)
        CONFLICT = re.compile("cf+", FLAG)
        MAPPED = re.compile("|".join(map(re.escape, ["mp"])))
        string = "st+"
        IMPORT = re.compile(string)
        DELETED_NAME = "dn+"
        del DELETED_NAME
        UNBOUND = re.compile(DELETED_NAME)
        CASED = re.compile("cs+")
        for REASSIGNED in ("v+",):
            REASSIGNED = re.escape(REASSIGNED)
            re.compile(REASSIGNED)
        for DEFINED in ("df+",):
            def DEFINED(): pass
            re.compile(DEFINED)
        for MODULE in ("md+",):
            import MODULE
            re.compile(MODULE)
        FOUND = find("fd+", "x")
        SPREAD = re.compile("sp+")
        SPREAD.match(*REST)


        def first():
            for RETURNED in ("rt+",):
                re.compile(RETURNED)
                return None


        def build(SHADOWED, SHARED):
            from re import VERBOSE as FLAG
            return re.compile(SHADOWED)


        def map(function, items):
            pass


        for PARAMETER in ("pa+",):
            check = lambda PARAMETER: re.compile(PARAMETER)
        KWARGS = re.compile("kw+").match("x", **{"endpos": 8})


        class Box:
            def __init__(self, other):
                self.rx = re.compile("bx+")
                self.lone = re.compile("ln+")
                other.rx.search("x")


        class Peer:
            SLOT = re.compile("sl+")

            def check(self):
                self.SLOT = None
                return self.lone.search("x")


        class Based(BASES.BASED):
            BASED = re.compile("bs+")
            NESTED = re.compile("ns+")

            class Inner:
                def check(self):
                    return self.NESTED.match("x")


        class Owned:
            OWNED = re.compile("ow+")


        def borrow(Owned):
            return Owned.OWNED.search("x")


        class Static:
            STATIC = re.compile("st+")

            @staticmethod
            def other(self, value):
                return self.STATIC.search(value)


        class Second:
            SECOND = re.compile("sc+")

            def other(value, self):
                return self.SECOND.search(value)
        """
    )
    _write(tmp_path, "pkg/dynamic.py", source)
    _write(tmp_path, "pkg/vendor/lib.py", 'import re\nre.compile("(a+)+$")\n')
    _write(tmp_path, "pkg/nul.py", "x = 1\0\n")
    _write(tmp_path, "pkg/sub/_vendor/lib.py", 'import re\nre.compile("(a+)+$")\n')

    regexes, unresolved = _MODULE.collect_regexes(tmp_path, ["pkg"])

    assert regexes == []
    calls = ("re.compile(", "rx.compile(", "re.search(", "fullmatch(", "find(")
    lines = [number for number, line in enumerate(source.splitlines(), 1) if any(call in line for call in calls)]
    assert sorted(unresolved, key=lambda location: int(location.rsplit(":", 1)[1])) == [
        f"pkg/dynamic.py:{number}" for number in lines
    ]
    assert len(lines) == 74


def test_escapes_the_delimiters_around_a_repeat() -> None:
    attacks = _MODULE._Analysis(_MODULE.Regex("x.py", 1, r'abcde"(?:\\.|[^"\\])*"', 0, "search")).attacks()

    assert any(attack.pump == '\\"' for attack in attacks)


def test_reports_a_regex_ending_with_a_negated_class() -> None:
    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, r"[^.]+$", 0, "search"))

    assert finding is not None
    assert finding.growth.startswith("polynomial")


@pytest.mark.parametrize(
    ("pattern", "flags", "ending"),
    [
        (r"[^,\n]+$", re.M, ","),
        (r"(?m)[^\r\n]+$", 0, "\r"),
        (r"[^§]+$", 0, "§"),
        (r"[^§¶]+$", 0, "§"),
        (r"[^Ѐ-ӿ]+$", 0, "Ѐ"),
    ],
)
def test_ends_attacks_with_a_character_the_final_class_excludes(pattern: str, flags: int, ending: str) -> None:
    assert ending in _MODULE._Analysis(_MODULE.Regex("x.py", 1, pattern, flags, "search")).suffixes


def test_builds_attacks_from_unusual_patterns() -> None:
    analysis = _MODULE._Analysis(_MODULE.Regex("x.py", 1, "«(x+)+y", 0, "search"))

    assert analysis.repeats[0][2] == "«"
    assert _MODULE._Analysis(_MODULE.Regex("x.py", 1, "(?a:(a+)+)$", 0, "fullmatch")).repeats


@pytest.mark.parametrize("pattern", [r"^[a-z]+\d*$", r"\bfoo\b", r",[^,]*", r"[\w']+|[.,!?;~@#$%^&*()+/-]"])
def test_does_not_report_a_linear_regex(pattern: str) -> None:
    assert _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "finditer")) is None


def test_reports_a_regex_only_when_its_method_makes_it_superlinear() -> None:
    pattern = r"\s*\[\d+ skipped\]$"

    assert _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "match")) is None
    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "search"))
    assert finding is not None
    assert finding.growth.startswith("polynomial")


def test_reports_a_regex_that_is_superlinear_only_over_every_match() -> None:
    pattern = r"<!--[\s\S]*?-->|<[^>]*(?:>|\Z)"

    assert _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "search")) is None
    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "finditer"))
    assert finding is not None
    assert finding.growth.startswith("polynomial")


def test_reports_a_bytes_regex() -> None:
    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, rb"\s*\[\d+ skipped\]$", 0, "search"))

    assert finding is not None
    assert finding.growth.startswith("polynomial")


def test_reports_a_regex_whose_first_input_is_already_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "PROBE_TIMEOUT", 1.0)
    monkeypatch.setattr(_MODULE, "CONFIRM_TARGET_SECONDS", 0.1)
    monkeypatch.setattr(_MODULE, "CONFIRM_START_SECONDS", 0.1 / 16)

    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, r"\s*\s*\s*x", 0, "search"))

    assert finding is not None
    assert finding.growth.startswith("polynomial")


def test_reports_an_exponential_regex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "PROBE_TIMEOUT", 1.0)
    monkeypatch.setattr(_MODULE, "QUICK_TIMEOUT", 0.5)

    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, r"^(a+)+$", 0, "match"))

    assert finding is not None
    assert finding.growth.startswith("exponential")


@pytest.mark.parametrize(
    "points,growth",
    [
        ([(100, 0.01), (141, 0.02), (200, 0.04), (283, 0.08)], "polynomial"),
        ([(100, 0.01), (141, 0.02), (200, 0.021), (283, 0.08)], None),
        ([(100, 0.01), (200, 0.02), (400, 0.04)], None),
        ([(10, 0.01), (11, 0.02), (12, 0.04), (13, 0.08)], "exponential"),
    ],
    ids=["quadratic", "one-flat-step", "linear", "exponential"],
)
def test_growth_needs_every_step_to_be_superlinear(points: list[tuple[int, float]], growth: object) -> None:
    result = _MODULE._growth(points)

    assert (result.split()[0] if result else None) == growth


def test_series_stops_early_when_the_time_grows_linearly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "_time", lambda regex, attack, count, timeout=None: count * 1e-5)

    points, timed_out = _MODULE._series(_MODULE.Regex("x.py", 1, "a+", 0, "search"), _MODULE.Attack("", "a", ""))

    assert timed_out is None
    assert len(points) <= _MODULE.LINEAR_POINTS + 1
    assert points[-1][0] < 4096


def test_a_failing_child_is_not_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    regex = _MODULE.Regex("x.py", 1, "(", 0, "search")
    attack = _MODULE.Attack("", "a", "")
    assert _MODULE._time(regex, attack, 10) == _MODULE.FAILED

    times = {512: 0.001, 724: 0.002}
    monkeypatch.setattr(_MODULE, "_time", lambda regex, attack, count, timeout=None: times.get(count, _MODULE.FAILED))
    assert _MODULE._series(regex, attack) == ([(512, 0.001), (724, 0.002)], None)


def test_confirm_keeps_the_smallest_time_over_several_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    series = [(256, 0.032), (362, 0.12), (512, 0.128), (724, 0.256)]
    rounds = {256: [0.032, 0.032], 362: [0.12, 0.064], 512: [0.2, 0.2], 724: [0.256, 0.256]}
    calls: dict[int, int] = {}

    def timed(regex, attack, count, timeout=None):
        calls[count] = calls.get(count, 0) + 1
        return rounds[count][calls[count] - 1]

    monkeypatch.setattr(_MODULE, "_series", lambda regex, attack: (series, None))
    monkeypatch.setattr(_MODULE, "_time", timed)

    finding = _MODULE.confirm(_MODULE.Regex("x.py", 1, "a+", 0, "search"), _MODULE.Attack("", "a", ""))

    assert finding is not None
    assert finding.growth == "polynomial (time grows as n**2.0)"
    assert calls == {256: 2, 362: 2, 512: 2, 724: 2}


def test_confirm_rejects_a_growth_that_timing_again_shows_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    series = [(256, 0.032), (362, 0.064), (512, 0.128), (724, 0.256)]
    monkeypatch.setattr(_MODULE, "_series", lambda regex, attack: (series, None))
    monkeypatch.setattr(_MODULE, "_time", lambda regex, attack, count, timeout=None: count * 0.0001)

    assert _MODULE.confirm(_MODULE.Regex("x.py", 1, "a+", 0, "search"), _MODULE.Attack("", "a", "")) is None


def test_reports_a_timeout_only_when_it_happens_again(monkeypatch: pytest.MonkeyPatch) -> None:
    regex = _MODULE.Regex("x.py", 1, "a+", 0, "search")
    attack = _MODULE.Attack("", "a", "")
    monkeypatch.setattr(_MODULE, "_series", lambda regex, attack: ([(100, 0.1)], 141))

    monkeypatch.setattr(_MODULE, "_time", lambda regex, attack, count, timeout=None: None if count == 141 else 0.1)
    finding = _MODULE.confirm(regex, attack)
    assert finding is not None
    assert finding.growth.startswith("superlinear")
    assert finding.repro_count == 141

    monkeypatch.setattr(_MODULE, "_time", lambda regex, attack, count, timeout=None: 0.1)
    assert _MODULE.confirm(regex, attack) is None


def test_keeps_screening_after_a_candidate_is_not_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    regex = _MODULE.Regex("x.py", 1, r"(a+)+b", 0, "search")
    starts: list[int] = []
    confirmed: list[object] = []

    def screen(regex, attacks, start=0):
        starts.append(start)
        return start + 2

    def confirm(regex, attack):
        confirmed.append(attack)
        return None if len(confirmed) == 1 else "finding"

    monkeypatch.setattr(_MODULE, "screen", screen)
    monkeypatch.setattr(_MODULE, "confirm", confirm)

    assert _MODULE.analyze(regex) == "finding"
    assert starts == [0, 3]
    assert confirmed[0] != confirmed[1]


def test_report_reproduces_the_finding(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "pkg/escapes.py", 'import re\n\nQUOTED = re.compile(r\'"(?:\\\\.|[^"\\\\])*"\')\n')
    regexes, _ = _MODULE.collect_regexes(tmp_path, ["pkg"])
    finding = _MODULE.analyze(regexes[0])
    assert finding is not None

    report = _MODULE.format_finding(finding)

    assert report.startswith("pkg/escapes.py:3: polynomial")
    command = shlex.split(report.rsplit("repro:   ", 1)[1])
    output = subprocess.run([sys.executable if arg == "python3" else arg for arg in command], capture_output=True)
    assert output.returncode == 0
    assert float(output.stdout) > 0


def test_main_fails_only_on_superlinear_regexes(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, "pkg/linear.py", 'import re\n\nre.search(r"key=[a-z]{1,32}", "")\n')
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 0

    _write(tmp_path, "pkg/quadratic.py", 'import re\n\nre.sub(r"\\s+$", "", "")\n')
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 1
    assert "pkg/quadratic.py:3: polynomial" in capsys.readouterr().err


def test_errors_of_the_check_are_reported_and_never_fail(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = 'import re\n\nre.search("a+", "")\nre.compile("b+")\nre.sub(r"\\s+$", "", "")\nre.search("(?<=a+)b", "")\n'
    _write(tmp_path, "pkg/calls.py", source)
    (tmp_path / "pkg" / "folder.py").mkdir()
    analyze = _MODULE.analyze
    monkeypatch.setattr(_MODULE, "analyze", lambda regex: 1 / 0 if regex.pattern == "a+" else analyze(regex))
    monkeypatch.setattr(_MODULE._Module, "modes_of_compiled", lambda self, call: {}["x"])
    monkeypatch.setattr(_MODULE, "format_finding", lambda finding: 1 / 0)
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 1
    errors = capsys.readouterr().err
    assert "pkg/calls.py:3: internal error (ZeroDivisionError: division by zero), not checked" in errors
    assert "pkg/calls.py:4: internal error (KeyError: 'x'), not checked" in errors
    assert "pkg/calls.py:5: polynomial" in errors
    assert "pkg/folder.py: internal error (IsADirectoryError" in errors
    assert "pkg/calls.py:6: does not compile on Python" in errors

    monkeypatch.setattr(_MODULE, "analyze", lambda regex: 1 / 0)
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 0
    capsys.readouterr()

    monkeypatch.setattr(_MODULE._Module, "values", lambda self, node: int([]))
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 0
    assert "pkg/calls.py:3: internal error (TypeError" in capsys.readouterr().err

    monkeypatch.setattr(_MODULE, "_collect_module", lambda *args: 1 / 0)
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 0
    assert "pkg/calls.py: internal error (ZeroDivisionError" in capsys.readouterr().err

    monkeypatch.setattr(_MODULE, "collect_regexes", lambda *args: 1 / 0)
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 0
    assert "stopped on an internal error" in capsys.readouterr().err


def test_stops_at_its_time_limit_and_fails_only_on_what_it_measured(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "pkg/two.py", 'import re\n\nre.search("a+", "")\nre.search("b+", "")\n')
    assert _MODULE.main(["--root", str(tmp_path), "--time-limit", "inf", "pkg"]) == 0
    assert "Checked 2 regexes" in capsys.readouterr().err
    assert _MODULE.main(["--root", str(tmp_path), "--time-limit", "0", "pkg"]) == 0
    assert "pkg/two.py: not read before the time limit, not checked" in capsys.readouterr().err

    def analyze(regex: object) -> object:
        if getattr(regex, "pattern") == "b+":
            time.sleep(2)
            return None
        attack = _MODULE.Attack("", "a", "!")
        return _MODULE.Finding(regex, attack, "polynomial (time grows as n**2.0)", ((100, 0.01), (200, 0.04)), 200)

    monkeypatch.setattr(_MODULE, "analyze", analyze)
    assert _MODULE.main(["--root", str(tmp_path), "--time-limit", "0.5", "--jobs", "2", "pkg"]) == 1
    errors = capsys.readouterr().err
    assert "pkg/two.py:4: not timed before the time limit, not checked" in errors
    assert "Stopped at the time limit of 0.5 s." in errors
    assert "pkg/two.py:3: polynomial (time grows as n**2.0)" in errors
    assert "Traceback" not in errors
    assert _MODULE.screen(_MODULE.Regex("pkg/two.py", 3, "a", 0, "search"), []) is None


def test_a_call_and_a_module_have_a_budget(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pairs = (
        'PAIRS = (("a", "b"), ("c", "d"), ("e", "f"), ("g", "h"))\nre.search("|".join(a + b for a, b in PAIRS), "")\n'
    )
    _write(tmp_path, "pkg/steps.py", "import re\n\n" + pairs)
    values = 'A = "aaaaaaaaaaaa+"\nB = "bbbbbbbbbbbb+"\nre.search(A, "")\nre.search(B, "")\n'
    _write(tmp_path, "pkg/values.py", "import re\n\n" + values)
    monkeypatch.setattr(_MODULE, "MAX_STEPS", 60)
    monkeypatch.setattr(_MODULE, "MAX_CACHED", 20)
    regexes, unresolved = _MODULE.collect_regexes(tmp_path, ["pkg"])
    assert [regex.pattern for regex in regexes] == ["aaaaaaaaaaaa+"]
    assert unresolved == ["pkg/steps.py:4", "pkg/values.py:6"]


def test_a_regex_with_too_many_attack_inputs_is_not_timed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "MAX_ATTACKS", 10)
    finding, error = _MODULE._analyze(_MODULE.Regex("pkg/a.py", 3, "(a+)+$", 0, "search"))
    assert finding is None
    assert error.startswith("pkg/a.py:3: ") and error.endswith(" attack inputs, more than 10")


def test_a_regex_with_too_many_distinct_characters_is_not_timed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "MAX_DISTINCT", 20)
    escaped = "".join(f"\\u{0x4E00 + index:04x}" for index in range(30)) + "+"
    finding, error = _MODULE._analyze(_MODULE.Regex("pkg/a.py", 3, escaped, 0, "search"))
    assert error == "pkg/a.py:3: 30 distinct characters, more than 20"
    ranges = "".join(f"[{chr(0x4E00 + 2 * index)}-{chr(0x4E01 + 2 * index)}]+" for index in range(15))
    finding, error = _MODULE._analyze(_MODULE.Regex("pkg/a.py", 4, ranges, 0, "search"))
    assert error == "pkg/a.py:4: 30 distinct characters, more than 20"


def test_a_screening_child_that_fails_is_an_internal_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "_SCREEN", "import sys; sys.stdin.read(); sys.exit(3)")
    finding, error = _MODULE._analyze(_MODULE.Regex("pkg/a.py", 3, "(a+)+$", 0, "search"))
    assert error == "pkg/a.py:3: internal error (_ChildFailed: a screening child exited with status 3)"


def test_a_stopped_run_kills_its_children_and_starts_no_more(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _MODULE._Run(time.monotonic() + 60)
    assert 110 < _MODULE._alarm(run) <= 120
    monkeypatch.setattr(_MODULE._WORKER, "run", run, raising=False)
    child = _MODULE._start_child("import time; time.sleep(60)")
    run.stop()
    assert child.wait(timeout=10) != 0
    with pytest.raises(_MODULE._Stopped):
        _MODULE._start_child("pass")
    _MODULE._end_child(child)


def test_a_child_ends_itself_after_its_alarm() -> None:
    regex = _MODULE.Regex("pkg/a.py", 3, "(a+)+$", 0, "match")
    spec = json.loads(_MODULE._spec(regex, prefix="", pump="a", suffix="!", count=40)) | {"alarm": 1}
    child = _MODULE._start_child(_MODULE._TIME)
    try:
        child.communicate((json.dumps(spec) + "\n").encode(), timeout=30)
    finally:
        _MODULE._end_child(child)
    assert child.returncode == -signal.SIGALRM


def test_a_partly_read_module_stops_the_report(capsys: pytest.CaptureFixture[str]) -> None:
    unresolved = ["pkg/late.py: not fully read before the time limit"]
    _MODULE._report([], unresolved, [], 1.0, types.SimpleNamespace(verbose=False, time_limit=1.0))
    errors = capsys.readouterr().err
    assert "pkg/late.py: not fully read before the time limit, not checked" in errors
    assert "Stopped at the time limit of 1 s." in errors


def test_a_module_read_past_the_time_limit_is_listed() -> None:
    tree = ast.parse('import re\n\nre.search("a+", "")\n')
    assert _MODULE._collect_module(tree, "pkg/late.py", 0.0) == (
        [],
        ["pkg/late.py: not fully read before the time limit"],
    )


@pytest.mark.skipif(sys.version_info < (3, 10), reason="match statements need Python 3.10")
def test_a_match_capture_rebinds_a_name(tmp_path: pathlib.Path) -> None:
    source = """
        import re

        PATTERN = STARRED = MAPPED = r"^(a+)+$"
        match "a+":
            case [*STARRED]:
                pass
            case {**MAPPED}:
                pass
            case PATTERN:
                pass
        re.search(PATTERN, "")
        re.search(STARRED, "")
        re.search(MAPPED, "")
        """
    _write(tmp_path, "pkg/capture.py", source)
    assert _MODULE.collect_regexes(tmp_path, ["pkg"]) == (
        [],
        ["pkg/capture.py:12", "pkg/capture.py:13", "pkg/capture.py:14"],
    )
