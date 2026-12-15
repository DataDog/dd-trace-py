"""Integration tests for the test discovery mode (DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import typing as t

from _pytest.pytester import Pytester
import pytest

from ddtrace.testing.internal.pytest import _discovery


class TestDiscoveryMode:
    """Tests for pytest_collection_finish in discovery mode.

    Discovery mode: DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED=1 causes pytest to write
    collected tests as JSON Lines to a file and exit without running any tests.
    """

    @pytest.fixture(autouse=True)
    def output_file(self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Use a stable output path inside the pytester tmpdir for each test."""
        output = pytester.path / "discovery_output.json"
        monkeypatch.setenv("DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED", "1")
        monkeypatch.setenv("DD_TEST_OPTIMIZATION_DISCOVERY_FILE", str(output))
        return output

    def _read_discovered(self, output_file: Path) -> list[dict]:
        return [json.loads(line) for line in output_file.read_text().splitlines() if line.strip()]

    # ------------------------------------------------------------------
    # Basic behaviour
    # ------------------------------------------------------------------

    def test_writes_json_lines_file(self, pytester: Pytester, output_file: Path) -> None:
        """Discovery mode writes one JSON object per line for each collected test."""
        pytester.makepyfile(
            test_foo="""
            def test_alpha():
                pass

            def test_beta():
                pass
            """
        )

        result = pytester.inline_run()

        assert result.ret == 0
        tests = self._read_discovered(output_file)
        assert len(tests) == 2
        names = {t["name"] for t in tests}
        assert names == {"test_alpha", "test_beta"}

    def test_no_items_collected_writes_empty_file(self, pytester: Pytester, output_file: Path) -> None:
        """When no tests are collected the output file is created but empty."""
        pytester.makepyfile(test_empty="")

        result = pytester.inline_run()

        assert result.ret == 0
        assert output_file.exists()
        assert output_file.read_text(encoding="utf-8") == ""

    def test_does_not_run_tests(self, pytester: Pytester, output_file: Path) -> None:
        """Discovery mode exits after collection — test bodies are never executed."""
        pytester.makepyfile(
            test_boom="""
            def test_would_fail():
                raise RuntimeError("This should never run")
            """
        )

        result = pytester.inline_run()

        assert result.ret == 0

    def test_json_fields_are_correct(self, pytester: Pytester, output_file: Path) -> None:
        """Each JSON object has name, suite, module, parameters, suiteSourceFile, unskippable.

        module is the dotted directory path of the test file (matching what the
        plugin reports at run time), not the framework name. A root-level file
        has an empty module; a nested file carries the dotted path.
        """
        # Root-level test: module should be ""
        pytester.makepyfile(
            test_fields="""
            def test_something():
                pass
            """
        )
        # Nested test: module should reflect the subdirectory
        pytester.mkdir("subpkg")
        pytester.path.joinpath("subpkg", "test_nested.py").write_text("def test_inner(): pass")

        pytester.inline_run()

        tests = {e["suite"]: e for e in self._read_discovered(output_file)}

        root_entry = tests["test_fields.py"]
        assert root_entry["name"] == "test_something"
        assert root_entry["module"] == ""
        assert root_entry["parameters"] is None
        assert root_entry["suiteSourceFile"].endswith("test_fields.py")
        assert root_entry["unskippable"] is False

        nested_entry = tests["test_nested.py"]
        assert nested_entry["name"] == "test_inner"
        assert nested_entry["module"] == "subpkg"
        assert nested_entry["suiteSourceFile"].endswith("test_nested.py")

    def test_exit_code_zero(self, pytester: Pytester, output_file: Path) -> None:
        """Discovery mode exits with code 0 when collection succeeds."""
        pytester.makepyfile(test_x="def test_pass(): pass")
        result = pytester.inline_run()
        assert result.ret == 0

    # ------------------------------------------------------------------
    # Collection errors
    # ------------------------------------------------------------------

    def test_collection_error_exits_nonzero_and_writes_partial_results(
        self, pytester: Pytester, output_file: Path
    ) -> None:
        """A file that fails collection makes discovery exit 2 (pytest's own
        collection-interrupt status) while still writing the tests that did
        collect. Without this, files failing collection (import errors,
        same-basename import mismatches, ...) silently drop out of the
        discovery output and consumers see a successful run.
        """
        pytester.makepyfile(
            test_ok="""
            def test_good():
                pass
            """,
        )
        pytester.makepyfile(
            test_broken="""
            import nonexistent_module_for_discovery_test

            def test_never_collected():
                pass
            """,
        )

        result = pytester.inline_run()

        assert result.ret == 2
        # Partial results are still written: the consumer can decide what to do.
        tests = self._read_discovered(output_file)
        assert [t["name"] for t in tests] == ["test_good"]
        assert "test_never_collected" not in {t["name"] for t in tests}

    def test_collection_error_message_names_failing_node(self, pytester: Pytester, output_file: Path) -> None:
        """The exit message names the file(s) that failed collection."""
        pytester.makepyfile(
            test_broken2="""
            import another_nonexistent_module_for_discovery_test

            def test_never_collected():
                pass
            """,
        )

        result = pytester.runpytest_subprocess()

        assert result.ret == 2
        result.stdout.fnmatch_lines(["*Test discovery found 1 collection error*test_broken2.py*"])

    def test_collection_error_with_continue_flag_exits_zero(self, pytester: Pytester, output_file: Path) -> None:
        """--continue-on-collection-errors keeps the exit code 0, mirroring
        pytest's own semantics, while logging the errors.
        """
        pytester.makepyfile(
            test_ok2="""
            def test_good2():
                pass
            """,
        )
        pytester.makepyfile(
            test_broken3="""
            import yet_another_nonexistent_module

            def test_never_collected2():
                pass
            """,
        )

        result = pytester.inline_run("--continue-on-collection-errors")

        assert result.ret == 0
        tests = self._read_discovered(output_file)
        assert [t["name"] for t in tests] == ["test_good2"]

    # ------------------------------------------------------------------
    # Parametrized tests
    # ------------------------------------------------------------------

    def test_parametrized_tests_include_parameters(self, pytester: Pytester, output_file: Path) -> None:
        """Parametrized tests have their parameters encoded in the parameters field."""
        pytester.makepyfile(
            test_params="""
            import pytest

            @pytest.mark.parametrize("x,y", [(1, 2), (3, 4)])
            def test_add(x, y):
                pass
            """
        )

        pytester.inline_run()

        tests = self._read_discovered(output_file)
        assert len(tests) == 2
        for entry in tests:
            assert entry["parameters"] is not None
            params = json.loads(entry["parameters"])
            assert "arguments" in params
            assert "x" in params["arguments"]
            assert "y" in params["arguments"]

    # ------------------------------------------------------------------
    # Skip filtering
    # ------------------------------------------------------------------

    def test_skip_marked_tests_are_excluded(self, pytester: Pytester, output_file: Path) -> None:
        """Tests decorated with @pytest.mark.skip are excluded from the output."""
        pytester.makepyfile(
            test_skip="""
            import pytest

            @pytest.mark.skip(reason="not ready")
            def test_skipped():
                pass

            def test_included():
                pass
            """
        )

        pytester.inline_run()

        tests = self._read_discovered(output_file)
        assert len(tests) == 1
        assert tests[0]["name"] == "test_included"

    def test_skipif_true_tests_are_excluded(self, pytester: Pytester, output_file: Path) -> None:
        """Tests with @pytest.mark.skipif(True, ...) are excluded from the output."""
        pytester.makepyfile(
            test_skipif="""
            import pytest

            @pytest.mark.skipif(True, reason="always skip")
            def test_always_skipped():
                pass

            @pytest.mark.skipif(False, reason="never skip")
            def test_never_skipped():
                pass
            """
        )

        pytester.inline_run()

        tests = self._read_discovered(output_file)
        assert len(tests) == 1
        assert tests[0]["name"] == "test_never_skipped"

    def test_skipif_with_version_check(self, pytester: Pytester, output_file: Path) -> None:
        """Tests with @pytest.mark.skipif(sys.version_info...) are handled correctly."""
        always_true = sys.version_info >= (2, 0)
        always_false = sys.version_info >= (99, 0)

        pytester.makepyfile(
            test_version="""
            import sys
            import pytest

            @pytest.mark.skipif(sys.version_info >= (2, 0), reason="skipped on all Pythons")
            def test_skipped_on_all():
                pass

            @pytest.mark.skipif(sys.version_info >= (99, 0), reason="only on Python 99+")
            def test_included_on_all():
                pass
            """
        )

        pytester.inline_run()

        tests = self._read_discovered(output_file)
        names = {t["name"] for t in tests}

        if always_true:
            assert "test_skipped_on_all" not in names
        if not always_false:
            assert "test_included_on_all" in names

    def test_skipif_string_condition_included(self, pytester: Pytester, output_file: Path) -> None:
        """Tests with string-form skipif conditions are conservatively included."""
        pytester.makepyfile(
            test_string_skip="""
            import pytest

            @pytest.mark.skipif("True", reason="string condition not evaluated")
            def test_with_string_condition():
                pass
            """
        )

        pytester.inline_run()

        tests = self._read_discovered(output_file)
        assert len(tests) == 1
        assert tests[0]["name"] == "test_with_string_condition"

    # ------------------------------------------------------------------
    # ITR unskippable marker
    # ------------------------------------------------------------------

    def _unskippable_by_name(self, output_file: Path) -> dict[str, bool]:
        return {e["name"]: e["unskippable"] for e in self._read_discovered(output_file)}

    def test_unskippable_marker_on_test_and_module(self, pytester: Pytester, output_file: Path) -> None:
        """A skipif(False) marker with the unskippable reason, on a test or a module, makes its tests unskippable."""
        pytester.makepyfile(
            test_decorated="""
            import pytest

            @pytest.mark.skipif(False, reason="datadog_itr_unskippable")
            def test_marked():
                pass

            def test_plain():
                pass
            """,
            test_module="""
            import pytest

            pytestmark = pytest.mark.skipif(False, reason="datadog_itr_unskippable")

            def test_in_module():
                pass
            """,
        )

        pytester.inline_run()

        assert self._unskippable_by_name(output_file) == {
            "test_marked": True,
            "test_plain": False,
            "test_in_module": True,
        }

    def test_unskippable_marker_added_by_conftest_hooks(self, pytester: Pytester, output_file: Path) -> None:
        """Markers that conftest hooks add during collection count, including after a hook wrapper's yield.

        A conftest that only names the reason does not make the tests under it unskippable.
        """
        pytester.makeconftest(
            """
            import pytest

            UNSKIPPABLE_REASON = "datadog_itr_unskippable"

            def pytest_collection_modifyitems(config, items):
                for item in items:
                    if item.get_closest_marker("subprocess"):
                        item.add_marker(pytest.mark.skipif(False, reason=UNSKIPPABLE_REASON))
            """
        )
        pytester.makeini(
            """
            [pytest]
            markers =
                subprocess: runs a subprocess
            """
        )
        pytester.makepyfile(
            test_hooks="""
            import pytest

            @pytest.mark.subprocess
            def test_by_hook():
                pass

            def test_plain():
                pass
            """
        )
        pytester.mkpydir("wrapped")
        pytester.path.joinpath("wrapped", "conftest.py").write_text(
            "import pytest\n"
            "\n"
            "@pytest.hookimpl(hookwrapper=True)\n"
            "def pytest_collection_modifyitems(config, items):\n"
            "    yield\n"
            "    for item in items:\n"
            "        if item.name == 'test_by_wrapper':\n"
            "            item.add_marker(pytest.mark.skipif(False, reason='datadog_itr_unskippable'))\n"
        )
        pytester.path.joinpath("wrapped", "test_wrapped.py").write_text("def test_by_wrapper(): pass\n")

        pytester.inline_run()

        assert self._unskippable_by_name(output_file) == {
            "test_by_hook": True,
            "test_plain": False,
            "test_by_wrapper": True,
        }

    def test_unskippable_requires_a_false_condition(self, pytester: Pytester, output_file: Path) -> None:
        """As when the test runs, only a False condition makes a test unskippable; the reason in a comment doesn't."""
        pytester.makepyfile(
            test_conditions="""
            import pytest

            @pytest.mark.skipif("sys.platform == 'none'", reason="datadog_itr_unskippable")
            def test_string_condition():
                pass

            @pytest.mark.skipif(0, reason="datadog_itr_unskippable")
            def test_zero_condition():
                pass

            def test_comment():  # datadog_itr_unskippable
                pass
            """
        )

        pytester.inline_run()

        assert self._unskippable_by_name(output_file) == {
            "test_string_condition": False,
            "test_zero_condition": False,
            "test_comment": False,
        }

    # ------------------------------------------------------------------
    # Collection summary
    # ------------------------------------------------------------------

    def _read_summary(self, output_file: Path) -> dict:
        return json.loads(output_file.with_name(output_file.name + ".collection.json").read_text(encoding="utf-8"))

    def test_summary_lists_collected_files_and_static_skips(self, pytester: Pytester, output_file: Path) -> None:
        """The summary names every file with a collected item, deselected or skipped ones included, and the
        statically skipped tests in the tests file's own records.
        """
        pytester.makepyfile(
            test_kept="""
            def test_kept():
                pass
            """,
            test_skipped="""
            import pytest

            @pytest.mark.skip
            def test_static():
                pass
            """,
            test_deselected="""
            def test_deselected():
                pass
            """,
        )

        result = pytester.inline_run("-k", "not test_deselected")

        assert result.ret == 0
        assert [t["name"] for t in self._read_discovered(output_file)] == ["test_kept"]
        summary = self._read_summary(output_file)
        assert summary["errors"] == []
        assert [Path(f).name for f in summary["collectedFiles"]] == [
            "test_deselected.py",
            "test_kept.py",
            "test_skipped.py",
        ]
        assert len(summary["staticSkips"]) == 1
        static_skip = summary["staticSkips"][0]
        assert static_skip["name"] == "test_static"
        assert static_skip["suite"] == "test_skipped.py"
        assert static_skip["suiteSourceFile"].endswith("test_skipped.py")
        assert static_skip["unskippable"] is False

    def test_summary_names_files_that_failed_to_collect(self, pytester: Pytester, output_file: Path) -> None:
        """The summary names each file that failed to collect with pytest's message, next to the tests that
        collected.
        """
        pytester.makepyfile(
            test_ok="""
            def test_good():
                pass
            """,
            test_broken="""
            import nonexistent_module_for_discovery_summary
            """,
        )

        result = pytester.inline_run()

        assert result.ret == 2
        assert [t["name"] for t in self._read_discovered(output_file)] == ["test_good"]
        summary = self._read_summary(output_file)
        assert len(summary["errors"]) == 1
        assert summary["errors"][0]["file"].endswith("test_broken.py")
        assert "nonexistent_module_for_discovery_summary" in summary["errors"][0]["message"]
        assert [Path(f).name for f in summary["collectedFiles"]] == ["test_ok.py"]

    def test_collection_failure_replaced_by_a_nested_conftest_wrapper_is_not_an_error(
        self, pytester: Pytester, output_file: Path
    ) -> None:
        """A failure that a nested conftest's hook wrapper turns into a skip is judged by the final report, as
        pytest does. A nested conftest is registered after discovery, so its wrapper runs around discovery's hooks.
        """
        nested = pytester.mkdir("nested")
        (nested / "conftest.py").write_text(
            "import pytest\n"
            "from _pytest.reports import CollectReport\n"
            "\n"
            "\n"
            "@pytest.hookimpl(hookwrapper=True)\n"
            "def pytest_make_collect_report(collector):\n"
            "    outcome = yield\n"
            "    report = outcome.get_result()\n"
            "    if report.failed and collector.nodeid.endswith('test_broken.py'):\n"
            "        path = collector.path if hasattr(collector, 'path') else collector.fspath\n"
            "        longrepr = (str(path), None, 'skipped')\n"
            "        outcome.force_result(CollectReport(report.nodeid, 'skipped', longrepr, []))\n"
        )
        (nested / "test_broken.py").write_text("import nonexistent_module_replaced_by_wrapper\n")
        pytester.makepyfile(test_ok="def test_good(): pass")

        result = pytester.inline_run()

        assert result.ret == 0
        assert [t["name"] for t in self._read_discovered(output_file)] == ["test_good"]
        assert self._read_summary(output_file)["errors"] == []

    def test_summary_names_the_failed_file_outside_the_rootdir(self, pytester: Pytester, output_file: Path) -> None:
        """A file collected outside the rootdir is named by its own path, not by its node ID joined to the
        rootdir.
        """
        pytester.mkdir("unit")
        pytester.mkdir("integration")
        (pytester.path / "integration" / "test_broken.py").write_text("import nonexistent_module_outside_rootdir\n")

        result = pytester.inline_run("--rootdir=unit", "integration")

        assert result.ret == 2
        summary = self._read_summary(output_file)
        assert len(summary["errors"]) == 1
        assert summary["errors"][0]["file"].endswith("integration/test_broken.py")

    def test_summary_write_failure_keeps_the_discovery_result(self, pytester: Pytester, output_file: Path) -> None:
        """When the summary can't be written, discovery still writes the tests and exits as it would without it."""
        pytester.makepyfile(test_ok="def test_good(): pass")
        output_file.with_name(output_file.name + ".collection.json").mkdir()

        result = pytester.inline_run()

        assert result.ret == 0
        assert [t["name"] for t in self._read_discovered(output_file)] == ["test_good"]

    def test_summary_lists_every_static_skip(self, pytester: Pytester, output_file: Path) -> None:
        """Static skips written one by one still make one valid summary."""
        pytester.makepyfile(
            test_skips="""
            import pytest

            @pytest.mark.skip
            @pytest.mark.parametrize("value", [1, 2, 3])
            def test_skipped(value):
                pass
            """
        )

        result = pytester.inline_run()

        assert result.ret == 0
        assert sorted(t["name"] for t in self._read_summary(output_file)["staticSkips"]) == [
            "test_skipped[1]",
            "test_skipped[2]",
            "test_skipped[3]",
        ]

    def test_summary_write_failure_leaves_no_partial_summary(
        self, pytester: Pytester, output_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write that fails partway leaves no summary file, rather than a truncated one."""

        def dumps_failing_on_the_skip(obj: t.Any) -> str:
            if isinstance(obj, dict) and obj.get("name") == "test_skipped":
                raise OSError("No space left on device")
            return json.dumps(obj)

        monkeypatch.setattr(_discovery, "json", SimpleNamespace(dumps=dumps_failing_on_the_skip))
        pytester.makepyfile(
            test_ok="""
            import pytest

            def test_good():
                pass

            @pytest.mark.skip
            def test_skipped():
                pass
            """
        )

        result = pytester.inline_run()

        assert result.ret == 0
        assert [t["name"] for t in self._read_discovered(output_file)] == ["test_good"]
        assert sorted(p.name for p in output_file.parent.glob(output_file.name + ".collection.json*")) == []

    def test_summary_write_failure_removes_the_previous_summary(
        self, pytester: Pytester, output_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When this run can't write its summary, a summary left by an earlier run is not kept next to the new
        tests file.
        """
        pytester.makepyfile(test_ok="def test_good(): pass")
        assert pytester.inline_run().ret == 0
        summary_path = output_file.with_name(output_file.name + ".collection.json")
        assert summary_path.exists()

        def dumps_failing_on_the_summary(obj: t.Any) -> str:
            if isinstance(obj, dict) and "collectedFiles" in obj:
                raise OSError("No space left on device")
            return json.dumps(obj)

        monkeypatch.setattr(_discovery, "json", SimpleNamespace(dumps=dumps_failing_on_the_summary))

        result = pytester.inline_run()

        assert result.ret == 0
        assert [t["name"] for t in self._read_discovered(output_file)] == ["test_good"]
        assert not summary_path.exists()

    def test_summary_does_not_use_another_writers_temporary_file(self, pytester: Pytester, output_file: Path) -> None:
        """Each run writes the summary through a temporary file of its own, so a file another run is writing is
        left alone.
        """
        other_writer = output_file.with_name(output_file.name + ".collection.json.tmp")
        other_writer.write_text("partial")
        pytester.makepyfile(test_ok="def test_good(): pass")

        result = pytester.inline_run()

        assert result.ret == 0
        assert self._read_summary(output_file)["collectedFiles"] == ["test_ok.py"]
        assert other_writer.read_text() == "partial"

    # ------------------------------------------------------------------
    # Interaction with --ddtrace
    # ------------------------------------------------------------------

    def test_discovery_mode_disables_ci_visibility(self, pytester: Pytester, output_file: Path) -> None:
        """When discovery mode is active, CI visibility is not initialised even if --ddtrace is passed."""
        pytester.makepyfile(test_ci="def test_one(): pass")

        # Should exit cleanly with no API key / agent configured
        result = pytester.inline_run("--ddtrace")
        assert result.ret == 0
        tests = self._read_discovered(output_file)
        assert len(tests) == 1
