from pathlib import Path
import sys
from types import ModuleType

import pytest

from ddtrace.internal.packages import Distribution
from ddtrace.internal.settings.symbol_db import SymbolDatabaseConfig
from ddtrace.internal.symbol_db import symbols


@pytest.mark.parametrize(
    ("library_owned", "includes", "expected"),
    [
        (False, "", True),
        (True, "", False),
        (True, "example_module", True),
        (True, "example-distribution", True),
    ],
)
def test_module_selection_respects_library_ownership_and_explicit_includes(
    monkeypatch, tmp_path, library_owned, includes, expected
):
    monkeypatch.setenv("DD_SYMBOL_DATABASE_INCLUDES", includes)
    monkeypatch.setattr(symbols, "symdb_config", SymbolDatabaseConfig())
    path = tmp_path / "example_module.py"
    path.write_text("value = 1\n")
    module = ModuleType(path.stem)
    module.__file__ = str(path)
    monkeypatch.setattr(symbols, "is_library_code", lambda filename: library_owned and Path(filename) == path)
    monkeypatch.setattr(symbols.packages, "is_user_code", lambda _path: True)
    monkeypatch.setattr(
        symbols.packages, "filename_to_package", lambda _path: Distribution("example-distribution", "1.0")
    )

    assert symbols.is_module_included(module) is expected


def test_loaded_module_scan_skips_import_blocking_sentinels(monkeypatch):
    monkeypatch.setitem(sys.modules, "_symbol_db_test_blocked", None)
    loaded = ModuleType("_symbol_db_test_loaded")
    monkeypatch.setitem(sys.modules, loaded.__name__, loaded)
    seen = []

    def record_module(module):
        assert module is not None
        seen.append(module)
        return False

    monkeypatch.setattr(symbols, "is_module_included", record_module)
    # Exercise the scan without starting the uploader's background thread.
    uploader = symbols.SymbolDatabaseUploader.__new__(symbols.SymbolDatabaseUploader)
    uploader._seen_modules = set()
    uploader._processed_files_count = 0
    uploader._process_unseen_loaded_modules()

    assert loaded in seen
