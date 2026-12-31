#!/usr/bin/env scripts/uv-run-script
# -*- mode: python -*-
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "packaging>=23.1,<24",
# ]
# ///
"""Make sure that no dependency version has a dev or a local segment.

A version such as "0.4.1.dev12+g1234abc" identifies a development build. It is
not a release, and it is usually not on PyPI, so it must not be merged. The
script reads these tracked files:

- pyproject.toml: the build-system requires, the project dependencies, the
  optional dependencies and the dependency groups.
- requirements.csv and lib-injection/sources/requirements.csv.
- The lock files in .uv/ and tests/requirements_locks/.

It fails if a version in a specifier has a dev segment (".devN") or a local
segment ("+label").

Usage:

    scripts/check_dependency_versions.py
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
import csv
import io
from pathlib import Path
import subprocess  # nosec B404
import sys
from typing import Any

from packaging.requirements import InvalidRequirement
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion
from packaging.version import Version
import tomllib


ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = "pyproject.toml"
CSV_FILES = ("requirements.csv", "lib-injection/sources/requirements.csv")
LOCK_FILES = (".uv/*.txt", "tests/requirements_locks/*.txt")


def bad_segments(specifiers: SpecifierSet) -> list[str]:
    """Return the specifiers in specifiers whose version has a dev or a local segment.

    >>> bad_segments(SpecifierSet("==0.4.1.dev164462956+eager.step.gb2523641"))
    ['==0.4.1.dev164462956+eager.step.gb2523641']
    >>> bad_segments(SpecifierSet(">=1.0.dev0,<2"))
    ['>=1.0.dev0']
    >>> bad_segments(SpecifierSet("==2.0+cpu"))
    ['==2.0+cpu']
    >>> bad_segments(SpecifierSet(">=1,<2,!=1.5.*"))
    []
    >>> bad_segments(SpecifierSet("==1.0rc1"))
    []
    >>> bad_segments(SpecifierSet("~=0.6.1"))
    []
    """
    bad: list[str] = []
    for specifier in specifiers:
        try:
            version = Version(specifier.version.removesuffix(".*"))
        except InvalidVersion:
            continue
        if version.dev is not None or version.local is not None:
            bad.append(str(specifier))
    return sorted(bad)


def requirement_errors(requirement: str) -> list[str]:
    """Return an error for each specifier of a PEP 508 requirement with a dev or a local segment.

    >>> requirement_errors("ddtrace-native==0.4.1.dev1+g1234abc; python_version>='3.9'")
    ["ddtrace-native: '==0.4.1.dev1+g1234abc' has a dev or a local segment"]
    >>> requirement_errors("coverage[toml]==7.11.0")
    []
    >>> requirement_errors("not a requirement ===")
    ["cannot parse requirement 'not a requirement ==='"]
    """
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return [f"cannot parse requirement {requirement!r}"]
    return [f"{parsed.name}: {bad!r} has a dev or a local segment" for bad in bad_segments(parsed.specifier)]


def pyproject_requirements(doc: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield the section and the text of each requirement in a parsed pyproject.toml.

    >>> doc = tomllib.loads('''
    ... [build-system]
    ... requires = ["setuptools"]
    ... [project]
    ... version = "1.0.0.dev0"
    ... dependencies = ["a==1"]
    ... [project.optional-dependencies]
    ... x = ["b>=1,<2"]
    ... [dependency-groups]
    ... lint = ["c==2", {include-group = "other"}]
    ... ''')
    >>> for section, requirement in pyproject_requirements(doc):
    ...     print(section, requirement)
    build-system.requires setuptools
    project.dependencies a==1
    project.optional-dependencies.x b>=1,<2
    dependency-groups.lint c==2
    """
    sections: list[tuple[str, Iterable[Any]]] = [
        ("build-system.requires", doc.get("build-system", {}).get("requires", [])),
        ("project.dependencies", doc.get("project", {}).get("dependencies", [])),
    ]
    for name, requirements in doc.get("project", {}).get("optional-dependencies", {}).items():
        sections.append((f"project.optional-dependencies.{name}", requirements))
    for name, requirements in doc.get("dependency-groups", {}).items():
        sections.append((f"dependency-groups.{name}", requirements))
    for section, requirements in sections:
        for requirement in requirements:
            # Dependency groups can also hold {include-group = "..."} tables.
            if isinstance(requirement, str):
                yield section, requirement


def csv_errors(text: str) -> list[str]:
    """Return an error for each row of a requirements.csv file whose specifier has a dev or a local segment.

    >>> csv_errors('''Dependency,Version Specifier,Python Version
    ... envier,~=0.6.1,
    ... ddtrace-native,==0.4.1.dev1+g1234abc,
    ... bytecode,">=0.13.0,<1",python_version<'3.11'
    ... ''')
    ["line 3: ddtrace-native: '==0.4.1.dev1+g1234abc' has a dev or a local segment"]
    """
    errors: list[str] = []
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    for row in reader:
        if len(row) < 2:
            continue
        try:
            specifiers = SpecifierSet(row[1])
        except InvalidSpecifier:
            errors.append(f"line {reader.line_num}: {row[0]}: cannot parse specifier {row[1]!r}")
            continue
        errors.extend(
            f"line {reader.line_num}: {row[0]}: {bad!r} has a dev or a local segment"
            for bad in bad_segments(specifiers)
        )
    return errors


def lock_errors(text: str) -> list[str]:
    r"""Return an error for each requirement of a pip-compile lock file with a dev or a local segment.

    Comments, options such as "-e .", "--hash" continuation lines and local paths without a version are ignored.

    >>> for error in lock_errors('''# comment
    ... certifi==2026.10.19
    ... ddtrace-native==0.4.1.dev1+g1234abc \\
    ...     --hash=sha256:0000
    ... torch==2.5.0+cpu  # via -r x.in
    ... -e .
    ... tests/contrib/pyramid/pserve_app
    ... '''):
    ...     print(error)
    line 3: ddtrace-native: '==0.4.1.dev1+g1234abc' has a dev or a local segment
    line 5: torch: '==2.5.0+cpu' has a dev or a local segment
    """
    errors: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line[:1].isspace():
            continue
        line = line.split(" #", 1)[0].removesuffix("\\").strip()
        if not line or line.startswith(("#", "-")) or not any(operator in line for operator in "=<>~!"):
            continue
        errors.extend(f"line {number}: {error}" for error in requirement_errors(line))
    return errors


def tracked_files(*patterns: str) -> list[str]:
    """Return the tracked files that match one of the git pathspecs in patterns."""
    output = subprocess.run(  # nosec B603, B607
        ["git", "ls-files", "-z", "--", *patterns],
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return sorted(filter(None, output.split("\0")))


def main() -> int:
    errors: list[str] = []

    doc = tomllib.loads((ROOT / PYPROJECT).read_text(encoding="utf-8"))
    for section, requirement in pyproject_requirements(doc):
        errors.extend(f"{PYPROJECT}: {section}: {error}" for error in requirement_errors(requirement))

    csv_files = tracked_files(*CSV_FILES)
    for name in csv_files:
        errors.extend(f"{name}: {error}" for error in csv_errors((ROOT / name).read_text(encoding="utf-8")))

    lock_files = tracked_files(*LOCK_FILES)
    for name in lock_files:
        errors.extend(f"{name}: {error}" for error in lock_errors((ROOT / name).read_text(encoding="utf-8")))

    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        print(
            "\nDependency versions must be releases. Replace each dev or local version with a released version.",
            file=sys.stderr,
        )
        return 1
    print(
        f"OK: no dev or local dependency version in {PYPROJECT}, "
        f"{len(csv_files)} CSV files and {len(lock_files)} lock files"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
