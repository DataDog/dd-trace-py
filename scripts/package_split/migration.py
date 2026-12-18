"""Join a provider API diff with a static inventory of consumer references."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import subprocess  # nosec B404
from typing import Any

from .api_usage import Usage
from .api_usage import analyze_api_usage


def _missing_keywords(change: dict[str, Any], usage: Usage) -> list[str]:
    before, after = change.get("before"), change.get("after")
    if usage.keywords is None or not before or not after or before.get("overloads") or after.get("overloads"):
        return []
    old_names = {parameter["name"] for parameter in before["parameters"]}
    supplied = set(usage.keywords)
    return [
        parameter["name"]
        for parameter in after["parameters"]
        if parameter["kind"] == "keyword-only"
        and parameter["default"] is None
        and parameter["name"] not in old_names | supplied
    ]


def _consumer_head(root: Path) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    # The report supplies neither the executable nor any command arguments.
    result = subprocess.run(  # nosec B603
        [git, "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else None


def migration_report(changes_path: Path, root: Path, source_paths: list[str]) -> dict[str, Any]:
    provider = json.loads(changes_path.read_text(encoding="utf-8"))
    if not isinstance(provider, dict) or provider.get("schema_version") != 1:
        raise ValueError("expected a provider API diff with schema_version 1")
    changes = provider.get("changes")
    if not isinstance(changes, list):
        raise ValueError("expected a provider API diff with a changes list")

    grouped = defaultdict(list)
    for change in changes:
        symbol = change.get("symbol") if isinstance(change, dict) else None
        if not isinstance(symbol, str) or not all(part.isidentifier() for part in symbol.split(".")):
            raise ValueError("each provider API change must have a dotted symbol")
        grouped[symbol.split(".", 1)[0]].append(change)

    root = root.resolve()
    paths = [(root / path).resolve() for path in source_paths]
    if any(not path.is_relative_to(root) for path in paths):
        raise ValueError("source paths must be inside the consumer root")
    results = []
    unparsed = set()
    files_scanned = 0
    for target, module_changes in sorted(grouped.items()):
        inventory = analyze_api_usage(root, paths, target, require_target=False)
        unparsed.update(inventory.unparsed)
        files_scanned = inventory.files_scanned
        by_symbol = defaultdict(list)
        for usage in inventory.usages:
            symbol = target if usage.symbol == "<module>" else f"{target}.{usage.symbol}"
            by_symbol[symbol].append(usage)
        for change in module_changes:
            usages = []
            for usage in by_symbol[change["symbol"]]:
                missing = _missing_keywords(change, usage)
                usages.append({**asdict(usage), "missing_new_required_keywords": missing})
            results.append({**change, "usages": usages})

    return {
        "schema_version": 1,
        "provider": {key: provider.get(key) for key in ("base_commit", "provider_head", "provider_source")},
        "consumer_head": _consumer_head(root),
        "consumer_source": "working_tree",
        "source_paths": source_paths,
        "files_scanned": files_scanned,
        "unparsed": sorted(unparsed),
        "changes": results,
    }
