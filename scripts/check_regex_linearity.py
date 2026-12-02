#!/usr/bin/env python3
"""Fail if a regex in ddtrace takes superlinear time, after reproducing it.

CPython's re backtracks: when two parts of a pattern can match the same text, or when re.search
retries a long failing attempt from every position, the time can grow quadratically,
cubically or exponentially with the input length. This check collects every regex whose pattern
and flags it can resolve from the source (literals, concatenations, f-strings, module
constants, joins, comprehensions and flags), builds attack inputs from the pattern's own parse
tree, and times them in subprocesses.

Nothing is reported on a guess: a regex fails the check only when its run time is measured
growing at least as n**1.5 with the input length, twice, or when doubling the input turns a fast
run into a timeout. Each report gives the input that reproduces it and a command to run it.

Each regex is timed the way the code calls it: match, fullmatch or a single search, or every
match of finditer for sub, findall, finditer and split. A compiled regex is timed with the
costliest method its module calls on it, and with finditer when it is used in a way the check
cannot follow, since a compiled pattern can be passed anywhere. Regexes
under a vendor or _vendor directory are third-party code and are skipped.

Run: scripts/lint regex-linearity [paths...]
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import sys
import time
from typing import Any
from typing import Iterable
from typing import Optional
from typing import Union


try:
    from re import _constants as sre_constants  # type: ignore[attr-defined]
    from re import _parser as sre_parse  # type: ignore[attr-defined]
except ImportError:
    import sre_constants  # type: ignore[no-redef]
    import sre_parse  # type: ignore[no-redef]


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATHS = ("ddtrace",)
EXCLUDED_DIRECTORIES = frozenset({"vendor", "_vendor", "__pycache__"})

RE_FUNCTIONS = {
    "compile": 1,
    "match": 2,
    "fullmatch": 2,
    "search": 2,
    "findall": 2,
    "finditer": 2,
    "split": 3,
    "sub": 4,
    "subn": 4,
}
PATTERN_METHODS = frozenset(RE_FUNCTIONS) - {"compile"}
ANCHORED_MODES = frozenset({"match", "fullmatch"})
MODE_COST = {"match": 0, "fullmatch": 0, "search": 1, "finditer": 2}

ALPHABET = "".join(
    dict.fromkeys(
        "ax0A _-./:;,=#\"'\\|*+?()[]{}<>@&%$!~^`\n\t\r\x0b\x0c\x00"
        "bcdefghijklmnopqrstuvwyzBCDEFGHIJKLMNOPQRSTUVWXYZ123456789"
        "\x1c\x85\xa0\xe9\xdf\u0130\u0663\u2028\u212a\u3000"
    )
)
SUFFIXES = ("", "\x00", "!", "x", " ", "\n", "\nx", "x\n", "x\n\n", "\n\n")
UNBOUNDED = 64
WITNESSES = 3
WITNESS_LENGTH = 48
SEGMENTS = 24
OPENERS = 6

SCREEN_LENGTH = 8192
SCREEN_MIN_SECONDS = 0.002
SCREEN_MIN_RATIO = 2.8
PROBE_TIMEOUT = 5.0
CONFIRM_START_LENGTH = 512
CONFIRM_MAX_LENGTH = 1 << 21
CONFIRM_TARGET_SECONDS = 0.25
CONFIRM_MIN_SECONDS = 0.01
CONFIRM_TIMEOUT = 10.0
MIN_EXPONENT = 1.5
MIN_RATIO_PER_PUMP = 1.3
MAX_CANDIDATES = 5

_UNKNOWN: Any = object()

_c = sre_constants
SINGLE_CHAR_OPS = frozenset({_c.LITERAL, _c.NOT_LITERAL, _c.ANY, _c.IN})
REPEAT_OPS = frozenset(op for op in (_c.MAX_REPEAT, _c.MIN_REPEAT, getattr(_c, "POSSESSIVE_REPEAT", None)) if op)
ATOMIC_GROUP = getattr(_c, "ATOMIC_GROUP", None)
CATEGORIES = {
    _c.CATEGORY_DIGIT: r"\d",
    _c.CATEGORY_NOT_DIGIT: r"\D",
    _c.CATEGORY_SPACE: r"\s",
    _c.CATEGORY_NOT_SPACE: r"\S",
    _c.CATEGORY_WORD: r"\w",
    _c.CATEGORY_NOT_WORD: r"\W",
}


@dataclass(frozen=True)
class Regex:
    path: str
    line: int
    pattern: Union[str, bytes]
    flags: int
    mode: str


@dataclass(frozen=True)
class Attack:
    prefix: str
    pump: str
    suffix: str

    def count(self, length: int) -> int:
        return max(1, (length - len(self.prefix) - len(self.suffix)) // len(self.pump))

    def describe(self) -> str:
        return f"{self.prefix!r} + {self.pump!r} * n + {self.suffix!r}"


@dataclass(frozen=True)
class Finding:
    regex: Regex
    attack: Attack
    growth: str
    points: tuple[tuple[int, float], ...]


class _Module:
    """Resolve the constant values and regex calls of one module."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        self.re_names = {"re"}
        self.from_re: dict[str, str] = {}
        self.assignments: dict[str, list[ast.expr]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "re":
                        self.re_names.add(alias.asname or "re")
            elif isinstance(node, ast.ImportFrom) and node.module == "re":
                for alias in node.names:
                    self.from_re[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    self._assign(target, node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._assign(node.target, node.value)

    def _assign(self, target: ast.expr, value: ast.expr) -> None:
        name = _name_of(target)
        if name is not None:
            self.assignments.setdefault(name, []).append(value)

    def re_function(self, func: ast.expr) -> Optional[str]:
        name = self._re_name(func)
        return name if name in RE_FUNCTIONS else None

    def _re_name(self, node: ast.expr) -> Optional[str]:
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.re_names:
            return node.attr
        if isinstance(node, ast.Name):
            return self.from_re.get(node.id)
        return None

    def values(self, node: ast.expr) -> list[Any]:
        """Every value node can take, or [] when one of them is unknown."""
        if isinstance(node, ast.Name):
            for loop_name, iterable in self._enclosing_loops(node):
                if node.id == loop_name:
                    items = self.value(iterable)
                    return items if isinstance(items, list) else []
        value = self.value(node)
        return [] if value is _UNKNOWN else [value]

    def _enclosing_loops(self, node: ast.AST) -> Iterable[tuple[str, ast.expr]]:
        child, parent = node, self.parents.get(node)
        while parent is not None:
            generators: list[ast.comprehension] = getattr(parent, "generators", [])
            for generator in generators:
                if isinstance(generator.target, ast.Name) and child is not generator.iter:
                    yield generator.target.id, generator.iter
            if isinstance(parent, ast.For) and isinstance(parent.target, ast.Name) and child is not parent.iter:
                yield parent.target.id, parent.iter
            child, parent = parent, self.parents.get(parent)

    def value(self, node: Optional[ast.expr], depth: int = 0, env: Optional[dict[str, Any]] = None) -> Any:
        if node is None or depth > 25:
            return _UNKNOWN
        env = env or {}
        if isinstance(node, ast.Constant):
            value = node.value
            return value if isinstance(value, (str, bytes, int)) and not isinstance(value, bool) else _UNKNOWN
        if isinstance(node, ast.JoinedStr):
            return self._fstring(node, depth, env)
        if isinstance(node, ast.BinOp):
            return _binary(node.op, self.value(node.left, depth + 1, env), self.value(node.right, depth + 1, env))
        if isinstance(node, (ast.Tuple, ast.List)):
            items = [self.value(item, depth + 1, env) for item in node.elts]
            return _UNKNOWN if any(item is _UNKNOWN for item in items) else items
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, (ast.Name, ast.Attribute)):
            re_name = self._re_name(node)
            if re_name is not None:
                return _re_flag(re_name)
            name = _name_of(node)
            return self._lookup(name, depth) if name is not None else _UNKNOWN
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            return self._comprehension(node, depth, env)
        if isinstance(node, ast.Call):
            return self._call(node, depth, env)
        return _UNKNOWN

    def _fstring(self, node: ast.JoinedStr, depth: int, env: dict[str, Any]) -> Any:
        parts = []
        for item in node.values:
            if isinstance(item, ast.Constant):
                parts.append(str(item.value))
                continue
            if not isinstance(item, ast.FormattedValue) or item.conversion != -1 or item.format_spec:
                return _UNKNOWN
            part = self.value(item.value, depth + 1, env)
            if not isinstance(part, (str, int)):
                return _UNKNOWN
            parts.append(str(part))
        return "".join(parts)

    def _lookup(self, name: str, depth: int) -> Any:
        values = {_hashable(self.value(expr, depth + 1)) for expr in self.assignments.get(name, [])}
        if len(values) != 1:
            return _UNKNOWN
        value = values.pop()
        return list(value) if isinstance(value, tuple) else value

    def _comprehension(self, node: Union[ast.ListComp, ast.GeneratorExp], depth: int, env: dict[str, Any]) -> Any:
        if len(node.generators) != 1:
            return _UNKNOWN
        generator = node.generators[0]
        items = self.value(generator.iter, depth + 1, env)
        if generator.ifs or not isinstance(generator.target, ast.Name) or not isinstance(items, list):
            return _UNKNOWN
        result = [self.value(node.elt, depth + 1, {**env, generator.target.id: item}) for item in items]
        return _UNKNOWN if any(item is _UNKNOWN for item in result) else result

    def _call(self, node: ast.Call, depth: int, env: dict[str, Any]) -> Any:
        func = node.func
        if node.keywords:
            return _UNKNOWN
        if isinstance(func, ast.Name) and func.id == "map" and len(node.args) == 2:
            items = self.value(node.args[1], depth + 1, env)
            if self._re_name(node.args[0]) == "escape" and isinstance(items, list):
                escaped = [_escape(item) for item in items]
                return _UNKNOWN if any(item is _UNKNOWN for item in escaped) else escaped
            return _UNKNOWN
        args = [self.value(arg, depth + 1, env) for arg in node.args]
        if any(arg is _UNKNOWN for arg in args):
            return _UNKNOWN
        if self._re_name(func) == "escape":
            return _escape(args[0]) if len(args) == 1 else _UNKNOWN
        if not isinstance(func, ast.Attribute):
            return _UNKNOWN
        base = self.value(func.value, depth + 1, env)
        if func.attr == "join" and isinstance(base, (str, bytes)) and len(args) == 1 and isinstance(args[0], list):
            if all(type(item) is type(base) for item in args[0]):
                return base.join(args[0])
        if func.attr == "format" and isinstance(base, str):
            try:
                return base.format(*args)
            except (IndexError, KeyError, ValueError):
                return _UNKNOWN
        return _UNKNOWN

    def modes_of_compiled(self, call: ast.Call) -> set[str]:
        """The costliest method called on a compiled regex, or every anchored one; finditer when unknown."""
        parent = self.parents.get(call)
        if isinstance(parent, ast.Attribute) and isinstance(self.parents.get(parent), ast.Call):
            if parent.attr in PATTERN_METHODS:
                return {_mode(parent.attr)}
        name = None
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
            name = _name_of(parent.targets[0])
        elif isinstance(parent, ast.AnnAssign):
            name = _name_of(parent.target)
        if name is None:
            return {"finditer"}
        methods = set()
        for node in ast.walk(self.tree):
            if _name_of(node) != name or not isinstance(getattr(node, "ctx", None), ast.Load):
                continue
            method = self.parents.get(node)
            if not isinstance(method, ast.Attribute) or method.attr not in PATTERN_METHODS:
                return {"finditer"}
            if not isinstance(self.parents.get(method), ast.Call):
                return {"finditer"}
            methods.add(_mode(method.attr))
        if not methods:
            return {"finditer"}
        if methods <= ANCHORED_MODES:
            return methods
        return {max(methods, key=MODE_COST.__getitem__)}


def _name_of(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _hashable(value: Any) -> Any:
    return tuple(value) if isinstance(value, list) else value


def _mode(function: str) -> str:
    return function if function in ("match", "fullmatch", "search") else "finditer"


def _re_flag(name: str) -> Any:
    flag = getattr(re, name, None)
    return int(flag) if isinstance(flag, re.RegexFlag) else _UNKNOWN


def _escape(value: Any) -> Any:
    if isinstance(value, str):
        return re.escape(value)
    if isinstance(value, bytes):
        return re.escape(value)
    return _UNKNOWN


def _binary(op: ast.operator, left: Any, right: Any) -> Any:
    if left is _UNKNOWN or right is _UNKNOWN:
        return _UNKNOWN
    try:
        if isinstance(op, ast.Add) and isinstance(left, (str, bytes)) and type(left) is type(right):
            return left + right
        if isinstance(op, ast.BitOr) and isinstance(left, int) and isinstance(right, int):
            return left | right
        if isinstance(op, ast.Mod) and isinstance(left, (str, bytes)):
            return left % (tuple(right) if isinstance(right, list) else right)
    except (TypeError, ValueError, KeyError):
        return _UNKNOWN
    return _UNKNOWN


def collect_regexes(root: Path, paths: Iterable[str]) -> tuple[list[Regex], list[str]]:
    """Return the regexes found under paths, and the locations of calls whose pattern is unknown."""
    regexes: list[Regex] = []
    unresolved: list[str] = []
    for path in paths:
        base = root / path
        files = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for file in files:
            relative = file.relative_to(root)
            if EXCLUDED_DIRECTORIES.intersection(relative.parts):
                continue
            try:
                tree = ast.parse(file.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            found, missing = _collect_module(tree, relative.as_posix())
            regexes.extend(found)
            unresolved.extend(missing)
    return regexes, unresolved


def _collect_module(tree: ast.Module, path: str) -> tuple[list[Regex], list[str]]:
    module = _Module(tree)
    regexes: list[Regex] = []
    unresolved: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = module.re_function(node.func)
        if function is None:
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        pattern_node = node.args[0] if node.args else keywords.get("pattern")
        position = RE_FUNCTIONS[function]
        flags_node = node.args[position] if len(node.args) > position else keywords.get("flags")
        patterns = module.values(pattern_node) if pattern_node is not None else []
        flags = module.value(flags_node) if flags_node is not None else 0
        if not patterns or not isinstance(flags, int) or not all(isinstance(p, (str, bytes)) for p in patterns):
            unresolved.append(f"{path}:{node.lineno}")
            continue
        modes = module.modes_of_compiled(node) if function == "compile" else {_mode(function)}
        for pattern in dict.fromkeys(patterns):
            for mode in sorted(modes):
                regexes.append(Regex(path, node.lineno, pattern, flags, mode))
    return regexes, unresolved


class _Analysis:
    """Attack inputs built from a pattern's parse tree.

    Each attack repeats a pump string that some part of the pattern can match, after a prefix
    that reaches that part and before a suffix that makes the match fail. Pumps are the texts a
    repeated subpattern matches, the same with its last character replaced by one of the
    pattern's literal characters (an escaped quote, for instance), the literal that follows a
    repeat, the text matched between two repeats alone or followed by a literal from elsewhere in
    the pattern, the pattern's characters alone and in pairs, and its leading literal next to a
    character. Characters are represented by one per class of
    characters that every character set of the pattern treats alike.
    """

    def __init__(self, regex: Regex) -> None:
        self.is_bytes = isinstance(regex.pattern, bytes)
        pattern: Any = regex.pattern
        self.tree = sre_parse.parse(pattern, regex.flags)
        self._members: dict[tuple[str, int], frozenset[str]] = {}
        self.literals: list[str] = []
        self.repeats: list[tuple[Any, int, str, str]] = []
        self.segments: list[str] = []
        self.openers: list[str] = []
        flags = self.tree.state.flags
        self._collect_single(self.tree, flags)
        signatures: dict[tuple[bool, ...], str] = {}
        sets = list(self._members.values())
        for char in self._alphabet():
            signatures.setdefault(tuple(char in members for members in sets), char)
        self.representatives = list(signatures.values())
        self._collect_repeats(self.tree, flags, "")

    def _alphabet(self) -> list[str]:
        return [c for c in dict.fromkeys(self.literals + list(ALPHABET)) if not self.is_bytes or ord(c) < 256]

    def _collect_single(self, pattern: Any, flags: int) -> None:
        for op, av in pattern:
            if op in SINGLE_CHAR_OPS:
                self._member(op, av, flags)
                if op is _c.LITERAL:
                    self.literals.append(chr(av))
            for child, child_flags in _children(op, av, flags):
                self._collect_single(child, child_flags)

    def _member(self, op: Any, av: Any, flags: int) -> frozenset[str]:
        source = _single_char_source(op, av)
        key = (source or "", flags)
        if key not in self._members:
            self._members[key] = self._compute_members(source, flags) if source else frozenset()
        return self._members[key]

    def _compute_members(self, source: str, flags: int) -> frozenset[str]:
        if self.is_bytes:
            rx_bytes = re.compile(source.encode("latin-1"), flags & (re.IGNORECASE | re.LOCALE | re.DOTALL))
            return frozenset(c for c in self._alphabet() if rx_bytes.fullmatch(c.encode("latin-1")))
        rx = re.compile(source, flags & (re.IGNORECASE | re.ASCII | re.DOTALL | re.UNICODE))
        return frozenset(c for c in self._alphabet() if rx.fullmatch(c))

    def _collect_repeats(self, pattern: Any, flags: int, before: str) -> None:
        items = list(pattern)
        segment: list[Any] = []
        lead = before
        for index, (op, av) in enumerate(items):
            prefix = before + (self._witnesses(items[:index], flags) or [""])[0]
            if op in REPEAT_OPS and av[1] >= UNBOUNDED:
                self.repeats.append((av[2], flags, prefix, _leading_literal(items[index + 1 :])))
            if has_unbounded_repeat([(op, av)]):
                self._add_segment(segment, flags, lead)
                segment = []
                lead = before + (self._witnesses(items[: index + 1], flags) or [""])[0]
            else:
                segment.append((op, av))
            for child, child_flags in _children(op, av, flags):
                self._collect_repeats(child, child_flags, prefix)
        self._add_segment(segment, flags, lead)

    def _add_segment(self, segment: list[Any], flags: int, lead: str) -> None:
        witness = (self._witnesses(segment, flags) or [""])[0]
        if len(witness) > 1 and witness not in self.segments and len(self.segments) < SEGMENTS:
            self.segments.append(witness)
        opener = lead[-WITNESS_LENGTH:] + witness
        if witness and lead and len(opener) > 1 and opener not in self.openers and len(self.openers) < OPENERS:
            self.openers.append(opener)

    def _witnesses(self, items: Iterable[Any], flags: int) -> list[str]:
        results = [""]
        for op, av in items:
            options = self._node_witnesses(op, av, flags)
            results = list(dict.fromkeys(a + b for a in results for b in options if len(a + b) <= WITNESS_LENGTH))
            results = results[:WITNESSES]
            if not results:
                return []
        return results

    def _node_witnesses(self, op: Any, av: Any, flags: int) -> list[str]:
        if op in SINGLE_CHAR_OPS:
            members = self._member(op, av, flags)
            return [c for c in self.representatives if c in members][:WITNESSES]
        if op is _c.SUBPATTERN:
            return self._witnesses(av[-1], (flags | av[1]) & ~av[2])
        if op is _c.BRANCH:
            return list(dict.fromkeys(w for branch in av[1] for w in self._witnesses(branch, flags)[:2]))
        if op in REPEAT_OPS:
            minimum, _, item = av
            inner = self._witnesses(item, flags)
            if minimum == 0:
                return [""] + inner[: WITNESSES - 1]
            return [w * minimum for w in inner if len(w) * minimum <= 2 * WITNESS_LENGTH][:WITNESSES]
        if op is _c.GROUPREF_EXISTS:
            return self._witnesses(av[1], flags) + (self._witnesses(av[2], flags) if av[2] else [""])
        if ATOMIC_GROUP is not None and op is ATOMIC_GROUP:
            return self._witnesses(av, flags)
        return [""]

    def attacks(self) -> list[Attack]:
        leading = _leading_literal(self.tree)
        literal_chars = list(dict.fromkeys(self.literals))[:4]
        chars = self.representatives[:8]
        pairs: list[tuple[str, str]] = []
        for item, flags, prefix, following in self.repeats:
            witnesses = [w for w in self._witnesses(item, flags) if w]
            pumps = [w[:-1] + c for w in witnesses if len(w) > 1 for c in literal_chars]
            if following:
                pumps += [following] + [w + following for w in witnesses[:2]]
            for pump in witnesses + pumps:
                for start in dict.fromkeys(("", prefix, leading, *chars[:1])):
                    pairs.append((start, pump))
        pumps = chars + [a + b for a in chars[:6] for b in chars[:6]]
        if leading:
            pumps += [c + leading for c in chars[:3]] + [leading + c for c in chars[:3]]
        pumps += self.segments + [chars[0] + s for s in self.segments if chars]
        openers = list(dict.fromkeys(self.openers + self.segments))[:OPENERS]
        pumps += [a + "x" + b for a in openers for b in literal_chars + openers if not b.startswith(a)]
        for pump in pumps:
            for start in dict.fromkeys(("", leading)):
                pairs.append((start, pump))
        suffixes = list(dict.fromkeys(SUFFIXES + tuple(chars)))
        attacks = (Attack(start, pump, end) for start, pump in dict.fromkeys(pairs) for end in suffixes)
        return [a for a in attacks if not self.is_bytes or all(ord(c) < 256 for c in a.prefix + a.pump + a.suffix)]


def _children(op: Any, av: Any, flags: int) -> Iterable[tuple[Any, int]]:
    if op is _c.SUBPATTERN:
        yield av[-1], (flags | av[1]) & ~av[2]
    elif op is _c.BRANCH:
        for branch in av[1]:
            yield branch, flags
    elif op in REPEAT_OPS:
        yield av[2], flags
    elif op in (_c.ASSERT, _c.ASSERT_NOT):
        yield av[1], flags
    elif op is _c.GROUPREF_EXISTS:
        yield av[1], flags
        if av[2]:
            yield av[2], flags
    elif ATOMIC_GROUP is not None and op is ATOMIC_GROUP:
        yield av, flags


def _single_char_source(op: Any, av: Any) -> Optional[str]:
    if op is _c.LITERAL:
        return re.escape(chr(av))
    if op is _c.NOT_LITERAL:
        return "[^" + re.escape(chr(av)) + "]"
    if op is _c.ANY:
        return "."
    parts = []
    for item_op, item_av in av:
        if item_op is _c.NEGATE:
            parts.insert(0, "^")
        elif item_op is _c.LITERAL:
            parts.append(re.escape(chr(item_av)))
        elif item_op is _c.RANGE:
            parts.append(re.escape(chr(item_av[0])) + "-" + re.escape(chr(item_av[1])))
        elif item_op is _c.CATEGORY and item_av in CATEGORIES:
            parts.append(CATEGORIES[item_av])
        else:
            return None
    return "[" + "".join(parts) + "]"


def _leading_literal(pattern: Any) -> str:
    text = ""
    for op, av in pattern:
        if op is _c.LITERAL:
            text += chr(av)
        elif op is _c.AT and not text:
            continue
        else:
            break
    return text


def has_unbounded_repeat(pattern: Any) -> bool:
    for op, av in pattern:
        if op in REPEAT_OPS and av[1] >= UNBOUNDED:
            return True
        if any(has_unbounded_repeat(child) for child, _ in _children(op, av, 0)):
            return True
    return False


_SETUP = r"""
import gc, json, re, sys, time
spec = json.loads(sys.stdin.readline())
pattern = spec["pattern"].encode("latin-1") if spec["bytes"] else spec["pattern"]
rx = re.compile(pattern, spec["flags"])
if spec["mode"] == "finditer":
    def call(value):
        for _ in rx.finditer(value):
            pass
else:
    call = getattr(rx, spec["mode"])
def text(prefix, pump, suffix, count):
    value = prefix + pump * count + suffix
    return value.encode("latin-1") if spec["bytes"] else value
gc.disable()
"""

_SCREEN = (
    _SETUP
    + r"""
def best(value, clock=time.perf_counter):
    started = clock(); call(value); elapsed = clock() - started
    if elapsed < 0.05:
        started = clock(); call(value); elapsed = min(elapsed, clock() - started)
    return elapsed
for index, (prefix, pump, suffix, count) in enumerate(spec["attacks"]):
    print("start", index, flush=True)
    full = best(text(prefix, pump, suffix, count))
    if full >= spec["min_seconds"]:
        half = best(text(prefix, pump, suffix, max(1, count // 2)))
        if full >= spec["min_ratio"] * half:
            print("hit", index, flush=True)
            break
print("done", flush=True)
"""
)

_TIME = (
    _SETUP
    + r"""
value = text(spec["prefix"], spec["pump"], spec["suffix"], spec["count"])
started = time.process_time(); call(value); elapsed = time.process_time() - started
if elapsed < 0.05:
    for _ in range(2):
        started = time.process_time(); call(value); elapsed = min(elapsed, time.process_time() - started)
print(elapsed)
"""
)


def _spec(regex: Regex, **extra: Any) -> str:
    pattern = regex.pattern.decode("latin-1") if isinstance(regex.pattern, bytes) else regex.pattern
    return json.dumps(
        {"pattern": pattern, "bytes": isinstance(regex.pattern, bytes), "flags": regex.flags, "mode": regex.mode}
        | extra
    )


def screen(regex: Regex, attacks: list[Attack], start: int = 0) -> Optional[int]:
    """Return the index of the first attack from start whose time grows superlinearly at a small size."""
    payload = [[a.prefix, a.pump, a.suffix, a.count(SCREEN_LENGTH)] for a in attacks[start:]]
    spec = _spec(regex, attacks=payload, min_seconds=SCREEN_MIN_SECONDS, min_ratio=SCREEN_MIN_RATIO)
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", _SCREEN],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(spec.encode() + b"\n")
    process.stdin.close()
    try:
        index = _read_screen(process.stdout.fileno())
        return None if index is None else start + index
    finally:
        process.kill()
        process.wait()


def _read_screen(fd: int) -> Optional[int]:
    """Follow the screening child's progress; an attack that stops its output is a hit."""
    started: Optional[int] = None
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            if not selector.select(timeout=PROBE_TIMEOUT):
                return started
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                return None
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                word, *rest = line.split()
                if word == b"done":
                    return None
                if word == b"hit":
                    return int(rest[0])
                started = int(rest[0])


def _time(regex: Regex, attack: Attack, count: int) -> Optional[float]:
    spec = _spec(regex, prefix=attack.prefix, pump=attack.pump, suffix=attack.suffix, count=count)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _TIME],
            input=spec + "\n",
            capture_output=True,
            text=True,
            timeout=CONFIRM_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None
    return float(result.stdout) if result.returncode == 0 else None


def confirm(regex: Regex, attack: Attack) -> Optional[Finding]:
    """Measure how the time grows with the input length, and return a finding if superlinear."""
    points: list[tuple[int, float]] = []
    length = CONFIRM_START_LENGTH
    while length <= CONFIRM_MAX_LENGTH:
        elapsed = _time(regex, attack, attack.count(length))
        if elapsed is None:
            if not points:
                return _confirm_exponential(regex, attack)
            again = _time(regex, attack, attack.count(points[-1][0]))
            if again is None or again >= CONFIRM_TARGET_SECONDS:
                return None
            growth = f"superlinear (doubling the input to {length:,} chars exceeded {CONFIRM_TIMEOUT:.0f} s)"
            return Finding(regex, attack, growth, tuple(points))
        points.append((length, elapsed))
        if elapsed >= CONFIRM_TARGET_SECONDS:
            break
        length *= 2
    usable = [(n, t) for n, t in points if t >= CONFIRM_MIN_SECONDS]
    if len(usable) < 2:
        return None
    (short, short_time), (long, long_time) = usable[-2:]
    exponent = _exponent(short, short_time, long, long_time)
    if exponent < MIN_EXPONENT:
        return None
    short_again, long_again = _time(regex, attack, attack.count(short)), _time(regex, attack, attack.count(long))
    if short_again is None or long_again is None or short_again <= 0:
        return None
    exponent = min(exponent, _exponent(short, short_again, long, long_again))
    if exponent < MIN_EXPONENT:
        return None
    name = "quadratic" if exponent < 2.5 else "cubic" if exponent < 3.5 else "polynomial"
    return Finding(regex, attack, f"{name} (time grows as n**{exponent:.1f})", tuple(points))


def _confirm_exponential(regex: Regex, attack: Attack) -> Optional[Finding]:
    points: list[tuple[int, float]] = []
    for count in range(2, 64, 2):
        elapsed = _time(regex, attack, count)
        if elapsed is None:
            break
        points.append((count, elapsed))
        if elapsed >= CONFIRM_TARGET_SECONDS:
            break
    usable = [(n, t) for n, t in points if t >= CONFIRM_MIN_SECONDS]
    if len(usable) < 2:
        return None
    (short, short_time), (long, long_time) = usable[-2:]
    ratio = (long_time / short_time) ** (1 / (long - short))
    if ratio < MIN_RATIO_PER_PUMP:
        return None
    lengths = tuple((len(attack.prefix) + len(attack.pump) * n + len(attack.suffix), t) for n, t in points)
    return Finding(regex, attack, f"exponential (time grows {ratio:.1f}x per repetition)", lengths)


def _exponent(short: int, short_time: float, long: int, long_time: float) -> float:
    return math.log(long_time / short_time) / math.log(long / short)


def analyze(regex: Regex) -> Optional[Finding]:
    try:
        analysis = _Analysis(regex)
    except (re.error, RecursionError, OverflowError, ValueError):
        return None
    if not has_unbounded_repeat(analysis.tree):
        return None
    attacks = analysis.attacks()
    start = 0
    for _ in range(MAX_CANDIDATES):
        index = screen(regex, attacks, start)
        if index is None:
            return None
        finding = confirm(regex, attacks[index])
        if finding is not None:
            return finding
        start = index + 1
    return None


def format_finding(finding: Finding) -> str:
    regex, attack = finding.regex, finding.attack
    names = ("IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "ASCII")
    flags = " | ".join(f"re.{name}" for name in names if regex.flags & getattr(re, name)) or "none"
    timings = ", ".join(f"{length:,} chars {seconds:.3f} s" for length, seconds in finding.points)
    count = attack.count(finding.points[-1][0])
    text = f"({attack.prefix!r} + {attack.pump!r} * {count} + {attack.suffix!r})"
    if isinstance(regex.pattern, bytes):
        text += ".encode('latin-1')"
    call = "list(rx.finditer(s))" if regex.mode == "finditer" else f"rx.{regex.mode}(s)"
    method = "every match of re.finditer, as sub, findall and split do" if regex.mode == "finditer" else regex.mode
    repro = (
        f"import re, time; rx = re.compile({regex.pattern!r}, {regex.flags}); s = {text}; "
        f"t = time.perf_counter(); {call}; print(time.perf_counter() - t)"
    )
    return "\n".join(
        [
            f"{regex.path}:{regex.line}: {finding.growth}, with {method}",
            f"    pattern: {regex.pattern!r}",
            f"    flags:   {flags}",
            f"    input:   {attack.describe()}",
            f"    timings: {timings}",
            f"    repro:   python3 -c {shlex.quote(repro)}",
        ]
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", default=list(DEFAULT_PATHS), help="paths relative to --root")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="regexes timed in parallel")
    parser.add_argument("--verbose", action="store_true", help="list the calls whose pattern is not resolved")
    args = parser.parse_args(argv)

    started = time.monotonic()
    regexes, unresolved = collect_regexes(args.root, args.paths)
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        findings = [finding for finding in executor.map(analyze, regexes) if finding is not None]

    if args.verbose:
        for location in unresolved:
            print(f"{location}: pattern or flags not resolved, not checked", file=sys.stderr)
    for finding in findings:
        print(format_finding(finding) + "\n", file=sys.stderr)
    print(
        f"Checked {len(regexes)} regexes in {time.monotonic() - started:.0f} s, "
        f"skipped {len(unresolved)} calls whose pattern is not resolved: {len(findings)} superlinear.",
        file=sys.stderr,
    )
    if findings:
        print(
            "Rewrite each regex above so that no two parts can match the same text and no failing "
            "attempt rescans what an earlier one scanned, and add a test that times its input.",
            file=sys.stderr,
        )
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
