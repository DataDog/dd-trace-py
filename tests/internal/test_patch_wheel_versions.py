"""The dev-wheel version patcher keeps the baked static version in sync with METADATA.

CI dev wheels get their version rewritten after the build. Wheels built from this repo also
carry ddtrace/_static_version.py (baked by setup.py), which must be rewritten together with
METADATA or those wheels would report the unpatched build-time version at runtime.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import os
import pathlib
import subprocess
import sys
import zipfile


_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_PATCH_SCRIPT = _REPO_ROOT / ".gitlab" / "scripts" / "patch-wheel-versions.py"

_SOURCE_VERSION = "4.18.0rc1"
_PACKAGE_VERSION = _SOURCE_VERSION + "+local"
_PATCHED_VERSION = "4.18.0rc1.dev123+local.abcdef1"


def _sha256_b64(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _make_wheel(path: pathlib.Path) -> None:
    dist_info = f"ddtrace-{_SOURCE_VERSION}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: ddtrace\nVersion: {_SOURCE_VERSION}\n".encode()
    static_version = (
        '"""Baked at wheel build time by setup.py. Do not edit."""\n\n__version__ = "%s"\n' % _SOURCE_VERSION
    ).encode()
    init = b"# pkg\n"
    rows = []
    with zipfile.ZipFile(path, "w") as zf:
        for arc, data in [
            ("ddtrace/__init__.py", init),
            ("ddtrace/_static_version.py", static_version),
            (f"{dist_info}/METADATA", metadata),
        ]:
            zf.writestr(arc, data)
            rows.append([arc, _sha256_b64(data), str(len(data))])
        rows.append([f"{dist_info}/RECORD", "", ""])
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(rows)
        zf.writestr(f"{dist_info}/RECORD", buf.getvalue())


def test_patch_wheel_rewrites_baked_static_version(tmp_path):
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "out"
    src_dir.mkdir()
    dest_dir.mkdir()
    _make_wheel(src_dir / f"ddtrace-{_SOURCE_VERSION}-cp312-cp312-linux_x86_64.whl")

    env = dict(
        os.environ,
        CI_PIPELINE_ID="123",
        CI_COMMIT_SHA="abcdef1",
        PACKAGE_VERSION=_PACKAGE_VERSION,
    )
    subprocess.run([sys.executable, str(_PATCH_SCRIPT), str(src_dir), str(dest_dir)], env=env, check=True)

    patched = dest_dir / f"ddtrace-{_PATCHED_VERSION}-cp312-cp312-linux_x86_64.whl"
    assert patched.exists()
    with zipfile.ZipFile(patched) as zf:
        static_version = zf.read("ddtrace/_static_version.py").decode()
        assert f'__version__ = "{_PATCHED_VERSION}"' in static_version
        metadata = zf.read(f"ddtrace-{_PATCHED_VERSION}.dist-info/METADATA").decode()
        assert f"Version: {_PATCHED_VERSION}" in metadata
