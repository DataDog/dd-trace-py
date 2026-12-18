#!/usr/bin/env python3
"""Fail if the repository contains PEP 484 type comments.

Use inline annotations::

    def f(x: int) -> str:
        y: list[str] = []

# type: ignore comments are allowed. Vendored code is not checked.

Usage:

    python scripts/check_type_comments.py [PATH ...]

With no paths, check every tracked or untracked (not ignored) file.
"""

from __future__ import annotations

import argparse
from io import StringIO
from pathlib import Path
import re
import subprocess  # nosec: B404
import sys
import tokenize


_PYTHON_SUFFIXES: tuple[str, ...] = (".py", ".pyi")
_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "ddtrace/vendor/",
    "ddtrace/appsec/_iast/_taint_tracking/_vendor/",
)
_TYPE_COMMENT_RE: re.Pattern[str] = re.compile(r"#\s*type:\s*(?P<annotation>.*)$")


def _is_type_comment(comment: str) -> bool:
    """Return True for a non-ignore type comment.

    >>> _is_type_comment("# type: int")
    True
    >>> _is_type_comment("# type: (int) -> None")
    True
    >>> _is_type_comment("# type: ignore[attr-defined]")
    False
    >>> _is_type_comment("# type: ignore")
    False
    >>> _is_type_comment("# unrelated comment")
    False
    """
    match: re.Match[str] | None = _TYPE_COMMENT_RE.fullmatch(comment)
    if match is None:
        return False
    annotation: str = match.group("annotation").strip()
    return not re.match(r"ignore(?:\[[^\]]*])?(?:\s|$)", annotation)


def _is_excluded(path: str) -> bool:
    """Return True for vendored paths.

    >>> _is_excluded("ddtrace/vendor/dogstatsd/base.py")
    True
    >>> _is_excluded("ddtrace/appsec/_iast/_taint_tracking/_vendor/pybind11/setup_helpers.py")
    True
    >>> _is_excluded("ddtrace/internal/utils/fnv.py")
    False
    """
    return Path(path).as_posix().startswith(_EXCLUDED_PREFIXES)


def _repository_files() -> list[str]:
    result: subprocess.CompletedProcess[str] = subprocess.run(  # nosec: B603, B607
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.splitlines()


def _is_python_file(path: str) -> bool:
    if path.endswith(_PYTHON_SUFFIXES):
        return True
    file_path: Path = Path(path)
    if not file_path.is_file():
        return False
    try:
        with tokenize.open(file_path) as file:
            header_lines: list[str] = [file.readline() for _ in range(5)]
    except (LookupError, OSError, SyntaxError, UnicodeDecodeError):
        return False
    first_line: str = header_lines[0]
    return first_line.startswith("#!") and (
        "python" in first_line or any("mode: python" in line for line in header_lines)
    )


def _type_comments(source: str) -> list[tuple[int, str]]:
    r"""Return the line number and text of each type comment in source.

    When the tokenizer cannot process the source, fall back to matching each
    line so newer Python syntax is still covered.

    >>> _type_comments("x = []  # type: list[int]\ny = 1  # type: ignore\n")
    [(1, 'x = []  # type: list[int]')]
    >>> _type_comments('s = "# type: int"\n')
    []
    """
    lines: list[str] = source.splitlines()
    try:
        comment_lines: set[int] = {
            token.start[0]
            for token in tokenize.generate_tokens(StringIO(source).readline)
            if token.type == tokenize.COMMENT and _is_type_comment(token.string)
        }
    except (IndentationError, tokenize.TokenError):
        comment_lines = set()
        for line_number, line in enumerate(lines, start=1):
            match: re.Match[str] | None = _TYPE_COMMENT_RE.search(line)
            if match is not None and _is_type_comment(match.group(0)):
                comment_lines.add(line_number)
    return [(line_number, lines[line_number - 1]) for line_number in sorted(comment_lines)]


def main(argv: list[str] | None = None) -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("paths", nargs="*", help="Files to check. Defaults to all repository files.")
    args: argparse.Namespace = parser.parse_args(argv)

    paths: list[str] = args.paths or _repository_files()

    comments: list[tuple[str, int, str]] = []
    for path in paths:
        if _is_excluded(path) or not _is_python_file(path):
            continue
        try:
            with tokenize.open(path) as source_file:
                source: str = source_file.read()
        except OSError as exc:
            if args.paths:
                parser.error(f"cannot read {path}: {exc.strerror}")
            continue
        except (LookupError, SyntaxError, UnicodeDecodeError):
            continue
        comments.extend((path, line_number, line) for line_number, line in _type_comments(source))

    if not comments:
        print("OK: no PEP 484 type comments.")
        return 0

    print("ERROR: PEP 484 type comments found.", file=sys.stderr)
    print(
        "Do not use type comments. Use inline annotations instead:\n"
        "  def f(x: int) -> str: ...\n"
        "  x: int = 1\n"
        "# type: ignore comments are still allowed.",
        file=sys.stderr,
    )
    for path, line_number, line in comments:
        print(f"  {path}:{line_number}: {line}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
