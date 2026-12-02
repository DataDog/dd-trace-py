"""Tests for the regex linearity checker."""

from __future__ import annotations

import importlib.util
import pathlib
import re
import shlex
import subprocess
import sys
import textwrap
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


def _collect(root: pathlib.Path) -> dict[object, tuple[int, str]]:
    regexes, _ = _MODULE.collect_regexes(root, ["pkg"])
    return {regex.pattern: (regex.flags, regex.mode) for regex in regexes}


def test_resolves_patterns_built_from_constants(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        "pkg/patterns.py",
        """
        import re

        WORD = r"[a-z]+"
        NAMES = ("a.b", "c")
        CONCATENATED = re.compile(WORD + r"\\d", re.I | re.M)
        FORMATTED = re.compile(f"^{WORD}$")
        JOINED = re.compile("|".join(["x", "y"]))
        ESCAPED = re.compile("|".join(map(re.escape, NAMES)))
        BYTES = re.compile(b"[0-9]+", flags=re.ASCII)
        COMPILED = [re.compile(p) for p in ("u+", "v+")]
        """,
    )

    assert _collect(tmp_path) == {
        r"[a-z]+\d": (re.I | re.M, "finditer"),
        "^[a-z]+$": (0, "finditer"),
        "x|y": (0, "finditer"),
        r"a\.b|c": (0, "finditer"),
        b"[0-9]+": (re.ASCII, "finditer"),
        "u+": (0, "finditer"),
        "v+": (0, "finditer"),
    }


def test_times_a_regex_with_the_costliest_method_it_is_called_with(tmp_path: pathlib.Path) -> None:
    _write(
        tmp_path,
        "pkg/modes.py",
        """
        import re

        MATCHED = re.compile("m+")
        SEARCHED = re.compile("s+")
        PASSED = re.compile("p+")


        def use(value, other):
            MATCHED.match(value)
            SEARCHED.match(value)
            SEARCHED.search(value)
            other(PASSED)
            re.fullmatch("f+", value)
            re.sub("r+", "", value)
        """,
    )

    assert _collect(tmp_path) == {
        "m+": (0, "match"),
        "s+": (0, "search"),
        "p+": (0, "finditer"),
        "f+": (0, "fullmatch"),
        "r+": (0, "finditer"),
    }


def test_reports_unresolved_patterns_and_skips_vendored_code(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "pkg/dynamic.py", "import re\n\ndef build(pattern):\n    return re.compile(pattern)\n")
    _write(tmp_path, "pkg/vendor/lib.py", 'import re\nre.compile("(a+)+$")\n')
    _write(tmp_path, "pkg/sub/_vendor/lib.py", 'import re\nre.compile("(a+)+$")\n')

    regexes, unresolved = _MODULE.collect_regexes(tmp_path, ["pkg"])

    assert regexes == []
    assert unresolved == ["pkg/dynamic.py:4"]


@pytest.mark.parametrize("pattern", [r"^[a-z]+\d*$", r"\bfoo\b", r",[^,]*"])
def test_does_not_report_a_linear_regex(pattern: str) -> None:
    assert _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "search")) is None


def test_reports_a_regex_only_when_its_method_makes_it_superlinear() -> None:
    pattern = r"\s*\[\d+ skipped\]$"

    assert _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "match")) is None
    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "search"))
    assert finding is not None
    assert finding.growth.startswith("quadratic")


def test_reports_a_regex_that_is_superlinear_only_over_every_match() -> None:
    pattern = r"<!--[\s\S]*?-->|<[^>]*(?:>|\Z)"

    assert _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "search")) is None
    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, pattern, 0, "finditer"))
    assert finding is not None
    assert finding.growth.startswith("quadratic")


def test_reports_an_exponential_regex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_MODULE, "PROBE_TIMEOUT", 1.0)
    monkeypatch.setattr(_MODULE, "CONFIRM_TIMEOUT", 1.0)

    finding = _MODULE.analyze(_MODULE.Regex("x.py", 1, r"^(a+)+$", 0, "match"))

    assert finding is not None
    assert finding.growth.startswith("exponential")


def test_report_reproduces_the_finding(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "pkg/escapes.py", 'import re\n\nQUOTED = re.compile(r\'"(?:\\\\.|[^"\\\\])*"\')\n')
    regexes, _ = _MODULE.collect_regexes(tmp_path, ["pkg"])
    finding = _MODULE.analyze(regexes[0])
    assert finding is not None

    report = _MODULE.format_finding(finding)

    assert report.startswith("pkg/escapes.py:3: quadratic")
    command = shlex.split(report.rsplit("repro:   ", 1)[1])
    output = subprocess.run([sys.executable if arg == "python3" else arg for arg in command], capture_output=True)
    assert output.returncode == 0
    assert float(output.stdout) > 0


def test_main_fails_only_on_superlinear_regexes(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, "pkg/linear.py", 'import re\n\nre.search(r"key=[a-z]{1,32}", "")\n')
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 0

    _write(tmp_path, "pkg/quadratic.py", 'import re\n\nre.sub(r"\\s+$", "", "")\n')
    assert _MODULE.main(["--root", str(tmp_path), "pkg"]) == 1
    assert "pkg/quadratic.py:3: quadratic" in capsys.readouterr().err
