"""Reproduce and verify the pinned upstream exporter copies."""

import argparse
import ast
import difflib
import hashlib
import json
from pathlib import Path
import subprocess  # nosec B404


ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / "upstream.manifest.json"
PREFIX = "ddtrace.internal.opentelemetry.exporters"
VENDOR_PREFIX = "ddtrace.vendor.otel_exporters"
VENDOR = ROOT.parents[2] / "vendor" / "otel_exporters"


def rewrite_imports(source: str) -> str:
    replacements: list[tuple[int, int, str]] = []
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "grpc" or module.endswith("_pb2_grpc"):
                target = PREFIX + "._adapters.grpc"
            elif module == "requests.exceptions":
                target = PREFIX + "._adapters.http"
            elif module.startswith("opentelemetry.exporter.otlp.proto.http"):
                target = module.replace("opentelemetry.exporter.otlp.proto.http", VENDOR_PREFIX + ".http", 1)
            elif module.startswith("opentelemetry.exporter.otlp.proto.grpc"):
                target = module.replace("opentelemetry.exporter.otlp.proto.grpc", VENDOR_PREFIX + ".grpc", 1)
            else:
                continue
            original = ast.get_source_segment(source, node)
            if original is None:
                raise ValueError("Import has no source location")
            replacement = original.replace("from " + module, "from " + target, 1)
            if module == "requests.exceptions":
                replacement = replacement.replace("import ConnectionError", "import TransportError as ConnectionError")
        elif isinstance(node, ast.Import) and len(node.names) == 1:
            name = node.names[0].name
            if name == "requests":
                replacement = f"from {PREFIX}._adapters import http as requests"
            elif name == "threading":
                replacement = "from ddtrace.internal._unpatched import _threading as threading"
            else:
                continue
        else:
            continue
        if node.end_lineno is None or node.end_col_offset is None:
            raise ValueError("Import has no end location")
        start = offsets[node.lineno - 1] + node.col_offset
        end = offsets[node.end_lineno - 1] + node.end_col_offset
        replacements.append((start, end, replacement))
    for start, end, replacement in sorted(replacements, reverse=True):
        source = source[:start] + replacement + source[end:]
    return source


class _WithoutImports(ast.NodeTransformer):
    def visit_Import(self, node: ast.Import) -> None:
        return None

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        return None


def non_import_ast(source: str) -> str:
    return ast.dump(_WithoutImports().visit(ast.parse(source)), include_attributes=False)


def audit_imports(source: str) -> None:
    for node in ast.walk(ast.parse(source)):
        names = (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else ([node.module or ""] if isinstance(node, ast.ImportFrom) else [])
        )
        for name in names:
            if name.split(".")[0] in ("requests", "grpc"):
                raise SystemExit(f"Unadapted transport dependency: {name}")
            if name.startswith("opentelemetry.exporter.") and not name.startswith(
                "opentelemetry.exporter.otlp.proto.common"
            ):
                raise SystemExit(f"Untracked exporter dependency: {name}")


def digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def read_git(source: Path, *arguments: str) -> bytes:
    command = ["git", "-C", str(source), *arguments]
    return subprocess.check_output(command)  # nosec B603: Git arguments are passed without a shell.


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Local upstream Git checkout")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_text())
    commit = read_git(args.source, "rev-parse", "HEAD").decode().strip()
    if commit != manifest["commit"]:
        raise SystemExit(f"Expected upstream commit {manifest['commit']}, found {commit}")
    patch: list[str] = []
    changed_lines = 0
    for item in manifest["files"]:
        original = read_git(args.source, "show", f"{commit}:{item['upstream_path']}")
        source = original.decode("utf-8")
        adapted_source = source
        for change in manifest.get("patches", []):
            if change["path"] == item["local_path"]:
                if adapted_source.count(change["before"]) != 1:
                    raise SystemExit(f"Patch no longer applies: {change['name']}")
                adapted_source = adapted_source.replace(change["before"], change["after"], 1)
        generated = rewrite_imports(adapted_source) if item["local_path"].endswith(".py") else source
        if item["local_path"].endswith(".py") and non_import_ast(adapted_source) != non_import_ast(generated):
            raise SystemExit(f"Non-import change in {item['local_path']}")
        if item["local_path"].endswith(".py"):
            audit_imports(generated)
        contents = generated.encode("utf-8")
        expected = {"upstream_sha256": digest(original), "local_sha256": digest(contents)}
        local = VENDOR / item["local_path"]
        diff = list(
            difflib.unified_diff(
                source.splitlines(True),
                generated.splitlines(True),
                fromfile="upstream/" + item["upstream_path"],
                tofile="ddtrace/vendor/otel_exporters/" + item["local_path"],
                n=0,
            )
        )
        changed_lines += sum(line.startswith(("+", "-")) and not line.startswith(("+++", "---")) for line in diff)
        patch.extend(diff)
        if args.check:
            if any(item.get(key) != value for key, value in expected.items()) or local.read_bytes() != contents:
                raise SystemExit(f"Vendored source or provenance drift: {item['local_path']}")
        else:
            item.update(expected)
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(contents)
    expected_files = {item["local_path"] for item in manifest["files"] if item["local_path"].endswith(".py")}
    actual_files = {str(path.relative_to(VENDOR)) for path in (VENDOR).rglob("*.py")}
    if actual_files - expected_files - {"__init__.py"}:
        raise SystemExit("Untracked Python files in the vendored package")
    patch_contents = "".join(patch)
    patch_path = ROOT / "upstream.delta.patch"
    if args.check:
        if patch_path.read_text() != patch_contents:
            raise SystemExit("The documented upstream delta is stale")
    else:
        MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n")
        patch_path.write_text(patch_contents)
    print(
        f"Verified {len(manifest['files'])} files at {manifest['version']}; "
        f"{changed_lines} changed diff lines; imports and manifest-listed patches only."
    )


if __name__ == "__main__":
    main()
