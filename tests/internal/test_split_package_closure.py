"""The vendored split packages (final-state e2e) never import ddtrace, statically or lazily."""

import ast
from importlib.util import find_spec
from pathlib import Path

import pytest


SPLIT_PACKAGES = ("_ddtrace_internal", "_ddtrace_coverage", "_ddtrace_testing", "_ddtrace_native")


def _ddtrace_imports(path: Path) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        names: list[str] = []
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        found.extend(f"{path}:{node.lineno}: {n}" for n in names if n == "ddtrace" or n.startswith("ddtrace."))
    return found


@pytest.mark.parametrize("package", SPLIT_PACKAGES)
def test_split_package_does_not_import_ddtrace(package: str) -> None:
    spec = find_spec(package)
    assert spec is not None and spec.submodule_search_locations
    offenders: list[str] = []
    for root in spec.submodule_search_locations:
        for path in sorted(Path(root).rglob("*.py")):
            offenders.extend(_ddtrace_imports(path))
    assert not offenders, offenders
