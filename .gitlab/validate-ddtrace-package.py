#!/usr/bin/env python3
"""
Comprehensive ddtrace package validation script.

Validates that all expected wheels and sdist are present with correct versions.
Checks that each wheel's metadata matches its filename.

Expected artifacts:
  - 58 wheels: 6 Python versions (cp39-cp314) × 8 base platforms + 4 × win_arm64
    + 6 Linux/macOS cp315 platforms (Windows cp315 not required yet)
  - 1 sdist: source distribution

Usage:
    python3 validate-ddtrace-package.py [--mode MODE] [wheels_dir]

Environment:
    PACKAGE_VERSION: Version from pyproject.toml (set by "package version" job)
"""

from __future__ import annotations

import argparse
from email import message_from_bytes
from email.message import Message
import os
from pathlib import Path
import sys
from zipfile import ZipFile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.utils import parse_sdist_filename
from packaging.utils import parse_wheel_filename
from packaging.version import InvalidVersion
from packaging.version import Version


# Configuration
PYTHON_TAGS: list[str] = ["cp39", "cp310", "cp311", "cp312", "cp313", "cp314", "cp315"]
WIN_ARM64_PYTHON_TAGS = ["cp311", "cp312", "cp313", "cp314"]
MACOS_AMD64_PLATFORM = "macosx_14_0_x86_64"
MACOS_ARM64_PLATFORM = "macosx_14_0_arm64"
MACOS_SMOKE_TAGS = {
    MACOS_AMD64_PLATFORM: {"cp312"},
    MACOS_ARM64_PLATFORM: {"cp310", "cp312", "cp314"},
}

BASE_PLATFORMS = [
    MACOS_ARM64_PLATFORM,
    MACOS_AMD64_PLATFORM,
    "manylinux2014_aarch64.manylinux_2_17_aarch64",
    "manylinux2014_x86_64.manylinux_2_17_x86_64",
    "musllinux_1_2_aarch64",
    "musllinux_1_2_x86_64",
    "win32",
    "win_amd64",
]
SERVERLESS_PLATFORMS = [p for p in BASE_PLATFORMS if "linux" in p]

# cp315 Linux + macOS wheels are required (both matrices schedule 3.15).
# Windows 3.15 builds are not scheduled yet.
REQUIRED_PLATFORMS: dict[str, list[str]] = {
    "cp315": [p for p in BASE_PLATFORMS if "linux" in p or "macosx" in p],
}
OPTIONAL_WHEELS: set[tuple[str, str]] = set()


def required_platforms(py_tag: str, platforms: list[str]) -> list[str]:
    allowed: list[str] | None = REQUIRED_PLATFORMS.get(py_tag)
    if allowed is None:
        return platforms
    return [p for p in platforms if p in allowed]


def build_expected_set(version: str, args: argparse.Namespace) -> set[tuple[str, str, str, str]]:
    """Build set of expected (version, python_tag, platform, flavor) tuples."""
    expected: set[tuple[str, str, str, str]] = set()
    for py_tag in PYTHON_TAGS:
        if args.mode == "serverless":
            for platform in required_platforms(py_tag, SERVERLESS_PLATFORMS):
                expected.add((version, py_tag, platform, "_serverless"))
        else:
            for platform in required_platforms(py_tag, BASE_PLATFORMS):
                if (
                    args.mode == "macos-smoke"
                    and platform in MACOS_SMOKE_TAGS
                    and py_tag not in MACOS_SMOKE_TAGS[platform]
                ):
                    continue
                expected.add((version, py_tag, platform, ""))
            # Add win_arm64 for Python 3.11+
            if py_tag in WIN_ARM64_PYTHON_TAGS:
                expected.add((version, py_tag, "win_arm64", ""))

    return expected


def reconstruct_wheel_filename(version: str, python_tag: str, platform: str, flavor: str) -> str:
    """Reconstruct wheel filename from components."""
    package_name = f"ddtrace{flavor}"
    return f"{package_name}-{version}-{python_tag}-{python_tag}-{platform}.whl"


def validate_sdist(wheels_dir: str, package_version: str) -> tuple[bool, str, str | None]:
    """Validate sdist exists and has correct version.

    Returns:
        tuple: (success: bool, message: str, sdist_name: str or None)
    """
    sdists = list(Path(wheels_dir).glob("*.tar.gz"))

    if len(sdists) == 0:
        return False, "No sdist found", None

    if len(sdists) > 1:
        return False, f"Multiple sdists found: {[s.name for s in sdists]}", None

    sdist_path = sdists[0]

    # Parse sdist filename using packaging library
    try:
        name, version = parse_sdist_filename(sdist_path.name)
        if str(version) != package_version:
            return (
                False,
                f"SDist version {version} != {package_version}",
                sdist_path.name,
            )
        return True, "SDist version matches", sdist_path.name
    except Exception as e:
        return False, f"Failed to parse sdist filename: {e}", sdist_path.name


def read_wheel_metadata(wheel: ZipFile, name: str, version: Version) -> Message:
    metadata_paths = [
        path for path in wheel.namelist() if path.endswith(".dist-info/METADATA") and path.count("/") == 1
    ]
    if len(metadata_paths) != 1:
        raise ValueError(f"expected one top-level .dist-info/METADATA, found {len(metadata_paths)}")

    metadata = message_from_bytes(wheel.read(metadata_paths[0]))
    names = metadata.get_all("Name", [])
    if len(names) != 1 or canonicalize_name(names[0]) != name:
        raise ValueError(f"METADATA Name {names} does not match wheel filename {name}")
    versions = metadata.get_all("Version", [])
    if len(versions) != 1 or Version(versions[0]) != version:
        raise ValueError(f"METADATA Version {versions} does not match wheel filename {version}")
    return metadata


def check_native_dependency(wheel: ZipFile, metadata: Message, flavor: str) -> None:
    expected = "ddtrace-native-serverless" if flavor == "_serverless" else "ddtrace-native"
    requirements = [Requirement(value) for value in metadata.get_all("Requires-Dist", [])]
    native = [req for req in requirements if req.name in {"ddtrace-native", "ddtrace-native-serverless"}]
    if len(native) != 1 or native[0].name != expected or native[0].marker is not None:
        raise ValueError(f"expected an unconditional dependency on {expected}, found {native}")
    specs = list(native[0].specifier)
    if len(specs) != 1 or specs[0].operator != "==" or specs[0].version.endswith(".*"):
        raise ValueError(f"expected an exact pin for {expected}, found {native}")

    moved_extensions = (
        "ddtrace/internal/native/_native.",
        "ddtrace/internal/native/_threads.",
        "ddtrace/internal/native/_msgpack.",
        "ddtrace/internal/datadog/profiling/ddup/_ddup.",
        "ddtrace/internal/datadog/profiling/stack/_stack.",
        "ddtrace/internal/datadog/profiling/gc_pause/_gc_pause.",
        "ddtrace/profiling/collector/_memalloc.",
    )
    bundled = [
        path
        for path in wheel.namelist()
        if path.startswith("_ddtrace_native/")
        or (
            Path(path).suffix in {".so", ".dylib", ".pyd", ".dll"}
            and (path.startswith(moved_extensions) or Path(path).name.startswith(("libdd_wrapper", "_profiling_ffi")))
        )
    ]
    if bundled:
        raise ValueError(f"contains artifacts owned by {expected}: {bundled}")


def check_profiling_dependency(wheel: ZipFile, metadata: Message, flavor: str) -> None:
    requirements = [Requirement(value) for value in metadata.get_all("Requires-Dist", [])]
    profiling = [req for req in requirements if req.name == "datadog-profiling"]
    # datadog-profiling has no Windows wheels.
    if len(profiling) != 1 or str(profiling[0].marker) != 'sys_platform != "win32"':
        raise ValueError(f'expected a dependency on datadog-profiling for sys_platform != "win32", found {profiling}')
    # The extra pulls in the native package of the same flavor as the wheel's own native dependency.
    extra = "serverless" if flavor == "_serverless" else "native"
    if profiling[0].extras != {extra}:
        raise ValueError(f"expected datadog-profiling[{extra}], found {profiling}")
    specs = list(profiling[0].specifier)
    if len(specs) != 1 or specs[0].operator != "==" or specs[0].version.endswith(".*"):
        raise ValueError(f"expected an exact pin for datadog-profiling, found {profiling}")

    moved_extensions = (
        "ddtrace/profiling/_threading.",
        "ddtrace/profiling/collector/_exception.",
        "ddtrace/profiling/collector/_fast_sampling.",
        "ddtrace/profiling/collector/_lock.",
        "ddtrace/profiling/collector/_sampler.",
        "ddtrace/profiling/collector/_task.",
    )
    bundled = [
        path
        for path in wheel.namelist()
        if path.startswith("_datadog_profiling/")
        or (Path(path).suffix in {".so", ".dylib", ".pyd", ".dll"} and path.startswith(moved_extensions))
    ]
    if bundled:
        raise ValueError(f"contains artifacts owned by datadog-profiling: {bundled}")


def parse_actual_wheels(
    wheels_dir: str,
) -> tuple[set[tuple[str, str, str, str]], list[str], int]:
    """Validate and parse actual wheel files.

    Returns:
        tuple: (actual_set: set, errors: list[str], valid_count: int)
    """
    actual: set[tuple[str, str, str, str]] = set()
    errors: list[str] = []

    for wheel_file in sorted(Path(wheels_dir).glob("*.whl")):
        try:
            name, version, build, tags = parse_wheel_filename(wheel_file.name)
            # Extract python tag - all tags should have the same interpreter
            py_tag = next(iter(tags)).interpreter

            # Extract platform string directly from filename
            # Format: {name}-{version}-{python}-{abi}-{platform}.whl
            # We know: name=ddtrace, abi=python tag (e.g., cp310)
            # So platform is everything after: ddtrace-{version}-{python}-{python}-
            wheel_base = wheel_file.name.replace(".whl", "")
            marker = f"{name.replace('-', '_')}-{version}-{py_tag}-{py_tag}-"
            if marker in wheel_base:
                platform = wheel_base.split(marker)[1]
            else:
                raise ValueError(f"Cannot parse platform from {wheel_file.name} - searched for marker {marker}")

            flavor = name.replace("ddtrace", "").replace("-", "_")
            with ZipFile(wheel_file) as wheel:
                metadata = read_wheel_metadata(wheel, name, version)
                check_native_dependency(wheel, metadata, flavor)
                check_profiling_dependency(wheel, metadata, flavor)
            actual.add((str(version), py_tag, platform, flavor))
        except Exception as e:
            errors.append(f"{wheel_file.name}: {e}")

    return actual, errors, len(actual)


def identify_version_mismatches(
    actual_set: set[tuple[str, str, str, str]], package_version: str
) -> dict[str, tuple[str, str]]:
    """Identify wheels with wrong versions."""
    mismatches: dict[str, tuple[str, str]] = {}
    for version, py_tag, platform, flavor in actual_set:
        if version != package_version:
            key = reconstruct_wheel_filename(version, py_tag, platform, flavor)
            mismatches[key] = (package_version, version)
    return mismatches


def main(args: argparse.Namespace) -> None:
    wheels_dir = args.wheels_dir

    raw_package_version: str | None = os.environ.get("PACKAGE_VERSION")
    if not raw_package_version:
        print("[ERROR] PACKAGE_VERSION not set. Ensure 'package version' job ran.")
        sys.exit(1)

    # Filenames carry the PEP 440 canonical form of the version, so a local segment such as
    # +memory-leak-fix reaches us as +memory.leak.fix. Compare against that form, not the raw
    # pyproject.toml string.
    try:
        package_version: str = str(Version(raw_package_version))
    except InvalidVersion as exc:
        print(f"[ERROR] PACKAGE_VERSION is not a valid PEP 440 version: {raw_package_version} ({exc})")
        sys.exit(1)

    wheels_path = Path(wheels_dir)
    if not wheels_path.exists():
        print(f"[ERROR] Directory not found: {wheels_dir}")
        sys.exit(1)

    print("=" * 70)
    print("DDTrace Package Validation")
    print("=" * 70)
    print(f"Package version (from pyproject.toml): {raw_package_version}")
    print(f"Validating packages in: {wheels_dir}")
    print()

    errors: list[str] = []
    warnings: list[str] = []

    # Phase 1: Environment Check
    print("[Phase 1] Environment Check")
    print(f"✓ PACKAGE_VERSION is set: {raw_package_version}")
    if package_version != raw_package_version:
        print(f"✓ Canonical form used for comparisons: {package_version}")
    print()

    # Phase 2: SDist Validation
    sdist_ok = False
    if args.mode != "serverless":
        print("[Phase 2] SDist Validation")
        sdist_ok, sdist_msg, sdist_name = validate_sdist(wheels_dir, package_version)
        if not sdist_ok:
            print(f"✗ {sdist_msg}")
            errors.append(f"SDist validation: {sdist_msg}")
        else:
            print(f"✓ Found sdist: {sdist_name}")
            print(f"✓ {sdist_msg}")
        print()

    # Phase 3: Parse Actual Wheels
    print("[Phase 3] Parsing Actual Wheels")
    actual_set, parse_errors, valid_count = parse_actual_wheels(wheels_dir)
    for a in actual_set:
        print(a)

    if parse_errors:
        print(f"✗ Failed to validate {len(parse_errors)} wheel(s):")
        for error in parse_errors:
            print(f"  - {error}")
        errors.append(f"Invalid wheels: {len(parse_errors)}")

    print(f"Found {valid_count} valid wheels")
    print()

    # Phase 4: Build Expected Set
    print("[Phase 4] Building Expected Set")
    expected_set = build_expected_set(package_version, args)
    print(f"Expected {len(expected_set)} wheels (mode: {args.mode})")
    if args.mode == "macos-smoke":
        for platform, python_tags in MACOS_SMOKE_TAGS.items():
            print(f"  {platform} required for {', '.join(sorted(python_tags))}")
    print()

    # Phase 5: Set Comparison
    print("[Phase 5] Set Comparison")

    # Missing wheels
    missing_wheels = expected_set - actual_set
    if missing_wheels:
        print(f"✗ Missing {len(missing_wheels)} wheel(s):")
        for version, py_tag, platform, flavor in sorted(missing_wheels):
            filename = reconstruct_wheel_filename(version, py_tag, platform, flavor)
            print(f"  - {filename}")
        errors.append(f"Missing wheels: {len(missing_wheels)}")

    # Version mismatches (from actual wheels with different version)
    version_mismatches = identify_version_mismatches(actual_set, package_version)
    if version_mismatches:
        print(f"✗ Version mismatch in {len(version_mismatches)} wheel(s):")
        for filename, (expected, actual_ver) in sorted(version_mismatches.items()):
            print(f"  - {filename}")
            print(f"    Expected: {expected}, Actual: {actual_ver}")
        errors.append(f"Version mismatches: {len(version_mismatches)}")

    # Unexpected wheels
    unexpected_wheels = actual_set - expected_set
    # Filter out version mismatches (they're already reported)
    unexpected_non_version: list[tuple[str, str, str, str]] = [
        (v, p, pl, fl)
        for v, p, pl, fl in unexpected_wheels
        if reconstruct_wheel_filename(v, p, pl, fl) not in version_mismatches and (p, pl) not in OPTIONAL_WHEELS
    ]

    if unexpected_non_version:
        print(f"⚠ Unexpected {len(unexpected_non_version)} wheel(s) (warnings only):")
        for version, py_tag, platform, flavor in sorted(unexpected_non_version):
            filename = reconstruct_wheel_filename(version, py_tag, platform, flavor)
            print(f"  - {filename}")
        warnings.append(f"Unexpected wheels: {len(unexpected_non_version)}")

    # Only print this if no errors in this phase
    if not missing_wheels and not version_mismatches and not unexpected_non_version:
        print("✓ All wheels match expected set")

    print()

    # Phase 6: Report Results
    print("=" * 70)
    print("Validation Summary")
    print("=" * 70)

    if not errors:
        print("✓ SUCCESS - All validation checks passed!")
        print(f"  Total files: {len(actual_set) + (1 if sdist_ok else 0)}")
        print(f"  Wheels: {valid_count}")
        if sdist_ok:
            print("  SDist: 1")
        if warnings:
            print()
            print("Warnings:")
            for warning in warnings:
                print(f"  - {warning}")
        print()
        print("=" * 70)
        sys.exit(0)
    else:
        print(f"✗ FAILED - Found {len(errors)} error(s):")
        for i, error in enumerate(errors, 1):
            print(f"  {i}. {error}")

        if warnings:
            print()
            print("Warnings:")
            for warning in warnings:
                print(f"  - {warning}")

        print()
        print("=" * 70)
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="Validate DDTrace Package")
    parser.add_argument("--mode", choices=["main", "serverless", "macos-smoke"], default="main")
    parser.add_argument("wheels_dir", nargs="?", default="pywheels")
    args = parser.parse_args()
    main(args)
