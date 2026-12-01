"""Command line interface for building baseline and seeded-regression wheels."""

from __future__ import annotations

import argparse
import difflib
import json
from pathlib import Path
import sys
from typing import Optional

from . import seeding
from . import seeds


def main(argv: Optional[list[str]] = None, root: Optional[Path] = None) -> int:
    parser = argparse.ArgumentParser(prog="perf-seed", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list available seeds")

    p_diff = sub.add_parser("diff", help="print the patch a seed would apply, without changing anything")
    p_diff.add_argument("seed")
    p_diff.add_argument("--n", type=int, required=True, help="seed strength")

    p_build = sub.add_parser("build", help="build a wheel, optionally with a seed applied")
    p_build.add_argument("--label", required=True, help="output directory name under .perf-explorer/wheels/")
    p_build.add_argument("--seed", help="seed to apply; omit for an unseeded baseline wheel")
    p_build.add_argument("--ref", help="build an unseeded wheel from this git ref instead of the working tree")
    p_build.add_argument("--n", type=int, default=0, help="seed strength")
    p_build.add_argument("--image", help="docker image to build in (default: the benchmark image)")
    p_build.add_argument(
        "--against", help="existing wheel label to diff with; fails if anything beyond the seed's files differs"
    )
    p_build.add_argument(
        "--constraint",
        action="append",
        help=f"build dependency pin, repeatable (default: {', '.join(seeding.DEFAULT_BUILD_CONSTRAINTS)})",
    )

    p_compare = sub.add_parser("compare", help="list the files that differ between two built wheels")
    p_compare.add_argument("label_a")
    p_compare.add_argument("label_b")

    args = parser.parse_args(argv)
    root = root or Path(__file__).resolve().parents[2]

    if args.command == "list":
        for seed in seeds.SEEDS.values():
            print(f"{seed.name}: {seed.description} ({seed.path})")
        return 0

    if args.command == "diff":
        seed = seeds.get(args.seed)
        original = (root / seed.path).read_text()
        patched = seeding.patched_text(original, seed, args.n)
        sys.stdout.writelines(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                patched.splitlines(keepends=True),
                fromfile=f"a/{seed.path}",
                tofile=f"b/{seed.path}",
            )
        )
        return 0

    if args.command == "compare":
        wheels = []
        for label in (args.label_a, args.label_b):
            found = sorted((root / seeding.WHEELS_DIR / label).glob("ddtrace-*.whl"))
            if len(found) != 1:
                raise SystemExit(f"perf-seed: no single wheel found for label {label!r}")
            wheels.append(found[0])
        for member in seeding.wheel_differences(*wheels):
            print(member)
        return 0

    if args.ref:
        if args.seed:
            parser.error("--ref builds an unseeded wheel; it cannot be combined with --seed")
        try:
            manifest = seeding.build_ref(root, args.label, args.ref, image=args.image)
        except seeding.SeedError as e:
            print(f"perf-seed: {e}", file=sys.stderr)
            return 1
        manifest["benchmark_version"] = seeding.container_path(root, manifest["wheel"])
        json.dump({k: v for k, v in manifest.items() if k != "diff"}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    if args.seed is None and args.n:
        parser.error("--n requires --seed")
    build_seed = seeds.get(args.seed) if args.seed else None
    try:
        manifest = seeding.build(
            root,
            args.label,
            seed=build_seed,
            n=args.n,
            image=args.image,
            constraints=tuple(args.constraint or seeding.DEFAULT_BUILD_CONSTRAINTS),
            against=args.against,
        )
    except seeding.SeedError as e:
        print(f"perf-seed: {e}", file=sys.stderr)
        return 1
    manifest["benchmark_version"] = seeding.container_path(root, manifest["wheel"])
    json.dump({k: v for k, v in manifest.items() if k != "diff"}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0
