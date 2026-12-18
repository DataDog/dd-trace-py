from importlib import import_module
from types import ModuleType

import pytest

from ddtrace.internal.settings.symbol_db import SymbolDatabaseConfig
from ddtrace.internal.symbol_db import symbols


@pytest.mark.parametrize(
    ("module_name", "includes", "expected"),
    [
        ("_ddtrace_coverage", "", False),
        ("_ddtrace_coverage.coverage_lines", "", False),
        ("_ddtrace_coverage.coverage_lines", "_ddtrace_coverage.coverage_lines", True),
        ("_ddtrace_coverage.coverage_lines", "ddtrace-coverage", True),
    ],
)
def test_symbol_db_coverage_module_inclusion(monkeypatch, module_name, includes, expected):
    monkeypatch.setenv("DD_SYMBOL_DATABASE_INCLUDES", includes)
    monkeypatch.setattr(symbols, "symdb_config", SymbolDatabaseConfig())

    assert symbols.is_module_included(import_module(module_name)) is expected


@pytest.mark.parametrize("includes", ["", "example"])
def test_symbol_db_ignores_none_module_entries(monkeypatch, includes):
    monkeypatch.setenv("DD_SYMBOL_DATABASE_INCLUDES", includes)
    monkeypatch.setattr(symbols, "symdb_config", SymbolDatabaseConfig())

    # sys.modules may contain None to block a module from being imported.
    assert not symbols.is_module_included(None)


def test_symbol_db_keeps_application_modules_with_similar_names(monkeypatch, tmp_path):
    monkeypatch.setenv("DD_SYMBOL_DATABASE_INCLUDES", "")
    monkeypatch.setattr(symbols, "symdb_config", SymbolDatabaseConfig())
    path = tmp_path / "_ddtrace_coverage_app.py"
    path.write_text("value = 1\n")
    module = ModuleType(path.stem)
    module.__file__ = str(path)

    assert symbols.is_module_included(module)
