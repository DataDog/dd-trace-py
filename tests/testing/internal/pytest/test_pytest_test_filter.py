"""Tests for the test filter a test runner hands the plugin with --ddtrace-test-filter."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sys
import typing as t
from unittest.mock import patch

from _pytest.pytester import Pytester
import pytest

from ddtrace.testing.internal.pytest._test_filter import matches
from tests.testing.mocks import mock_api_client_settings
from tests.testing.mocks import setup_standard_mocks


LONG_FILE = """
import pytest

def test_a(): pass
def test_ab(): pass

@pytest.mark.parametrize("n", [1, 2])
def test_p(n): pass

class TestC:
    def test_m(self): pass
    def test_m2(self): pass
"""


def _write_filter(
    pytester: Pytester, files: dict[str, dict[str, list[str]]], directory: t.Optional[Path] = None
) -> Path:
    path = Path(pytester.path) / "filter.json"
    path.write_text(json.dumps({"dir": str(directory or pytester.path), "files": files}))
    return path


def _run(pytester: Pytester, filter_path: t.Optional[Path], *args: str, ddtrace: bool = True) -> t.Any:
    filter_args = [f"--ddtrace-test-filter={filter_path}"] if filter_path is not None else []
    ddtrace_args = ["--ddtrace"] if ddtrace else []
    with (
        patch(
            "ddtrace.testing.internal.session_manager.APIClient",
            return_value=mock_api_client_settings(),
        ),
        setup_standard_mocks(),
    ):
        return pytester.inline_run(*ddtrace_args, "-p", "no:randomly", *filter_args, *args)


def _passed(result: t.Any) -> list[str]:
    passed, _skipped, _failed = result.listoutcomes()
    return sorted(report.nodeid for report in passed if report.when == "call")


def _applied(filter_path: Path) -> bool:
    return os.path.exists(str(filter_path) + ".applied")


class TestMatches:
    @pytest.mark.parametrize(
        "name,names,expected",
        [
            ("test_a", {"test_a"}, True),
            ("test_ab", {"test_a"}, False),
            ("test_p[1]", {"test_p"}, True),
            ("test_p[a::b]", {"test_p"}, True),
            ("test_p[1]", {"test_p[1]"}, True),
            ("test_p[2]", {"test_p[1]"}, False),
            ("TestC::test_m", {"TestC"}, True),
            ("TestC::test_m", {"TestC::test_m"}, True),
            ("TestC::test_m2", {"TestC::test_m"}, False),
            ("TestCD::test_m", {"TestC"}, False),
        ],
    )
    def test_matches_the_name_or_a_test_under_it(self, name: str, names: set[str], expected: bool) -> None:
        assert matches(name, names) is expected


class TestTestFilter:
    def test_keep_runs_only_the_listed_tests(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE, test_other="def test_o(): pass\n")
        filter_path = _write_filter(
            pytester,
            {"test_long.py": {"keep": ["test_long.py::test_a", "test_long.py::test_p", "test_long.py::TestC::test_m"]}},
        )

        result = _run(pytester, filter_path, "test_long.py", "test_other.py")

        assert result.ret == 0
        assert _passed(result) == [
            "test_long.py::TestC::test_m",
            "test_long.py::test_a",
            "test_long.py::test_p[1]",
            "test_long.py::test_p[2]",
            "test_other.py::test_o",
        ]
        assert _applied(filter_path)

    def test_drop_runs_the_rest_of_the_file(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE)
        # test_gone was removed since the plan: it matches nothing and is ignored.
        filter_path = _write_filter(
            pytester, {"test_long.py": {"drop": ["test_long.py::test_a", "test_long.py::test_gone"]}}
        )

        result = _run(pytester, filter_path, "test_long.py")

        assert result.ret == 0
        assert _passed(result) == [
            "test_long.py::TestC::test_m",
            "test_long.py::TestC::test_m2",
            "test_long.py::test_ab",
            "test_long.py::test_p[1]",
            "test_long.py::test_p[2]",
        ]

    def test_a_symlink_to_a_filtered_file_is_a_file_of_its_own(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_x="def test_a(): pass\ndef test_other(): pass\n")
        try:
            (pytester.path / "test_alias.py").symlink_to("test_x.py")
        except OSError as e:
            pytest.skip(f"symlinks are unavailable: {e}")
        filter_path = _write_filter(pytester, {"test_x.py": {"keep": ["test_x.py::test_a"]}})

        result = _run(pytester, filter_path, "test_x.py", "test_alias.py")

        assert result.ret == 0
        assert _passed(result) == ["test_alias.py::test_a", "test_alias.py::test_other", "test_x.py::test_a"]

    def test_filtered_files_under_a_directory_argument_are_filtered(self, pytester: Pytester) -> None:
        # Not "tests": the inner session runs in this process, where that package is dd-trace-py's own.
        pytester.mkpydir("suite")
        (pytester.path / "suite" / "test_long.py").write_text(LONG_FILE)
        filter_path = _write_filter(pytester, {"suite/test_long.py": {"keep": ["suite/test_long.py::test_a"]}})

        result = _run(pytester, filter_path, "suite")

        assert result.ret == 0
        assert _passed(result) == ["suite/test_long.py::test_a"]

    def test_refuses_filtered_files_outside_its_arguments(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE, test_other="def test_o(): pass\n")
        filter_path = _write_filter(pytester, {"test_long.py": {"keep": ["test_long.py::test_a"]}})

        result = _run(pytester, filter_path, "test_other.py")

        # The kept tests of test_long.py would run nowhere.
        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert not _applied(filter_path)

    def test_ignores_sessions_started_in_another_directory(self, pytester: Pytester, tmp_path: Path) -> None:
        # A pytest session that a test starts itself elsewhere inherits the option through PYTEST_ADDOPTS.
        pytester.makepyfile(test_long=LONG_FILE)
        filter_path = _write_filter(pytester, {"test_long.py": {"keep": ["test_long.py::test_a"]}}, directory=tmp_path)

        result = _run(pytester, filter_path, "test_long.py")

        assert result.ret == 0
        assert len(_passed(result)) == 6
        assert not _applied(filter_path)

    def test_does_nothing_without_the_option(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE)

        result = _run(pytester, None, "test_long.py")

        assert result.ret == 0
        assert len(_passed(result)) == 6

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            "{}",
            '{"dir": null, "files": {}}',
            '{"dir": "relative", "files": {}}',
            '{"dir": ".", "files": []}',
            '{"dir": ".", "files": {"test_long.py": null}}',
            '{"dir": ".", "files": {"test_long.py": ["test_long.py::test_a"]}}',
            '{"dir": ".", "files": {"test_long.py": {"keep": "test_long.py::test_a"}}}',
            '{"dir": ".", "files": {"test_long.py": {"keep": [1]}}}',
        ],
    )
    def test_refuses_a_malformed_filter(self, pytester: Pytester, content: str) -> None:
        pytester.makepyfile(test_long=LONG_FILE)
        filter_path = Path(pytester.path) / "filter.json"
        filter_path.write_text(content.replace('"."', json.dumps(str(pytester.path))))

        result = _run(pytester, filter_path, "test_long.py")

        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert not _applied(filter_path)

    def test_refuses_a_missing_filter(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE)
        filter_path = Path(pytester.path) / "missing.json"

        result = _run(pytester, filter_path, "test_long.py")

        assert result.ret == pytest.ExitCode.USAGE_ERROR

    @pytest.mark.parametrize("disabled_by", ["no --ddtrace", "kill switch"])
    def test_applies_without_test_optimization(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, disabled_by: str
    ) -> None:
        # Which tests a split job runs must not depend on whether Test Optimization started.
        if disabled_by == "kill switch":
            monkeypatch.setenv("DD_CIVISIBILITY_ENABLED", "false")
        pytester.makepyfile(test_long=LONG_FILE)
        filter_path = _write_filter(pytester, {"test_long.py": {"keep": ["test_long.py::test_a"]}})

        result = _run(pytester, filter_path, "test_long.py", ddtrace=disabled_by != "no --ddtrace")

        assert result.ret == 0
        assert _passed(result) == ["test_long.py::test_a"]
        assert _applied(filter_path)

    def test_reads_the_filter_whatever_its_unicode_encoding(self, pytester: Pytester) -> None:
        # The JSON decoder detects UTF-8, UTF-16 and UTF-32, so the locale's encoding doesn't matter.
        pytester.makepyfile(**{"test_\u00fcml": LONG_FILE})
        filter_path = Path(pytester.path) / "filter.json"
        rules = {"dir": str(pytester.path), "files": {"test_\u00fcml.py": {"keep": ["test_\u00fcml.py::test_a"]}}}
        filter_path.write_bytes(json.dumps(rules, ensure_ascii=False).encode("utf-16"))

        result = _run(pytester, filter_path, "test_\u00fcml.py")

        assert result.ret == 0
        assert _passed(result) == ["test_\u00fcml.py::test_a"]

    @pytest.mark.parametrize("value", ["", "filter.json"])
    def test_refuses_an_empty_or_relative_filter_path(self, pytester: Pytester, value: str) -> None:
        # A relative path would resolve elsewhere in a pytest run that a test starts in another directory.
        pytester.makepyfile(test_long=LONG_FILE)
        _write_filter(pytester, {"test_long.py": {"keep": ["test_long.py::test_a"]}})

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(),
            ),
            setup_standard_mocks(),
        ):
            result = pytester.inline_run(
                "--ddtrace", "-p", "no:randomly", f"--ddtrace-test-filter={value}", "test_long.py"
            )

        assert result.ret == pytest.ExitCode.USAGE_ERROR

    def test_a_parent_directory_argument_covers_filtered_files(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # pytest starts in start/ and collects its parent, which holds start/test_long.py.
        start = Path(pytester.path) / "start"
        start.mkdir()
        (start / "test_long.py").write_text(LONG_FILE)
        monkeypatch.chdir(start)
        filter_path = start / "filter.json"
        filter_path.write_text(
            json.dumps({"dir": str(start), "files": {"test_long.py": {"keep": ["test_long.py::test_a"]}}})
        )

        result = _run(pytester, filter_path, "..")

        assert result.ret == 0
        assert _passed(result) == ["start/test_long.py::test_a"]

    def test_pyargs_module_names_skip_the_argument_check(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Module names aren't paths: the plugin can't tell which files they cover, so it doesn't refuse them.
        pytester.mkpydir("pkg")
        (Path(pytester.path) / "pkg" / "test_long.py").write_text(LONG_FILE)
        # Not pytester.syspathinsert(): on pytest 6 it imports pkg_resources, which setuptools may not provide.
        monkeypatch.setattr(sys, "path", [str(pytester.path), *sys.path])
        importlib.invalidate_caches()
        filter_path = _write_filter(pytester, {"pkg/test_long.py": {"keep": ["pkg/test_long.py::test_a"]}})

        result = _run(pytester, filter_path, "--pyargs", "pkg.test_long")

        assert result.ret == 0
        assert _passed(result) == ["pkg/test_long.py::test_a"]

    @pytest.mark.skipif(os.name != "nt", reason="drive letters exist only on Windows")
    def test_drive_letters_match_whatever_their_case(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE)
        filter_path = _write_filter(pytester, {"test_long.py": {"keep": ["test_long.py::test_a"]}})
        argument = str(pytester.path / "test_long.py")
        argument = argument[0].swapcase() + argument[1:]

        result = _run(pytester, filter_path, argument)

        assert result.ret == 0
        assert _passed(result) == ["test_long.py::test_a"]

    @pytest.mark.skipif(os.name != "nt", reason="drive letters exist only on Windows")
    def test_refuses_a_filter_path_without_a_drive(self, pytester: Pytester) -> None:
        pytester.makepyfile(test_long=LONG_FILE)
        filter_path = _write_filter(pytester, {"test_long.py": {"keep": ["test_long.py::test_a"]}})
        _drive, driveless = os.path.splitdrive(str(filter_path))

        result = _run(pytester, Path(driveless), "test_long.py")

        assert result.ret == pytest.ExitCode.USAGE_ERROR
