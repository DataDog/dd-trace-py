import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

from ddtrace.internal.native._native import StartupConfigSchema


@pytest.fixture
def startup_registry(tmp_path):
    script = tmp_path / "scripts" / "supported_configurations.py"
    script.parent.mkdir()
    shutil.copyfile(Path(__file__).resolve().parents[2] / "scripts" / script.name, script)
    settings = tmp_path / "ddtrace" / "internal" / "settings"
    settings.mkdir(parents=True)
    (tmp_path / "ddtrace" / "_monkey.py").write_text(
        "PATCH_MODULES = {}\n_NOT_PATCHABLE_VIA_ENVVAR = ()\n", encoding="utf-8"
    )
    return script, settings


@pytest.mark.parametrize(
    "import_statement,constructor",
    [
        ("from ddtrace.internal.settings._startup import StartupConfig as Resolver", "Resolver"),
        ("from ddtrace.internal.settings import _startup as resolver", "resolver.StartupConfig"),
    ],
    ids=["direct-import", "qualified-import"],
)
@pytest.mark.parametrize("annotated", [False, True], ids=["plain", "annotated"])
@pytest.mark.parametrize("args", [(), ("--check",)], ids=["generate", "check"])
@pytest.mark.parametrize(
    "read,extra_binding,diagnostic",
    [
        ('startup.read("_missing")', {}, "Missing startup configuration bindings: _missing"),
        ('startup.read(property_name="_missing")', {}, "Missing startup configuration bindings: _missing"),
        (
            'property_name = "_missing"\nstartup.read(property_name=property_name)',
            {},
            "Startup configuration read requires a string literal",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "service", "type": "string", "default": None},
            "Startup configuration property service is bound more than once",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "object", "default": None},
            "Unsupported startup configuration type object for DD_ENV",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "map", "default": "", "internalInputType": "formatted"},
            "Unsupported startup configuration input type formatted for DD_ENV (map)",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "string", "default": "", "internalInputType": "raw"},
            "Unsupported startup configuration input type raw for DD_ENV (string)",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "decimal", "default": "NaN"},
            "Invalid startup configuration default for DD_ENV: NaN",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "string", "default": "stage-\udcff"},
            "Invalid startup configuration default for DD_ENV: expected UTF-8 text",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "int", "default": str(1 << 63)},
            "Invalid startup configuration default for DD_ENV: integer out of range",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "int", "default": str(-(1 << 63) - 1)},
            "Invalid startup configuration default for DD_ENV: integer out of range",
        ),
        (
            'startup.read("service")',
            {"internalPropertyName": "env", "type": "boolean", "default": "maybe"},
            "Invalid startup configuration default for DD_ENV: expected a boolean",
        ),
    ],
    ids=[
        "missing-positional",
        "missing-keyword",
        "dynamic-property",
        "duplicate-binding",
        "unsupported-type",
        "unknown-input-type",
        "raw-scalar",
        "nan",
        "invalid-unicode",
        "above-integer-range",
        "below-integer-range",
        "invalid-boolean",
    ],
)
def test_startup_registry_rejects_invalid_bindings(
    tmp_path, startup_registry, import_statement, constructor, annotated, args, read, extra_binding, diagnostic
):
    script, settings = startup_registry
    annotation = f": {constructor}" if annotated else ""
    (settings / "_config.py").write_text(
        f"{import_statement}\nstartup{annotation} = {constructor}()\n{read}\n",
        encoding="utf-8",
    )
    bindings = {"DD_SERVICE": [{"internalPropertyName": "service", "type": "string", "default": None}]}
    if extra_binding:
        bindings["DD_ENV"] = [extra_binding]
    (tmp_path / "supported-configurations.json").write_text(
        json.dumps({"version": "2", "supportedConfigurations": bindings}),
        encoding="utf-8",
    )
    generated = settings / "_supported_configurations.py"
    generated.write_text("# Original registry\n", encoding="utf-8")

    result = subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, check=False)

    assert result.returncode == 1
    assert diagnostic in result.stderr
    assert generated.read_text(encoding="utf-8") == "# Original registry\n"


@pytest.mark.parametrize(
    "kind,raw_default,expected",
    [
        ("string", "launch-🚀", "launch-🚀"),
        ("boolean", "1", True),
        ("int", "1_024", 1024),
        ("int", str((1 << 63) - 1), (1 << 63) - 1),
        ("int", str(-(1 << 63)), -(1 << 63)),
        ("decimal", "1_024.5", 1024.5),
        ("decimal", "Infinity", float("inf")),
        ("decimal", "-Infinity", float("-inf")),
    ],
    ids=[
        "unicode",
        "boolean",
        "integer-separator",
        "max-integer",
        "min-integer",
        "decimal-separator",
        "positive-infinity",
        "negative-infinity",
    ],
)
def test_startup_registry_preserves_typed_defaults(tmp_path, startup_registry, kind, raw_default, expected):
    script, settings = startup_registry
    (settings / "_config.py").write_text("", encoding="utf-8")
    bindings = {"DD_SERVICE": [{"internalPropertyName": "service", "type": kind, "default": raw_default}]}
    (tmp_path / "supported-configurations.json").write_text(
        json.dumps({"version": "2", "supportedConfigurations": bindings}),
        encoding="utf-8",
    )

    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    generated = runpy.run_path(str(settings / "_supported_configurations.py"))
    assert generated["STARTUP_CONFIGURATIONS"]["service"] == ("DD_SERVICE", kind, expected)
    schema = StartupConfigSchema(generated["STARTUP_CONFIG_MANIFEST"])
    resolved, _ = schema.resolve([], False)
    assert resolved["service"] == (expected, "default")
    assert type(resolved["service"][0]) is type(expected)
