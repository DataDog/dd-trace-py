#!/usr/bin/env python3
"""Print file:start-end qualname for every function and class in a file or
directory. Used by the perf-scan skill when grep stalls, to navigate by
symbol instead of text. Qualnames drop the `<locals>` segments that
__qualname__ adds."""

import ast
import pathlib
import sys


def walk(path, node, prefix=""):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = prefix + child.name
            print(f"{path}:{child.lineno}-{child.end_lineno} {name}")
            walk(path, child, name + ".")
        else:
            walk(path, child, prefix)


def main():
    root = pathlib.Path(sys.argv[1])
    paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
    for path in paths:
        walk(path, ast.parse(path.read_text(), str(path)))


if __name__ == "__main__":
    main()
