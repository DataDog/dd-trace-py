#!/usr/bin/env python3
"""Write the body of the batch package-bump PR (branch upgrade-latest-all-versions).

The body lists what the PR changes, so reviewers do not have to read every lock file:

  * integration packages whose tested versions changed, from supported_versions.json
  * newer releases of those packages that the lock step skipped because they are still in the cooldown window
  * every other pin that changed in the lock files (transitive and test dependencies)
  * packages split out of the batch because their CI suites failed

REF is a git revision. --new defaults to the index (":"), which holds the applied generated patch in the workflow.
The script only reads the repository. It uses the standard library only, so the workflow can run it
with the runner's Python and without installing anything.
"""

import argparse
from collections import defaultdict
import concurrent.futures
import datetime as dt
import json
import pathlib
import re
import subprocess
import sys
from typing import Optional
import urllib.error
import urllib.request


PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.check_lockfile_cooldown import COOLDOWN_DAYS  # noqa: E402


LOCKS_DIR = "tests/requirements_locks/"
SUPPORTED_VERSIONS = "supported_versions.json"
# GitHub rejects PR bodies longer than 65536 characters.
MAX_BODY = 60000
TRUNCATED = "_The list was truncated. See the diff for every change._"

PIN_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]+\])?==(?P<version>[^\s;#]+)")
# Values written into the body come from generated files. Keep only characters that versions and
# package names use, so a malformed file cannot inject markdown or mentions into the PR.
SAFE_RE = re.compile(r"^[A-Za-z0-9._+!-]+$")
PRERELEASE_RE = re.compile(r"(a|b|rc|dev|alpha|beta|pre|preview)\d*", re.IGNORECASE)

HEADER = """\
Update the lockfiles of every outdated package in one batch. This performs the following updates:
  1) Locks that use a package's `latest` get that package and its dependencies updated.
  2) Locks that pin a package but use the latest version of another package get those dependencies updated.

Packages whose CI suites fail are removed from this PR when its pipeline finishes and get their own
`upgrade-latest-<package>-version` PR."""


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, cwd=PROJECT_ROOT).stdout


def read_file(ref: str, path: str) -> Optional[str]:
    """Return the content of path at ref (":" is the index), or None if it does not exist there."""
    spec = f":{path}" if ref == ":" else f"{ref}:{path}"
    try:
        return git("show", spec)
    except subprocess.CalledProcessError:
        return None


def changed_paths(base: str, new: str) -> list[str]:
    args = ["diff", "--name-only", "--no-renames"]
    args += ["--cached", base] if new == ":" else [base, new]
    return [p for p in git(*args, "--").splitlines() if p]


def safe(value: str) -> str:
    return value if SAFE_RE.match(value) else "?"


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def version_key(version: str) -> tuple:
    """Sort key close to PEP 440 ordering, without depending on the packaging library.

    Numbers compare numerically. A pre-release segment (rc, b, dev) sorts before the end of the version and
    a post segment after it, so 1.0rc1 < 1.0 < 1.0.post1 < 1.0.1. Each segment starts with a rank, so ints
    and strings are never compared with each other.
    """

    def segment(s: str) -> tuple:
        if s.isdigit():
            return (1, int(s), "")
        return (0.75, 0, "") if s.lower() == "post" else (0, 0, s.lower())

    return tuple(segment(s) for s in re.findall(r"\d+|[A-Za-z]+", version)) + ((0.5, 0, ""),)


def sort_versions(versions) -> list[str]:
    return sorted(versions, key=version_key)


def is_prerelease(version: str) -> bool:
    return bool(PRERELEASE_RE.search(version))


# --- supported_versions.json -------------------------------------------------------------------------------------


def latest_tested(content: Optional[str]) -> dict[tuple[str, str], dict[str, str]]:
    """Map (integration, library) to {python version: latest tested version}.

    Comparing the latest version per Python version, rather than the union of tested versions, keeps a version
    that is still tested as the minimum on some runtimes from hiding the version it was bumped from.
    """
    latest: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    if not content:
        return latest
    for entry in json.loads(content):
        key = (entry.get("integrationName", ""), entry.get("libraryName", ""))
        for version_entry in entry.get("versions", []):
            tested = sort_versions(version_entry.get("tested", []))
            if not tested:
                continue
            for python in version_entry.get("testedRuntimes", {}).get("python", []):
                latest[key][python] = tested[-1]
    return latest


def integration_changes(base: str, new: str) -> list[dict]:
    """One change per (integration, library, previous, new), with the Python versions it applies to."""
    before = latest_tested(read_file(base, SUPPORTED_VERSIONS))
    after = latest_tested(read_file(new, SUPPORTED_VERSIONS))
    changes = []
    for key in sorted(set(before) | set(after)):
        old_by_python, new_by_python = before.get(key, {}), after.get(key, {})
        groups: dict[tuple[Optional[str], Optional[str]], list[str]] = defaultdict(list)
        for python in sort_versions(set(old_by_python) | set(new_by_python)):
            old, current = old_by_python.get(python), new_by_python.get(python)
            if old != current:
                groups[(old, current)].append(python)
        for (old, current), pythons in groups.items():
            changes.append(
                {
                    "integration": key[0],
                    "package": key[1],
                    "python": pythons,
                    "previous": [old] if old else [],
                    "new": [current] if current else [],
                    "latest_tested": (sort_versions(new_by_python.values()) or [None])[-1],
                }
            )
    return changes


# --- lock files --------------------------------------------------------------------------------------------------


def pins(content: Optional[str]) -> dict[str, str]:
    result = {}
    for line in (content or "").splitlines():
        match = PIN_RE.match(line)
        if match:
            result[normalize(match.group("name"))] = match.group("version")
    return result


def lock_changes(base: str, new: str, paths: list[str]) -> dict[str, dict]:
    """Aggregate pin changes per package across every changed lock file."""
    changes: dict[str, dict] = defaultdict(lambda: {"previous": set(), "new": set(), "locks": 0})
    for path in paths:
        if not (path.startswith(LOCKS_DIR) and path.endswith(".txt")):
            continue
        before, after = pins(read_file(base, path)), pins(read_file(new, path))
        for name in set(before) | set(after):
            old, current = before.get(name), after.get(name)
            if old == current:
                continue
            change = changes[name]
            change["locks"] += 1
            if old:
                change["previous"].add(old)
            if current:
                change["new"].add(current)
    return changes


# --- PyPI --------------------------------------------------------------------------------------------------------


def pypi_releases(package: str) -> dict[str, dt.datetime]:
    """Return {version: first upload time} for package, or {} when PyPI cannot be reached."""
    url = f"https://pypi.org/pypi/{package}/json"
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https URL
            releases = json.load(response).get("releases", {})
    except (OSError, ValueError, urllib.error.URLError):
        return {}
    uploads = {}
    for version, files in releases.items():
        times = [f.get("upload_time_iso_8601") for f in files if f.get("upload_time_iso_8601")]
        if times:
            uploads[version] = dt.datetime.fromisoformat(min(times).replace("Z", "+00:00"))
    return uploads


def fetch_releases(packages: list[str]) -> dict[str, dict[str, dt.datetime]]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(packages, pool.map(pypi_releases, packages)))


# --- rendering ---------------------------------------------------------------------------------------------------


def table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def versions_cell(versions: list[str]) -> str:
    return ", ".join(safe(v) for v in versions) or "-"


def date_cell(releases: dict[str, dt.datetime], versions: list[str]) -> str:
    dates = [releases[v].date().isoformat() for v in versions if v in releases]
    return ", ".join(dates) or "-"


def render(
    integrations: list[dict],
    locks: dict[str, dict],
    releases: dict[str, dict[str, dt.datetime]],
    dropped: list[str],
    now: dt.datetime,
) -> str:
    lines = [HEADER, ""]

    lines += ["## Integration Version Updates", ""]
    if integrations:
        rows = [
            [
                safe(c["package"]),
                safe(c["integration"]),
                versions_cell(c["python"]),
                versions_cell(c["previous"]),
                versions_cell(c["new"]),
                date_cell(releases.get(c["package"], {}), c["new"]),
            ]
            for c in integrations
        ]
        lines += table(["Package", "Integration", "Python", "Previous", "New", "Published"], rows)
    else:
        lines.append("No tested integration version changed.")
    lines.append("")

    cooldown_rows = []
    seen = set()
    for change in integrations:
        # A package bumped differently on several Python versions has one row per group, but one cooldown entry.
        if (change["integration"], change["package"]) in seen:
            continue
        seen.add((change["integration"], change["package"]))
        latest, package_releases = change["latest_tested"], releases.get(change["package"], {})
        if not latest:
            continue
        for version in sort_versions(package_releases):
            published = package_releases[version]
            age = now - published
            # Compare versions, not dates: a backport released today (1.108.22 after 1.111.1) is not newer.
            if (
                age < dt.timedelta(days=COOLDOWN_DAYS)
                and version_key(version) > version_key(latest)
                and not is_prerelease(version)
            ):
                cooldown_rows.append(
                    [
                        safe(change["package"]),
                        safe(change["integration"]),
                        safe(latest),
                        safe(version),
                        published.date().isoformat(),
                        str(age.days),
                    ]
                )
    if cooldown_rows:
        lines += [
            "## Package Version Cooldown Report",
            "",
            f"These releases were published less than **{COOLDOWN_DAYS} days** ago, so the locks skipped them.",
            "A later nightly run picks them up once the cooldown has passed.",
            "",
        ]
        lines += table(
            ["Package", "Integration", "Version Kept", "Ignored Version", "Published", "Age (days)"], cooldown_rows
        )
        lines.append("")

    if dropped:
        lines += [
            "## Split Out After CI Failures",
            "",
            "Their suites failed on this PR, so their locks were restored to `main` and each one gets its own "
            "`upgrade-latest-<package>-version` PR:",
            "",
        ]
        lines += [f"- `{safe(name)}`" for name in dropped]
        lines.append("")

    # The other dependencies come last and are the only section that can grow large, so they absorb the
    # truncation: rows are cut to fit, and the <details> block is always closed.
    integration_packages = {normalize(c["package"]) for c in integrations}
    other = {name: change for name, change in locks.items() if name not in integration_packages}
    if other:
        rows = [
            [
                safe(name),
                versions_cell(sort_versions(change["previous"])),
                versions_cell(sort_versions(change["new"])),
                str(change["locks"]),
            ]
            for name, change in sorted(other.items())
        ]
        lines += [
            "<details>",
            f"<summary><b>Other dependency updates</b> ({len(other)} packages)</summary>",
            "",
        ]
        closing = ["", TRUNCATED, "", "</details>", ""]
        budget = MAX_BODY - len("\n".join(lines + closing))
        table_lines = table(["Package", "Previous", "New", "Lock files"], rows)
        kept = []
        for line in table_lines:
            budget -= len(line) + 1
            if budget < 0:
                break
            kept.append(line)
        truncated = len(kept) < len(table_lines)
        lines += kept + (closing if truncated else ["", "</details>", ""])

    body = "\n".join(lines)
    return body


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="HEAD", help="revision to compare against (default: HEAD)")
    parser.add_argument("--new", default=":", help='revision with the updates (default: ":", the index)')
    parser.add_argument("--dropped", default="", help="space-separated packages split out of the batch")
    parser.add_argument("--no-pypi", action="store_true", help="skip publish dates and the cooldown report")
    parser.add_argument("--output", type=pathlib.Path, help="write the body here instead of stdout")
    args = parser.parse_args()

    try:
        paths = changed_paths(args.base, args.new)
        integrations = integration_changes(args.base, args.new) if SUPPORTED_VERSIONS in paths else []
        locks = lock_changes(args.base, args.new, paths)
        releases = {} if args.no_pypi else fetch_releases(sorted({c["package"] for c in integrations}))
        body = render(integrations, locks, releases, args.dropped.split(), dt.datetime.now(dt.timezone.utc))
    except Exception as e:
        # The summary is informational: never block the PR update because of it.
        print(f"::warning::Could not summarize the package updates: {e!r}", file=sys.stderr)
        body = HEADER + "\n\n_The summary of the updates could not be generated. See the diff._\n"

    if args.output:
        args.output.write_text(body)
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
