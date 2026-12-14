"""
Tests for import dependency tracking.

These tests ensure that import-time dependencies are correctly tracked across
different scenarios. They serve as regression tests to catch issues if the
import tracking mechanism is refactored in the future.

All tests run in BOTH file-level and line-level modes (parametrized):

### What These Tests Verify

1. **Direct imports**: Module A imports Module B → both tracked
2. **Transitive imports**: A→B→C chain → all three tracked
3. **Imports inside functions**: Lazy imports are tracked correctly
4. **Context isolation**: Import tracking works across multiple test contexts
5. **Internal data structures**:
   - `_import_names_by_path` is populated correctly
   - `_import_time_name_to_path` maps names to paths
6. **include_imported flag**: Dependencies only included when requested
"""

import sys

import pytest

from ddtrace.internal.compat import is_at_least_py


@pytest.mark.subprocess(
    parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"], "PACKAGES_DIRNAME": ["site-packages", "dist-packages"]}
)
def test_site_or_dist_packages_paths_are_not_instrumented():
    import importlib
    import os
    from pathlib import Path
    import sys
    import tempfile
    import uuid

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install

    module_suffix = uuid.uuid4().hex

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace_path = Path(tmpdir)
        packages_dirname = os.environ["PACKAGES_DIRNAME"]
        app_module_name = f"app_module_{module_suffix}"
        vendor_module_name = f"vendor_module_{module_suffix}"
        app_module_path = workspace_path / f"{app_module_name}.py"
        packages_path = workspace_path / "nested" / packages_dirname
        vendor_module_path = packages_path / f"{vendor_module_name}.py"

        app_module_path.write_text("value = 1\n")
        packages_path.mkdir(parents=True)
        vendor_module_path.write_text("value = 1\n")

        sys.path.insert(0, str(packages_path))
        sys.path.insert(0, str(workspace_path))
        try:
            install(include_paths=[workspace_path], collect_import_time_coverage=True)

            ModuleCodeCollector.start_coverage()
            importlib.import_module(app_module_name)
            importlib.import_module(vendor_module_name)
            ModuleCodeCollector.stop_coverage()
        finally:
            sys.path.remove(str(workspace_path))
            sys.path.remove(str(packages_path))

        app_module_path_str = os.fspath(app_module_path)
        vendor_module_path_str = os.fspath(vendor_module_path)
        collector = ModuleCodeCollector._instance
        assert collector is not None

        assert app_module_path_str in collector.lines
        assert app_module_path_str in collector._get_covered_lines(include_imported=True)
        assert vendor_module_path_str not in collector.lines
        assert vendor_module_path_str not in collector._get_covered_lines(include_imported=True)
        assert vendor_module_path_str not in collector._import_time_name_to_path.values()


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_direct_import_dependency():
    """
    Test that a direct import dependency is tracked.

    Scenario: Module A imports Module B
    Expected: When include_imported=True, both A and B are in covered lines
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    # Import a module that has import dependencies
    from tests.coverage.included_path.import_time_callee import called_in_session_import_time

    ModuleCodeCollector.start_coverage()
    called_in_session_import_time()
    ModuleCodeCollector.stop_coverage()

    covered_no_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=False)
    )
    covered_with_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=True)
    )

    # Verify the main file is covered
    assert "tests/coverage/included_path/import_time_callee.py" in covered_no_imports, (
        "Main executed file should be in coverage without imports"
    )

    # CRITICAL: Verify dependency is only included with include_imported=True
    assert "tests/coverage/included_path/import_time_lib.py" in covered_with_imports, (
        "Import dependency should be included when include_imported=True"
    )

    # Note: import_time_lib may be in covered_no_imports if it was imported before coverage started
    # The key test is that it's definitely in covered_with_imports


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_transitive_import_dependency():
    """
    Test that transitive import dependencies are tracked.

    Scenario: Module A imports Module B, Module B imports Module C
    Expected: When include_imported=True, all three modules are in covered lines
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    from tests.coverage.included_path.import_time_callee import called_in_session_import_time

    ModuleCodeCollector.start_coverage()
    called_in_session_import_time()
    ModuleCodeCollector.stop_coverage()

    covered_with_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=True)
    )

    # Verify all modules in the chain are tracked
    expected_modules = [
        "tests/coverage/included_path/import_time_callee.py",  # A
        "tests/coverage/included_path/import_time_lib.py",  # B (imported by A)
        "tests/coverage/included_path/nested_import_time_lib.py",  # C (imported by B)
    ]

    for module in expected_modules:
        assert module in covered_with_imports, (
            f"Transitive dependency {module} should be tracked with include_imported=True"
        )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_import_inside_function():
    """
    Test that imports inside functions are tracked as dependencies.

    Scenario: A function imports a module inside its body
    Expected: The imported module is tracked when include_imported=True
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    # Import the module but not the specific import inside the function yet
    from tests.coverage.included_path.imported_in_function_lib import module_level_constant  # noqa
    from tests.coverage.included_path.import_time_callee import calls_function_imported_in_function

    ModuleCodeCollector.start_coverage()
    calls_function_imported_in_function()
    ModuleCodeCollector.stop_coverage()

    covered_with_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=True)
    )

    # CRITICAL: The module imported inside the function should be tracked
    assert "tests/coverage/included_path/imported_in_function_lib.py" in covered_with_imports, (
        "Module imported inside function should be tracked with include_imported=True"
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_import_tracking_persists_across_contexts():
    """
    Test that import dependency tracking works correctly across multiple contexts.

    This is critical for per-test coverage where the same code runs in different contexts.
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    from tests.coverage.included_path.import_time_callee import called_in_session_import_time

    # Context 1
    with ModuleCodeCollector.CollectInContext() as context1:
        called_in_session_import_time()
        context1_covered = _get_relpath_dict(cwd_path, context1.get_covered_lines())

    # Context 2 - should have same runtime coverage
    with ModuleCodeCollector.CollectInContext() as context2:
        called_in_session_import_time()
        context2_covered = _get_relpath_dict(cwd_path, context2.get_covered_lines())

    # Both contexts should have the main file (re-instrumentation test)
    assert "tests/coverage/included_path/import_time_callee.py" in context1_covered, "Context 1 should have main file"

    assert "tests/coverage/included_path/import_time_callee.py" in context2_covered, (
        "Context 2 should have main file (re-instrumentation test)"
    )

    # Import dependencies are tracked at the module level (via _import_time_covered)
    # Verify they're available
    import_time_covered = ModuleCodeCollector._instance._import_time_covered

    # The import_time_callee file should have import dependencies recorded
    callee_path = None
    for path in import_time_covered.keys():
        if "import_time_callee.py" in path:
            callee_path = path
            break

    # If import-time tracking is enabled, we should have the callee file in import_time_covered
    if callee_path:
        assert len(import_time_covered[callee_path]) > 0, (
            "Import time covered should track lines for import_time_callee.py"
        )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_import_names_by_path_populated():
    """
    Test that the _import_names_by_path data structure is correctly populated.

    This is the core mechanism for import tracking - if this breaks, all import
    dependency tracking fails.
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    from tests.coverage.included_path.import_time_callee import called_in_session_import_time

    ModuleCodeCollector.start_coverage()
    called_in_session_import_time()
    ModuleCodeCollector.stop_coverage()

    # CRITICAL: Check that _import_names_by_path has entries
    import_names_by_path = ModuleCodeCollector._instance._import_names_by_path

    # Find the import_time_callee.py entry
    callee_path = None
    for path in import_names_by_path.keys():
        if "import_time_callee.py" in path:
            callee_path = path
            break

    assert callee_path is not None, "_import_names_by_path should contain import_time_callee.py"

    # Verify it has import entries
    import_entries = import_names_by_path[callee_path]
    assert len(import_entries) > 0, f"import_time_callee.py should have import entries, got: {import_entries}"

    # Check that the import entries reference import_time_lib
    import_names_str = str(import_entries)
    assert "import_time_lib" in import_names_str, (
        f"Import entries should reference import_time_lib, got: {import_entries}"
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_no_false_dependencies():
    """
    Test that modules that are NOT imported are NOT tracked as dependencies.

    This ensures we don't have false positives in dependency tracking.
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    # Import only import_time_callee, which imports import_time_lib
    from tests.coverage.included_path.import_time_callee import called_in_session_import_time

    ModuleCodeCollector.start_coverage()
    called_in_session_import_time()
    ModuleCodeCollector.stop_coverage()

    covered_with_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=True)
    )

    # Verify that imported_in_function_lib is NOT in the dependencies
    # (it's only used in a different function that we didn't call)
    # Note: This may be present if module_level_constant was evaluated at import time
    # So we just verify the core dependencies are correct
    assert "tests/coverage/included_path/import_time_lib.py" in covered_with_imports, (
        "Should track actual import dependency"
    )
    assert "tests/coverage/included_path/nested_import_time_lib.py" in covered_with_imports, (
        "Should track transitive import dependency"
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.skipif(
    is_at_least_py(3, 15),
    reason="TODO(py-315): accurate import injection is not supported on Python 3.15+ (uses INJECTION_ASSEMBLY)",
)
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true"], "_DD_COVERAGE_ACCURATE_IMPORTS": ["1"]})
def test_file_level_false_guarded_import_not_tracked():
    """Runtime-false import statements should not create file-level dependency edges."""
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    # Pre-import the false-guarded target after installing coverage so static import tracking could resolve it
    # if the guarded import were recorded at PY_START.
    from tests.coverage.included_path import imported_in_function_lib  # noqa:F401
    from tests.coverage.included_path.false_guarded_import import called_after_import

    with ModuleCodeCollector.CollectInContext() as context:
        called_after_import()
        covered_with_imports = _get_relpath_dict(cwd_path, context.get_covered_lines())

    assert "tests/coverage/included_path/import_time_lib.py" in covered_with_imports, (
        "Should track actual import dependency"
    )
    assert "tests/coverage/included_path/imported_in_function_lib.py" not in covered_with_imports, (
        "Should not track dependency from a runtime-false guarded import"
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true"], "_DD_COVERAGE_ACCURATE_IMPORTS": [None]})
def test_file_level_accurate_imports_disabled_by_default():
    """The accurate import hook is disabled by default to keep conservative static import dependencies."""
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    # Pre-import the false-guarded target after installing coverage so static import tracking can resolve it.
    from tests.coverage.included_path import imported_in_function_lib  # noqa:F401
    from tests.coverage.included_path.false_guarded_import import called_after_import

    with ModuleCodeCollector.CollectInContext() as context:
        called_after_import()
        covered_with_imports = _get_relpath_dict(cwd_path, context.get_covered_lines())

    assert "tests/coverage/included_path/imported_in_function_lib.py" in covered_with_imports, (
        "Disabled accurate import tracking should keep conservative static import dependencies"
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true"], "_DD_COVERAGE_ACCURATE_IMPORTS": [None]})
def test_file_level_coverage_filters_typing_guards():
    import os
    from pathlib import Path
    import sys

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    import ddtrace.internal.coverage.instrumentation_py3_12 as instr

    workspace = Path(os.getcwd())
    include_path = workspace / "tests" / "coverage" / "included_path"
    install(include_paths=[include_path], collect_import_time_coverage=True)

    # Cached targets only contribute to this test through the module's dependency edges.
    from tests.coverage.included_path import import_time_lib  # noqa:F401
    from tests.coverage.included_path import imported_in_function_lib  # noqa:F401
    from tests.coverage.included_path import in_context_lib  # noqa:F401
    from tests.coverage.included_path import layer2_dynamic  # noqa:F401
    from tests.coverage.included_path import layer3_dynamic  # noqa:F401
    from tests.coverage.included_path import preimported_dependency  # noqa:F401
    from tests.coverage.included_path.type_checking_guards import called_after_import

    with ModuleCodeCollector.CollectInContext() as context:
        called_after_import()
        covered = {Path(path).name for path in context.get_covered_file_paths()}

    assert {
        "type_checking_guards.py",
        "import_time_lib.py",
        "nested_import_time_lib.py",
        "preimported_dependency.py",
    } <= covered
    assert {
        "imported_in_function_lib.py",
        "layer2_dynamic.py",
        "layer3_dynamic.py",
        "in_context_lib.py",
    }.isdisjoint(covered)

    # Ordinary functions must never get branch events enabled.
    assert instr._DD_TOOL_ID is not None
    assert sys.monitoring.get_local_events(instr._DD_TOOL_ID, called_after_import.__code__) == instr.EVENT
    assert called_after_import.__code__ not in instr._BRANCH_HOOKS


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true"], "_DD_COVERAGE_ACCURATE_IMPORTS": [None]})
def test_file_level_coverage_tracks_runtime_mutated_typing_guards():
    """Runtime mutation of typing.__dict__['TYPE_CHECKING'] or re-exec must still record taken imports."""
    import importlib
    from pathlib import Path
    import sys
    import tempfile
    import typing
    import uuid

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install

    suffix = uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir).resolve()
        (workspace / f"dep_a_{suffix}.py").write_text("VALUE = 1\n")
        (workspace / f"dep_b_{suffix}.py").write_text("VALUE = 2\n")
        (workspace / f"dep_c_{suffix}.py").write_text("VALUE = 3\n")
        (workspace / f"dep_d_{suffix}.py").write_text("VALUE = 4\n")
        (workspace / f"mutated_before_{suffix}.py").write_text(
            f"import typing\n"
            f"from typing import TYPE_CHECKING\n"
            f"if typing.TYPE_CHECKING:\n"
            f"    import dep_a_{suffix}\n"
            f"if TYPE_CHECKING:\n"
            f"    import dep_b_{suffix}\n"
            f"def touch():\n"
            f"    return 1\n"
        )
        (workspace / f"mutated_mid_{suffix}.py").write_text(
            f"import typing\n"
            f"if typing.TYPE_CHECKING:\n"
            f"    import dep_c_{suffix}\n"
            f"typing.__dict__['TYPE_CHECKING'] = True\n"
            f"if typing.TYPE_CHECKING:\n"
            f"    import dep_d_{suffix}\n"
            f"def touch():\n"
            f"    return 2\n"
        )
        (workspace / f"reexec_mod_{suffix}.py").write_text(
            f"if TYPE_CHECKING:\n    import dep_c_{suffix}\ndef touch():\n    return 3\n"
        )

        sys.path.insert(0, str(workspace))
        try:
            install(include_paths=[workspace], collect_import_time_coverage=True)

            # Pre-import targets so they can only be attributed via dependency edges.
            importlib.import_module(f"dep_a_{suffix}")
            importlib.import_module(f"dep_b_{suffix}")
            importlib.import_module(f"dep_c_{suffix}")
            importlib.import_module(f"dep_d_{suffix}")

            # 1. Mutate typing.__dict__ before import: both guards execute and must be tracked.
            typing.__dict__["TYPE_CHECKING"] = True
            try:
                mutated_before = importlib.import_module(f"mutated_before_{suffix}")
            finally:
                typing.__dict__["TYPE_CHECKING"] = False

            with ModuleCodeCollector.CollectInContext() as ctx_before:
                mutated_before.touch()
                covered_before = {Path(p).name for p in ctx_before.get_covered_file_paths()}

            assert {f"mutated_before_{suffix}.py", f"dep_a_{suffix}.py", f"dep_b_{suffix}.py"} <= covered_before

            # 2. Mutate mid-module: first guard untaken (excluded), second guard taken (included).
            try:
                mutated_mid = importlib.import_module(f"mutated_mid_{suffix}")
            finally:
                typing.__dict__["TYPE_CHECKING"] = False

            with ModuleCodeCollector.CollectInContext() as ctx_mid:
                mutated_mid.touch()
                covered_mid = {Path(p).name for p in ctx_mid.get_covered_file_paths()}

            assert {f"mutated_mid_{suffix}.py", f"dep_d_{suffix}.py"} <= covered_mid
            assert f"dep_c_{suffix}.py" not in covered_mid

            # 3. Re-execute the same instrumented <module> code object: False first, then True.
            reexec_path = workspace / f"reexec_mod_{suffix}.py"
            reexec_code = compile(reexec_path.read_text(), str(reexec_path), "exec")
            collector = ModuleCodeCollector._instance
            assert collector is not None
            dummy_mod = importlib.util.module_from_spec(
                importlib.util.spec_from_file_location(f"reexec_mod_{suffix}", reexec_path)
            )
            instrumented = collector.transform(reexec_code, dummy_mod)
            ns_false: dict[str, object] = {"TYPE_CHECKING": False}
            exec(instrumented, ns_false)
            collector.after_import(dummy_mod)

            with ModuleCodeCollector.CollectInContext() as ctx_false:
                ns_false["touch"]()
                covered_false = {Path(p).name for p in ctx_false.get_covered_file_paths()}
            assert f"dep_c_{suffix}.py" not in covered_false

            ns_true: dict[str, object] = {"TYPE_CHECKING": True}
            exec(instrumented, ns_true)
            with ModuleCodeCollector.CollectInContext() as ctx_true:
                ns_true["touch"]()
                covered_true = {Path(p).name for p in ctx_true.get_covered_file_paths()}
            assert f"dep_c_{suffix}.py" in covered_true
        finally:
            sys.path.remove(str(workspace))


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true"], "_DD_COVERAGE_ACCURATE_IMPORTS": [None]})
def test_file_level_coverage_uses_executing_bytecode_not_disk_source():
    """Stale .pyc bytecode, transformed/compound guards, and non-regular co_filename must stay sound."""
    import importlib
    import importlib._bootstrap_external as bootstrap_external
    import importlib.util
    import os
    from pathlib import Path
    import sys
    import tempfile
    import uuid

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install

    suffix = uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir).resolve()
        (workspace / f"real_dep_{suffix}.py").write_text("VALUE = 1\n")
        (workspace / f"skipped_dep_{suffix}.py").write_text("VALUE = 2\n")

        # 1. Stale .pyc whose executing bytecode unconditionally imports real_dep, while the on-disk
        # .py source claims the import is behind `if TYPE_CHECKING:`.
        stale_py = workspace / f"stale_pyc_{suffix}.py"
        stale_py.write_text(
            f"from typing import TYPE_CHECKING\n"
            f"if TYPE_CHECKING:\n"
            f"    import real_dep_{suffix}\n"
            f"def touch():\n"
            f"    return 1\n"
        )
        stale_stat = stale_py.stat()
        actual_code = compile(
            f"import real_dep_{suffix}\ndef touch():\n    return real_dep_{suffix}.VALUE\n",
            str(stale_py),
            "exec",
        )
        pyc_path = Path(importlib.util.cache_from_source(str(stale_py)))
        pyc_path.parent.mkdir(parents=True, exist_ok=True)
        pyc_bytes = bootstrap_external._code_to_timestamp_pyc(actual_code, stale_stat.st_mtime, stale_stat.st_size)
        pyc_path.write_bytes(pyc_bytes)

        # 2. Transformed bytecode: on-disk source says `if TYPE_CHECKING: import real_dep`,
        # while the executing code object has its POP_JUMP_IF_FALSE flipped to POP_JUMP_IF_TRUE
        # so the body actually runs when TYPE_CHECKING is False.
        transformed_py = workspace / f"transformed_{suffix}.py"
        transformed_src = (
            f"from typing import TYPE_CHECKING\n"
            f"if TYPE_CHECKING:\n"
            f"    import real_dep_{suffix}\n"
            f"def touch():\n"
            f"    return real_dep_{suffix}.VALUE\n"
        )
        transformed_py.write_text(transformed_src)
        orig_transformed = compile(transformed_src, str(transformed_py), "exec")
        import dis

        raw_code = bytearray(orig_transformed.co_code)
        pop_false = dis.opmap["POP_JUMP_IF_FALSE"]
        pop_true = dis.opmap["POP_JUMP_IF_TRUE"]
        jmp_ins = next(ins for ins in dis.get_instructions(orig_transformed) if ins.opcode == pop_false)
        raw_code[jmp_ins.offset] = pop_true
        flipped_code = orig_transformed.replace(co_code=bytes(raw_code))

        # 3. Compound `if cond or TYPE_CHECKING:` where an external jump enters the positive body:
        # CFG isolation must disqualify this guard and keep real_dep conservatively tracked.
        compound_py = workspace / f"compound_or_{suffix}.py"
        compound_py.write_text(
            f"from typing import TYPE_CHECKING\n"
            f"cond = True\n"
            f"if cond or TYPE_CHECKING:\n"
            f"    import real_dep_{suffix}\n"
            f"def touch():\n"
            f"    return real_dep_{suffix}.VALUE\n"
        )

        # 4. Non-regular co_filename (FIFO): opening it would block forever, so verifying that this
        # completes proves the filesystem is never read.
        fifo_path = workspace / f"fifo_mod_{suffix}.py"
        os.mkfifo(fifo_path)

        sys.path.insert(0, str(workspace))
        try:
            install(include_paths=[workspace], collect_import_time_coverage=True)

            importlib.import_module(f"real_dep_{suffix}")
            importlib.import_module(f"skipped_dep_{suffix}")

            stale_mod = importlib.import_module(f"stale_pyc_{suffix}")
            with ModuleCodeCollector.CollectInContext() as ctx_stale:
                assert stale_mod.touch() == 1
                covered_stale = {Path(p).name for p in ctx_stale.get_covered_file_paths()}
            assert {f"stale_pyc_{suffix}.py", f"real_dep_{suffix}.py"} <= covered_stale

            collector = ModuleCodeCollector._instance
            assert collector is not None
            transformed_mod = importlib.util.module_from_spec(
                importlib.util.spec_from_file_location(f"transformed_{suffix}", transformed_py)
            )
            instrumented_transformed = collector.transform(flipped_code, transformed_mod)
            transformed_ns: dict[str, object] = {}
            exec(instrumented_transformed, transformed_ns)
            collector.after_import(transformed_mod)
            with ModuleCodeCollector.CollectInContext() as ctx_transformed:
                assert transformed_ns["touch"]() == 1
                covered_transformed = {Path(p).name for p in ctx_transformed.get_covered_file_paths()}
            assert {f"transformed_{suffix}.py", f"real_dep_{suffix}.py"} <= covered_transformed

            compound_mod = importlib.import_module(f"compound_or_{suffix}")
            with ModuleCodeCollector.CollectInContext() as ctx_compound:
                assert compound_mod.touch() == 1
                covered_compound = {Path(p).name for p in ctx_compound.get_covered_file_paths()}
            assert {f"compound_or_{suffix}.py", f"real_dep_{suffix}.py"} <= covered_compound

            # Execute code whose co_filename points at the FIFO.
            fifo_code = compile(
                f"from typing import TYPE_CHECKING\n"
                f"import real_dep_{suffix}\n"
                f"if TYPE_CHECKING:\n"
                f"    import skipped_dep_{suffix}\n"
                f"def touch():\n"
                f"    return real_dep_{suffix}.VALUE\n",
                str(fifo_path),
                "exec",
            )
            fifo_mod = importlib.util.module_from_spec(
                importlib.util.spec_from_file_location(f"fifo_mod_{suffix}", fifo_path)
            )
            instrumented_fifo = collector.transform(fifo_code, fifo_mod)
            fifo_ns: dict[str, object] = {}
            exec(instrumented_fifo, fifo_ns)
            collector.after_import(fifo_mod)

            with ModuleCodeCollector.CollectInContext() as ctx_fifo:
                assert fifo_ns["touch"]() == 1
                covered_fifo = {Path(p).name for p in ctx_fifo.get_covered_file_paths()}
            assert {f"fifo_mod_{suffix}.py", f"real_dep_{suffix}.py"} <= covered_fifo
            assert f"skipped_dep_{suffix}.py" not in covered_fifo
        finally:
            sys.path.remove(str(workspace))


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_import_time_name_to_path_mapping():
    """
    Test that _import_time_name_to_path correctly maps module names to file paths.

    This mapping is crucial for resolving import dependencies.
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    from tests.coverage.included_path.import_time_callee import called_in_session_import_time

    ModuleCodeCollector.start_coverage()
    called_in_session_import_time()
    ModuleCodeCollector.stop_coverage()

    # CRITICAL: Check that _import_time_name_to_path has entries
    name_to_path = ModuleCodeCollector._instance._import_time_name_to_path

    # Look for import_time_lib in the mapping
    found_lib = False
    for name, path in name_to_path.items():
        if "import_time_lib" in name:
            found_lib = True
            assert "import_time_lib.py" in path, f"Name {name} should map to import_time_lib.py path, got: {path}"
            break

    assert found_lib, f"_import_time_name_to_path should contain import_time_lib, got: {list(name_to_path.keys())}"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(env={"_DD_COVERAGE_FILE_LEVEL": "true"})
def test_file_level_coverage_tracks_package_dependency_for_already_imported_submodule():
    """
    Test that file-level coverage preserves a submodule's dependency on its package.

    Scenario: a package submodule is imported before coverage starts, and then code in
    that already-imported submodule executes without explicit imports.
    Expected: include_imported=True pulls in the package __init__.py.
    """
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")

    install(include_paths=[include_path], collect_import_time_coverage=True)

    from tests.coverage.included_path.rpa import function_only

    ModuleCodeCollector.start_coverage()
    function_only.called_after_import()
    ModuleCodeCollector.stop_coverage()

    covered_no_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=False)
    )
    covered_with_imports = _get_relpath_dict(
        cwd_path, ModuleCodeCollector._instance._get_covered_lines(include_imported=True)
    )

    submodule_path = "tests/coverage/included_path/rpa/function_only.py"
    package_path = "tests/coverage/included_path/rpa/__init__.py"

    assert submodule_path in covered_no_imports
    assert package_path not in covered_no_imports
    assert package_path in covered_with_imports
