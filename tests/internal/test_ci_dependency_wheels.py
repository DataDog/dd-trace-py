"""Dependency wheels must reach downstream builds that cannot read private indexes."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import quote

import pytest


_SCRIPT = Path(__file__).resolve().parents[2] / ".gitlab/scripts/download-dev-dependency-wheels.sh"
_PRIVATE_INDEX = (
    "https://depot-read-api-python.us1.ddbuild.io/datadog/pypi-private-prereleases/@current/simple/ddtrace-native/"
)
_INDEX = "https://wheels.example/commit/index.html"
_NATIVE = "ddtrace_native-0.4.2-cp312-cp312-manylinux2014_x86_64.whl"
_INTERNAL = "ddtrace_internal-0.7.0-py3-none-any.whl"


@pytest.fixture
def stage(tmp_path):
    repo = tmp_path / "repo"
    script = repo / ".gitlab/scripts" / _SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(_SCRIPT, script)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "url = args[-1]\n"
        "root = pathlib.Path(os.environ['WHEEL_FIXTURES'])\n"
        "with (root / 'requests').open('a') as log: log.write(url + '\\n')\n"
        "responses = json.loads((root / 'responses.json').read_text())\n"
        "if url not in responses: sys.exit('unexpected request: ' + url)\n"
        "data = responses[url].encode()\n"
        "if '-o' in args: pathlib.Path(args[args.index('-o') + 1]).write_bytes(data)\n"
        "else: sys.stdout.buffer.write(data)\n"
    )
    curl.chmod(0o755)

    def run(requirements, responses, **overrides):
        (repo / "requirements.csv").write_text(requirements)
        (tmp_path / "responses.json").write_text(json.dumps(responses))
        env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", WHEEL_FIXTURES=str(tmp_path))
        env.pop("PIP_FIND_LINKS", None)
        env.pop("UV_FIND_LINKS", None)
        env.update(overrides)
        output = tmp_path / "wheels"
        result = subprocess.run(
            ["bash", str(script), str(output), "manylinux2014_x86_64"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        requests = tmp_path / "requests"
        return (
            result,
            {p.name: p.read_text() for p in output.iterdir()},
            requests.read_text() if requests.exists() else "",
        )

    return run


@pytest.mark.parametrize("variable", ["PIP_FIND_LINKS", "UV_FIND_LINKS"])
def test_stages_only_pinned_platform_and_universal_wheels(stage, variable):
    names = [
        _NATIVE,
        _INTERNAL,
        "ddtrace_native-0.4.1-cp312-cp312-manylinux2014_x86_64.whl",
        "ddtrace_native-0.4.2-cp312-cp312-manylinux2014_aarch64.whl",
        "unrelated-1.0-py3-none-any.whl",
    ]
    index = "\n".join(f'<a href="{name}">{name}</a><br>' for name in names)
    result, wheels, requests = stage(
        "ddtrace-native,==0.4.2,\nddtrace-internal,==0.7.0,\nreleased-dependency,==1.0,\n",
        {
            _INDEX: index,
            f"https://wheels.example/commit/{_NATIVE}": "native",
            f"https://wheels.example/commit/{_INTERNAL}": "internal",
        },
        **{variable: _INDEX},
    )
    assert result.returncode == 0, result.stderr
    assert wheels == {_NATIVE: "native", _INTERNAL: "internal"}
    assert "depot-read-api" not in requests


@pytest.mark.parametrize("valid_hash", [True, False])
def test_private_dev_fallback_preserves_checksum_validation(stage, valid_hash):
    version = "0.4.2.dev0+provider"
    name = f"ddtrace_native-{version}-cp312-cp312-manylinux2014_x86_64.whl"
    url = f"https://storage.example/{quote(name)}"
    digest = hashlib.sha256(b"native").hexdigest() if valid_hash else "0" * 64
    result, wheels, _ = stage(
        f"ddtrace-native,=={version},\n",
        {_PRIVATE_INDEX: f'<a href="{url}#sha256={digest}">{name}</a>', url: "native"},
    )
    if valid_hash:
        assert result.returncode == 0, result.stderr
        assert wheels == {name: "native"}
    else:
        assert result.returncode != 0
        assert "checksum" in result.stderr.lower()


def test_missing_development_wheel_fails(stage):
    result, wheels, _ = stage("ddtrace-native,==0.4.2.dev0+missing,\n", {_PRIVATE_INDEX: "<html></html>"})
    assert result.returncode != 0
    assert "no manylinux2014_x86_64 or pure Python wheel" in result.stderr
    assert wheels == {}


def test_release_pins_without_overrides_need_no_download(stage):
    result, wheels, requests = stage("ddtrace-native,==0.4.2,\n", {})
    assert result.returncode == 0, result.stderr
    assert wheels == {}
    assert not requests


@pytest.mark.parametrize("combined", [False, True])
def test_generated_installer_resolves_dependencies_from_the_wheel_index(tmp_path, combined):
    script_dir = _SCRIPT.parent
    env = dict(os.environ, PACKAGE_VERSION="4.0.0")
    installer = tmp_path / "layer.install.sh"
    if combined:
        subprocess.run(
            [
                "bash",
                str(script_dir / "generate-s3-helper-scripts.sh"),
                _INDEX.rsplit("/", 1)[0],
                "layer",
                "index.html",
            ],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
        )
    else:
        generated = subprocess.run(
            ["bash", str(script_dir / "generate-install-script.sh"), _INDEX.rsplit("/", 1)[0], "index.html"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        installer.write_text(generated.stdout)

    python = tmp_path / "python3"
    python.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['PIP_CALLS'], 'a') as log: log.write(json.dumps(args) + '\\n')\n"
        "if args[2] == 'download':\n"
        "    (pathlib.Path(args[args.index('-d') + 1]) / 'ddtrace-4.0.0-py3-none-any.whl').touch()\n"
    )
    python.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    env.update(PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}", PIP_CALLS=str(calls))
    subprocess.run(["bash", str(installer)], env=env, check=True, capture_output=True)
    download, install = [json.loads(line) for line in calls.read_text().splitlines()]
    assert download[:3] == ["-m", "pip", "download"]
    assert "ddtrace==4.0.0" in download
    assert install[:3] == ["-m", "pip", "install"]
    assert "--no-deps" not in install
    assert "--no-index" not in install
    assert install[-1].endswith("/ddtrace-4.0.0-py3-none-any.whl")
    for command in (download, install):
        assert command[command.index("--find-links") + 1] == _INDEX
