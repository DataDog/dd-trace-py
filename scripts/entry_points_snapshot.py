#!/usr/bin/env python3
"""Generate the snapshot of ddtrace's own entry points from pyproject.toml.

ddtrace discovers its products and integration hooks through entry points, which live in the installed package
metadata. Where that metadata is missing or stale (frozen apps, vendored copies, an editable install made before an
entry point was added), the snapshot module lets ddtrace.internal.entry_points find them anyway.

Usage:
    python scripts/entry_points_snapshot.py           # regenerate the snapshot module
    python scripts/entry_points_snapshot.py --check   # fail if the snapshot module is out of date
"""

from __future__ import annotations

from pathlib import Path
import re
import sys


REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
OUTPUT_FILE = REPO_ROOT / "ddtrace" / "internal" / "_entry_points_snapshot.py"

# Groups ddtrace reads through ddtrace.internal.entry_points.get_entry_points. Groups read by third parties
# (pytest11, opentelemetry_context, mlflow) are not included, and neither is ddtrace_internal.library: the
# telemetry library identity comes from the distribution's Name and Version, which a snapshot cannot supply.
GROUPS = ("ddtrace.integration_hooks", "ddtrace.products")


# One entry point per line: name = "value", the name optionally quoted. Parsed by hand rather than with tomllib,
# which scripts/lint's Python 3.10 and the Python 3.9 test environments lack.
_ENTRY = re.compile(r"""^(?P<q>["']?)(?P<name>[^"'=\s]+)(?P=q)\s*=\s*"(?P<value>[^"]+)"$""")


def declared_entry_points(pyproject_text: str) -> dict[str, dict[str, str]]:
    """Return {group: {name: value}} for the groups in GROUPS, in pyproject.toml order."""
    declared: dict[str, dict[str, str]] = {}
    group = None
    for number, raw in enumerate(pyproject_text.splitlines(), 1):
        line = raw.split(" #", 1)[0].strip()
        if line.startswith("["):
            match = re.fullmatch(r"\[project\.entry-points\.['\"]?([^'\"\]]+)['\"]?\]", line)
            group = match.group(1) if match and match.group(1) in GROUPS else None
            if group is not None:
                declared.setdefault(group, {})
        elif group is not None and line and not line.startswith("#"):
            entry = _ENTRY.match(line)
            if entry is None:
                raise ValueError(f"pyproject.toml:{number}: cannot parse entry point {raw!r}")
            declared[group][entry.group("name")] = entry.group("value")
    return declared


def generate_module(pyproject_text: str) -> str:
    declared = declared_entry_points(pyproject_text)
    lines = [
        "# AUTO-GENERATED from pyproject.toml — do not edit manually.",
        "# Run: python scripts/entry_points_snapshot.py",
        "#",
        "# ddtrace's own entry points, used by ddtrace.internal.entry_points where package metadata is missing",
        "# or stale.",
        "",
        "ENTRY_POINTS: dict[str, tuple[tuple[str, str], ...]] = {",
    ]
    for group in GROUPS:
        lines.append(f'    "{group}": (')
        for name, value in declared.get(group, {}).items():
            lines.append(f'        ("{name}", "{value}"),')
        lines.append("    ),")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    expected = generate_module(PYPROJECT.read_text())
    if "--check" in argv:
        if not OUTPUT_FILE.exists() or OUTPUT_FILE.read_text() != expected:
            print(
                f"{OUTPUT_FILE.relative_to(REPO_ROOT)} is out of date with pyproject.toml. "
                "Run: python scripts/entry_points_snapshot.py",
                file=sys.stderr,
            )
            return 1
        return 0
    OUTPUT_FILE.write_text(expected)
    print(f"Wrote {OUTPUT_FILE.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
