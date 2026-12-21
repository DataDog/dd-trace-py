"""Tests for the deprecated-anchor checker."""

from __future__ import annotations

import importlib.util
import pathlib
import time
import types
from typing import Optional

import pytest


_SCRIPT_PATH: pathlib.Path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "check_no_new_aidev_anchors.py"
_SPEC: Optional[importlib.machinery.ModuleSpec] = importlib.util.spec_from_file_location(
    "check_no_new_aidev_anchors", _SCRIPT_PATH
)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE: types.ModuleType = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


@pytest.mark.parametrize(
    "line",
    [
        "+ # AIDEV-NOTE: Python comment",
        "+ value # AIDEV-TODO: inline Python comment",
        "+ // AIDEV-QUESTION: C++ comment",
        "+ /* AIDEV-NOTE: block comment */",
        "+ * AIDEV-TODO: block continuation",
        "+ AIDEV-QUESTION: block continuation */",
        "+ AIDEV-NOTE: multiline docstring anchor",
        "+ # AIDEV-CONTEXT: future anchor type",
    ],
)
def test_is_anchor_line_detects_comment_forms(line: str) -> None:
    assert _MODULE._is_anchor_line(line)


@pytest.mark.parametrize(
    "line",
    [
        "+ This prose mentions `AIDEV-NOTE:` but is not a comment.",
        '+ value = "/* AIDE" "V-NOTE: inside a string */"',
        '+ value = "# AIDE" "V-TODO: inside a string"',
    ],
)
def test_is_anchor_line_ignores_strings(line: str) -> None:
    assert not _MODULE._is_anchor_line(line)


@pytest.mark.parametrize(
    "line",
    [
        "+ https://example.test// AIDEV-QUESTION: URL text",
        "+ value * AIDEV-NOTE: multiplication expression",
    ],
)
def test_is_anchor_line_detects_any_unquoted_occurrence(line: str) -> None:
    assert _MODULE._is_anchor_line(line)


@pytest.mark.parametrize(
    "line",
    [
        '+ """AIDEV-NOTE: docstring opening line"""',
        '+ r"""AIDEV-NOTE: prefixed raw docstring"""',
        "+     rf'''AIDEV-TODO: prefixed docstring'''",
        "+     AIDEV-TODO: multiline docstring line",
    ],
)
def test_is_anchor_line_detects_docstrings(line: str) -> None:
    assert _MODULE._is_anchor_line(line)


@pytest.mark.parametrize(
    "line",
    [
        '+ value = """AIDEV-NOTE: string content"""',
        '+ value = r"""AIDEV-NOTE: prefixed string content"""',
    ],
)
def test_is_anchor_line_ignores_triple_quoted_strings(line: str) -> None:
    assert not _MODULE._is_anchor_line(line)


@pytest.mark.parametrize(
    "path",
    [
        "AGENTS.md",
        "docs/contributing.rst",
        "scripts/check_no_new_aidev_anchors.py",
        "tests/internal/test_check_no_new_aidev_anchors.py",
        ".cursor/rules/ai-guard.mdc",
        ".cursor/rules/dd-trace-py.mdc",
    ],
)
def test_is_excluded_path_allows_policy_and_checker_files(path: str) -> None:
    assert _MODULE._is_excluded_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "ddtrace/profiling/collector.py",
        "tests/contrib/test_flask.py",
        "src/nested/example.py",
    ],
)
def test_is_excluded_path_checks_production_and_other_tests(path: str) -> None:
    assert not _MODULE._is_excluded_path(path)


def test_added_lines_skips_excluded_checker_test_file(monkeypatch: pytest.MonkeyPatch) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/tests/internal/test_check_no_new_aidev_anchors.py "
            "b/tests/internal/test_check_no_new_aidev_anchors.py",
            "--- a/tests/internal/test_check_no_new_aidev_anchors.py",
            "+++ b/tests/internal/test_check_no_new_aidev_anchors.py",
            "@@ -1 +1,2 @@",
            "+# AIDEV-NOTE: fixture anchor",
            "+unchanged",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == []


def test_added_lines_ignores_deleted_anchors(monkeypatch: pytest.MonkeyPatch) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/example.py b/example.py",
            "--- a/example.py",
            "+++ b/example.py",
            "@@ -1,2 +1,1 @@",
            "-# AIDEV-NOTE: legacy anchor",
            " unchanged",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == []


def test_added_lines_flags_new_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/example.py b/example.py",
            "--- a/example.py",
            "+++ b/example.py",
            "@@ -1 +1,2 @@",
            "+# AIDEV-NOTE: new anchor",
            "+unchanged",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == [("example.py", "# AIDEV-NOTE: new anchor")]


def test_added_lines_flags_plus_plus_b_aidev_evasion(monkeypatch: pytest.MonkeyPatch) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/example.py b/example.py",
            "--- a/example.py",
            "+++ b/example.py",
            "@@ -1 +1,2 @@",
            "+++ b/AIDEV-NOTE: evasion",
            "+unchanged",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == [("example.py", "++ b/AIDEV-NOTE: evasion")]


def test_added_lines_sets_current_file_from_real_header(monkeypatch: pytest.MonkeyPatch) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/src/nested/example.py b/src/nested/example.py",
            "--- a/src/nested/example.py",
            "+++ b/src/nested/example.py",
            "@@ -1 +1 @@",
            "+# AIDEV-NOTE: nested path",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == [("src/nested/example.py", "# AIDEV-NOTE: nested path")]


def test_added_lines_flags_content_starting_with_plus_plus(monkeypatch: pytest.MonkeyPatch) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/example.py b/example.py",
            "--- a/example.py",
            "+++ b/example.py",
            "@@ -1 +1,2 @@",
            "+++ AIDEV-NOTE: content starts with plus signs",
            "+unchanged",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == [("example.py", "++ AIDEV-NOTE: content starts with plus signs")]


@pytest.mark.parametrize(
    "added_line,expected_content",
    [
        ('+return """AIDEV-NOTE: bypass via return string"""', 'return """AIDEV-NOTE: bypass via return string"""'),
        ('+def f(): "AIDEV-NOTE: inline docstring"', 'def f(): "AIDEV-NOTE: inline docstring"'),
        ("+# It's an AIDEV-NOTE: user's token", "# It's an AIDEV-NOTE: user's token"),
    ],
)
def test_added_lines_flags_anchor_inside_string(
    monkeypatch: pytest.MonkeyPatch,
    added_line: str,
    expected_content: str,
) -> None:
    diff: str = "\n".join(
        [
            "diff --git a/example.py b/example.py",
            "--- a/example.py",
            "+++ b/example.py",
            "@@ -1 +1,2 @@",
            added_line,
            "+unchanged",
        ]
    )

    def fake_merge_base(base_ref: str) -> str:
        return "base"

    def fake_run(
        command: list[str],
        *,
        capture_output: bool,
        check: bool,
        text: bool,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=diff)

    monkeypatch.setattr(_MODULE, "_merge_base", fake_merge_base)
    monkeypatch.setattr(_MODULE.subprocess, "run", fake_run)

    violations: list[tuple[str, str]] = _MODULE._added_lines("origin/main")

    assert violations == [("example.py", expected_content)]


@pytest.mark.parametrize("quote,escaped", [("'", '\\"'), ('"', "\\'"), ("`", '\\"')])
def test_is_anchor_line_escaped_quotes_do_not_backtrack(quote: str, escaped: str) -> None:
    # An unterminated string full of escaped quotes used to take exponential time to scan.
    line: str = f"+ value = {quote}" + escaped * 200 + " tail"

    start: float = time.perf_counter()
    assert not _MODULE._is_anchor_line(line)
    assert time.perf_counter() - start < 1.0


def test_is_anchor_line_detects_anchor_after_long_escaped_string() -> None:
    line: str = "+ value = '" + ('\\"' * 200) + "'  # AIDE" + "V-NOTE: real anchor"

    assert _MODULE._is_anchor_line(line)


def test_is_anchor_line_ignores_anchor_inside_escaped_string() -> None:
    assert not _MODULE._is_anchor_line('+ value = "say \\"hi\\" AIDE' + 'V-NOTE: quoted"')
