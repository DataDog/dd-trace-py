"""Unit tests for setup.py's ExtensionHashes, which keys the compiled-extension cache."""

import ast
import contextlib
import hashlib
import io
from itertools import chain
from pathlib import Path
import sys
from types import SimpleNamespace


SETUP_PY = Path(__file__).resolve().parents[2] / "setup.py"


def _ext_hash_output(here: Path, ext: SimpleNamespace) -> str:
    tree = ast.parse(SETUP_PY.read_text())
    (cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ExtensionHashes"]
    namespace = {
        "build_ext": object,
        "CMakeExtension": type("CMakeExtension", (), {}),
        "RustExtension": type("RustExtension", (), {}),
        "chain": chain,
        "hashlib": hashlib,
        "Path": Path,
        "sys": sys,
        "HERE": here,
        "rust_features": [],
        "SHARED_DEPS": [],
    }
    exec(compile(ast.Module(body=[cls], type_ignores=[]), str(SETUP_PY), "exec"), namespace)  # noqa: S102
    cmd = namespace["ExtensionHashes"]()
    cmd.distribution = SimpleNamespace(ext_modules=[ext])
    cmd.get_ext_fullpath = lambda name: f"{name}.so"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cmd.run()
    return out.getvalue()


def test_included_header_change_invalidates_cython_extension_hash(tmp_path: Path) -> None:
    # The generated .c only #includes the header, so its bytes don't change with it.
    source = tmp_path / "ext.c"
    source.write_text('#include "gap.h"\n')
    header = tmp_path / "gap.h"
    header.write_text("#define GAP 1\n")
    ext = SimpleNamespace(name="ext", sources=[str(source)], depends=[str(header)])

    before = _ext_hash_output(tmp_path, ext)
    header.write_text("#define GAP 2\n")

    assert _ext_hash_output(tmp_path, ext) != before
