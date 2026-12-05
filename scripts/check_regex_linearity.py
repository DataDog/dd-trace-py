#!/usr/bin/env python3
"""Fail if a regex in ddtrace takes superlinear time, after reproducing it.

CPython's re backtracks: when two parts of a pattern can match the same text, or when re.search
retries a long failing attempt from every position, the time can grow quadratically,
cubically or exponentially with the input length. This check collects every regex whose pattern
and flags it can resolve from the source (literals, concatenations, f-strings, module
constants, joins, comprehensions and flags), builds attack inputs from the pattern's own parse
tree, and times them in subprocesses.

Patterns and flags are never guessed: what the check cannot resolve is skipped. Times are CPU
times of fresh subprocesses, and noise only ever adds time, so each size keeps its smallest time
over repeated timings. A regex fails the check only when, over at least three input sizes ending
at a quarter of a second, the time grows at least as n**1.5 and superlinearly at every step,
after timing them again at least once; or when it grows exponentially with each repetition; or
when growing the input turns a fast run into a timeout twice. An input that reaches the maximum
length without getting slow is linear. Each report gives the input that reproduces it and a
command to run it.

Each regex is timed the way the code calls it: match, fullmatch or a single search, or every
match of finditer for sub, findall, finditer and split. A sub, subn or split limited to one match
is a single search, and a method given a constant endpos of at most 16 reads too little text to
matter and is not timed. A compiled regex is timed with fullmatch when the code calls it with
fullmatch, plus the costliest other method it is called with, and with finditer when it is used
in a way the check cannot follow (stored in a container or on another object, passed along, or
only used from another module), since a compiled pattern can be passed anywhere. That is the
costliest method but fullmatch, so such a regex can be reported although the code only calls it
with match. A use that may not run as timed is also listed as unresolved, while the regex's other
uses are timed: a method given arguments through * or **, which is not timed; a method from a
pos other than 0, since text before pos can change what a lookbehind sees: a match or fullmatch
from there is not timed, and a search, findall or finditer is timed from the start; and a match
or fullmatch kept to be called later (anywhere but the builtin filter or map over one iterable),
which is timed from the start, as an ordinary call is.

A regex bound to a name, or to an attribute of self or cls, is listed as unresolved instead when
a use could read another binding: the name or attribute is bound more than once in the module,
or an attribute is read through anything but its class or self or cls in that class's own body.
Calls that pass arguments with * or **, or whose pattern, flags or function name is bound in
several ways, are listed as unresolved, and re.DEBUG is ignored. A loop variable stands for each
item only where the call runs once per item: in the first statement of a for loop or the element
of a list or set comprehension with one for clause and no filter, outside any branch. A list
bound to a name is only used when it holds no list itself, the name is the only target of its
assignment, and every read of the name is a loop or comprehension over it, a str or bytes join
of it, or the builtin map over it, since anything else could change it. A name bound to a tuple
holding a list is never used either, nor a name bound to a generator or map, which a read can
exhaust. A generator or map is never formatted as a list, and a % or .format is not evaluated
when it has a width or precision of four digits or more, or when the .format reads an attribute
or item of its arguments. The check reads one module at a time: calls and changes made by other
modules are not seen. Regexes under a vendor or _vendor directory are third-party code and are
skipped.

An error of the check itself skips the file, call or regex it happened on, which is reported,
and never fails the check: only a superlinear regex does. So that it cannot exhaust memory or
time either, a value of more than 16,384 characters or items, a module whose resolved values
exceed a million, a pattern of more than 4,096 characters, and a call that takes more than
100,000 evaluations and visited items to resolve are left unresolved, and a regex whose pattern
names more than 256 distinct characters, or that would get more than 20,000 attack inputs, is
not timed. A run that reaches its time limit of 480 s kills its timing children, reports the
findings measured so far, lists what it did not check, and fails only if it found one; each
child also ends itself a minute after that limit.

Run: scripts/lint regex-linearity [paths...]
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import importlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import string
import subprocess
import sys
import threading
import time
import traceback
from typing import Any
from typing import Callable
from typing import Iterable
from typing import Optional
from typing import Union


_PARSER = "re._parser" if sys.version_info >= (3, 11) else "sre_parse"
_CONSTANTS = "re._constants" if sys.version_info >= (3, 11) else "sre_constants"
sre_parse = importlib.import_module(_PARSER)
sre_constants = importlib.import_module(_CONSTANTS)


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
MATCH_LIMITS = {"sub": ("count", 3), "subn": ("count", 3), "split": ("maxsplit", 2)}
ENDPOS_METHODS = frozenset({"match", "fullmatch", "search", "findall", "finditer"})
SHORT_ENDPOS = 16
MAX_SIZE = 16_384
MAX_PATTERN = 4_096
MAX_STEPS = 100_000
MAX_ATTACKS = 20_000
MAX_DISTINCT = 256
MAX_CACHED = 1_048_576
TIME_LIMIT = 480
UNTIMED = "untimed"
UNRESOLVED = "unresolved"
INTERNAL_ERROR = "internal error"
NOT_READ = "not read before the time limit"
NOT_TIMED = "not timed before the time limit"
NOT_FULLY_READ = "not fully read before the time limit"
TYPE_FLAGS = int(re.ASCII | re.LOCALE | re.UNICODE)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
ALWAYS_EVALUATED = (
    ast.Expr,
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.NamedExpr,
    ast.Call,
    ast.keyword,
    ast.Attribute,
    ast.Subscript,
    ast.BinOp,
    ast.UnaryOp,
    ast.Tuple,
    ast.List,
    ast.Starred,
    ast.JoinedStr,
    ast.FormattedValue,
)
MODE_COST = {"match": 0, "fullmatch": 0, "search": 1, "finditer": 2}

ALPHABET = (
    "ax0A _-./:;,=#\"'\\|*+?()[]{}<>@&%$!~^`\n\t\r\x0b\x0c\x00"
    "bcdefghijklmnopqrstuvwyzBCDEFGHIJKLMNOPQRSTUVWXYZ123456789"
    "\x1c\x85\xa0\xe9\xdf\u0130\u0663\u2028\u212a\u3000"
)
SUFFIXES = ("", "\x00", "!", "x", " ", "\n", "\nx", "x\n", "x\n\n", "\n\n")
UNBOUNDED = 64
WITNESSES = 3
WITNESS_LENGTH = 48
SEGMENTS = 24
OPENERS = 6

SCREEN_LENGTH = 8192
SCREEN_MIN_SECONDS = 0.001
SCREEN_MIN_RATIO = 2.5
PROBE_TIMEOUT = 5.0
CONFIRM_START_LENGTH = 512
CONFIRM_MAX_LENGTH = 1 << 21
CONFIRM_TARGET_SECONDS = 0.25
CONFIRM_START_SECONDS = CONFIRM_TARGET_SECONDS / 16
CONFIRM_MIN_SECONDS = 0.002
CONFIRM_TIMEOUT = 10.0
CONFIRM_STEP = 2**0.5
QUICK_TIMEOUT = 2.0
SMALL_COUNT = 64
MIN_POINTS = 3
FIT_POINTS = 4
CONSECUTIVE_POINTS = 6
SPACING = 1.3
PLAUSIBLE_EXPONENT = 1.3
MIN_EXPONENT = 1.5
MIN_STEP_EXPONENT = 1.2
RETIME_ROUNDS = 3
LINEAR_POINTS = 4
LINEAR_STEP_EXPONENT = 1.15
MIN_RATIO_PER_PUMP = 1.3
MIN_STEP_RATIO = 1.15
MAX_CANDIDATES = 8
FAILED = -1.0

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
    repro_count: int


class _Module:
    """Resolve the constant values and regex calls of one module."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        self.re_names = {"re"}
        self.from_re: dict[str, Optional[str]] = {}
        self.assignments: dict[str, list[Optional[ast.expr]]] = {}
        self._resolved: dict[str, Any] = {}
        self.steps = 0
        self._cached = 0
        self._named_loads: dict[str, list[ast.AST]] = {}
        for node in ast.walk(tree):
            name = _name_of(node) if isinstance(getattr(node, "ctx", None), ast.Load) else None
            if name is not None:
                self._named_loads.setdefault(name, []).append(node)
        self._resolving: set[str] = set()
        assigned: set[ast.AST] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    key = _key(target)
                    if key is not None:
                        self._assign(key, node.value)
                        assigned.add(target)
                        if isinstance(target, ast.Name) and self._owner_class(target) is not None:
                            self._assign("." + target.id, node.value)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "re":
                        self.re_names.add(alias.asname or "re")
                    else:
                        self._assign(alias.asname or alias.name.split(".")[0], None)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module == "re" and node.level == 0:
                        name = alias.asname or alias.name
                        self.from_re[name] = alias.name if self.from_re.get(name, alias.name) == alias.name else None
                    else:
                        self._assign(alias.asname or alias.name, None)
            elif isinstance(node, ast.arg):
                self._assign(node.arg, None)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                self._assign(node.name, None)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._assign(node.name, None)
            elif type(node).__name__ in ("MatchAs", "MatchStar", "MatchMapping"):
                captured = getattr(node, "rest" if type(node).__name__ == "MatchMapping" else "name", None)
                if captured:
                    self._assign(captured, None)
            elif isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)) and node not in assigned:
                key = _key(node)
                if key is not None:
                    self._assign(key, None)

    def _assign(self, name: str, value: Optional[ast.expr]) -> None:
        self.assignments.setdefault(name, []).append(value)

    def re_function(self, func: ast.expr) -> Optional[str]:
        name = self._re_name(func)
        return name if name in RE_FUNCTIONS else None

    def lost_re_function(self, func: ast.expr) -> bool:
        """Whether func names a re function through an import of re that is also bound another way."""
        if isinstance(func, ast.Name):
            original = self.from_re.get(func.id, "")
            return original is None or original in RE_FUNCTIONS
        return isinstance(func, ast.Attribute) and _base(func) in self.re_names and func.attr in RE_FUNCTIONS

    def _re_name(self, node: ast.expr) -> Optional[str]:
        base = _base(node)
        if isinstance(node, ast.Attribute) and base in self.re_names and base not in self.assignments:
            return node.attr
        if isinstance(node, ast.Name) and node.id not in self.assignments:
            return self.from_re.get(node.id)
        return None

    def values(self, node: ast.expr) -> list[Any]:
        """Every value node can take, or [] when one of them is unknown."""
        if isinstance(node, ast.Name):
            for target, iterable, loop in self._enclosing_loops(node):
                if node.id == target.id:
                    if not self._every_item(node, loop):
                        return []
                    items = self.value(iterable)
                    return list(items) if isinstance(items, (list, tuple)) else []
        value = self.value(node)
        return [] if value is _UNKNOWN else [value]

    def _every_item(self, node: ast.Name, loop: ast.AST) -> bool:
        """Whether node is evaluated once for every item of loop, holding that item.

        It must be the element of a list or set comprehension with one for clause and no filter, or
        in the first statement of a for loop where no walrus rebinds it and that no break, return or
        raise ends early except under an if testing the call itself, and evaluated whenever that
        statement or element is: in the test of an if, the first operand of and or or, or a part of an
        expression that is always evaluated.
        """
        generators: list[ast.comprehension] = getattr(loop, "generators", [])
        if not isinstance(loop, (ast.For, ast.ListComp, ast.SetComp)) or len(generators) > 1:
            return False
        if any(generator.ifs for generator in generators):
            return False
        child: ast.AST = node
        parent = self.parents.get(node)
        while parent is not None and parent is not loop:
            if isinstance(parent, ast.If) and child is parent.test:
                pass
            elif isinstance(parent, ast.BoolOp) and child is parent.values[0]:
                pass
            elif not isinstance(parent, ALWAYS_EVALUATED):
                return False
            child, parent = parent, self.parents.get(parent)
        if isinstance(loop, ast.For):
            rebound = any(isinstance(n, ast.NamedExpr) and _name_of(n.target) == node.id for n in ast.walk(child))
            exits = any(self._leaves(jump, loop, node) for statement in loop.body for jump in ast.walk(statement))
            return child is loop.body[0] and not rebound and not exits
        return parent is loop

    def _leaves(self, jump: ast.AST, loop: ast.For, node: ast.AST) -> bool:
        """Whether jump is a break, return or raise that ends loop before its last item, which only
        input can decide when an if whose test holds node guards it.
        """
        if not isinstance(jump, (ast.Break, ast.Return, ast.Raise)):
            return False
        child: ast.AST = jump
        parent = self.parents.get(jump)
        while parent is not None and parent is not loop:
            if isinstance(parent, (*FUNCTIONS, ast.ClassDef)):
                return False
            if isinstance(jump, ast.Break) and isinstance(parent, (ast.For, ast.AsyncFor, ast.While)):
                if any(child is statement for statement in parent.body):
                    return False
            if isinstance(parent, ast.If) and any(n is node for n in ast.walk(parent.test)):
                return False
            child, parent = parent, self.parents.get(parent)
        return parent is loop

    def _enclosing_loops(self, node: ast.AST) -> Iterable[tuple[ast.Name, ast.expr, ast.AST]]:
        child, parent = node, self.parents.get(node)
        while parent is not None:
            generators: list[ast.comprehension] = getattr(parent, "generators", [])
            for generator in generators:
                if isinstance(generator.target, ast.Name) and child is not generator.iter:
                    yield generator.target, generator.iter, parent
            if isinstance(parent, ast.For) and isinstance(parent.target, ast.Name) and child is not parent.iter:
                yield parent.target, parent.iter, parent
            child, parent = parent, self.parents.get(parent)

    def value(self, node: Optional[ast.expr], depth: int = 0, env: Optional[dict[str, Any]] = None) -> Any:
        """The value of node, or _UNKNOWN. A value larger than MAX_SIZE is unknown, and a call whose
        resolution takes more than MAX_STEPS evaluations and visited items raises _OutOfSteps.
        """
        self._charge(1)
        value = self._value(node, depth, env)
        return _UNKNOWN if value is not _UNKNOWN and self._measure(value) > MAX_SIZE else value

    def _charge(self, steps: int) -> None:
        self.steps += steps
        if self.steps > MAX_STEPS:
            raise _OutOfSteps

    def _measure(self, value: Any) -> int:
        size, visits = _size(value)
        self._charge(visits)
        return size

    def _value(self, node: Optional[ast.expr], depth: int, env: Optional[dict[str, Any]]) -> Any:
        if node is None or depth > 25:
            return _UNKNOWN
        env = env or {}
        if isinstance(node, ast.Constant):
            value = node.value
            return value if isinstance(value, (str, bytes, int)) and not isinstance(value, bool) else _UNKNOWN
        if isinstance(node, ast.JoinedStr):
            return self._fstring(node, depth, env)
        if isinstance(node, ast.BinOp):
            left, right = self.value(node.left, depth + 1, env), self.value(node.right, depth + 1, env)
            if isinstance(node.op, ast.Mod) and not self._small_format(left, right, "%"):
                return _UNKNOWN
            return _binary(node.op, left, right)
        if isinstance(node, (ast.Tuple, ast.List)):
            items = [self.value(item, depth + 1, env) for item in node.elts]
            if any(item is _UNKNOWN for item in items):
                return _UNKNOWN
            return tuple(items) if isinstance(node, ast.Tuple) else items
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, (ast.Name, ast.Attribute)):
            re_name = self._re_name(node)
            if re_name is not None:
                return _re_flag(re_name)
            if isinstance(node, ast.Attribute) or node.id in self.from_re:
                return _UNKNOWN
            return self._lookup(node.id, depth)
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
        return "".join(parts) if sum(map(len, parts)) <= MAX_SIZE else _UNKNOWN

    def _lookup(self, name: str, depth: int) -> Any:
        if name in self._resolved:
            return self._resolved[name]
        if name in self._resolving:
            return _UNKNOWN
        self._resolving.add(name)
        try:
            values: list[Any] = []
            for expr in self.assignments.get(name, [None]):
                value = self.value(expr, depth + 1)
                if value is _UNKNOWN:
                    values = []
                    break
                if not any(_same(other, value) for other in values):
                    values.append(value)
                    if len(values) > 1:
                        break
            value = values[0] if len(values) == 1 else _UNKNOWN
            if _holds_iterator(value) or (
                _mutable(value) and (any(_mutable(item) for item in value) or not self._read_in_place(name))
            ):
                value = _UNKNOWN
            if value is not _UNKNOWN:
                self._cached += self._measure(value)
                if self._cached > MAX_CACHED:
                    value = _UNKNOWN
        finally:
            self._resolving.discard(name)
        self._resolved[name] = value
        return value

    def _read_in_place(self, name: str) -> bool:
        """Whether name is the only target of its assignment and every load of it only reads its list."""
        for expr in self.assignments.get(name, []):
            parent = self.parents.get(expr) if expr is not None else None
            if isinstance(parent, ast.Assign) and len(parent.targets) > 1:
                return False
        for node in self._loads(name, lambda node: isinstance(node, ast.Name)):
            parent = self.parents.get(node)
            if isinstance(parent, (ast.For, ast.comprehension)) and parent.iter is node:
                continue
            if isinstance(parent, ast.Call) and node in parent.args and not parent.keywords:
                func = parent.func
                if isinstance(func, ast.Attribute) and func.attr == "join" and len(parent.args) == 1:
                    if isinstance(self.value(func.value), (str, bytes)):
                        continue
                if self._builtin_map(func) and parent.args[1:] == [node]:
                    continue
            return False
        return True

    def _comprehension(self, node: Union[ast.ListComp, ast.GeneratorExp], depth: int, env: dict[str, Any]) -> Any:
        if len(node.generators) != 1:
            return _UNKNOWN
        generator = node.generators[0]
        items = self.value(generator.iter, depth + 1, env)
        if generator.ifs or not isinstance(items, (list, tuple)):
            return _UNKNOWN
        result = []
        for item in items:
            bound = _bind(generator.target, item)
            if bound is None:
                return _UNKNOWN
            element = self.value(node.elt, depth + 1, {**env, **bound})
            if element is _UNKNOWN:
                return _UNKNOWN
            result.append(element)
        return _Iterated(result) if isinstance(node, ast.GeneratorExp) else result

    def _call(self, node: ast.Call, depth: int, env: dict[str, Any]) -> Any:
        func = node.func
        if node.keywords:
            return _UNKNOWN
        if self._builtin_map(func) and len(node.args) == 2:
            items = self.value(node.args[1], depth + 1, env)
            if self._re_name(node.args[0]) == "escape" and isinstance(items, (list, tuple)):
                escaped = [_escape(item) for item in items]
                return _UNKNOWN if any(item is _UNKNOWN for item in escaped) else _Iterated(escaped)
            return _UNKNOWN
        args = [self.value(arg, depth + 1, env) for arg in node.args]
        if any(arg is _UNKNOWN for arg in args):
            return _UNKNOWN
        if self._re_name(func) == "escape":
            return _escape(args[0]) if len(args) == 1 else _UNKNOWN
        if not isinstance(func, ast.Attribute):
            return _UNKNOWN
        base = self.value(func.value, depth + 1, env)
        if (
            func.attr == "join"
            and isinstance(base, (str, bytes))
            and len(args) == 1
            and isinstance(args[0], (list, tuple))
        ):
            items = args[0]
            if all(type(item) is type(base) for item in items):
                size = len(base) * max(len(items) - 1, 0) + sum(map(len, items))
                return base.join(items) if size <= MAX_SIZE else _UNKNOWN
        if func.attr == "format" and isinstance(base, str) and self._small_format(base, args, "{"):
            try:
                if _reads_fields(base):
                    return _UNKNOWN
                return base.format(*args)
            except Exception:
                return _UNKNOWN
        return _UNKNOWN

    def _small_format(self, template: Any, args: Any, field: str) -> bool:
        """Whether formatting template with args stays within MAX_SIZE and shows no generator or map
        as a list: widths and precisions of at most three digits, in the template or as arguments,
        and each field, which starts with field, at most four times the largest argument plus quotes.
        """
        if not isinstance(template, (str, bytes)) or args is _UNKNOWN:
            return False
        text = template.decode("latin-1") if isinstance(template, bytes) else template
        items = args if isinstance(args, (list, tuple)) else [args]
        if _holds_iterator(args) or re.search(r"\d{4}", text):
            return False
        if any(isinstance(item, int) and abs(item) >= 1_000 for item in items):
            return False
        largest = max((self._measure(item) for item in items), default=0)
        return len(text) + text.count(field) * max(1_000, 4 * largest + 2) <= MAX_SIZE

    def _builtin_map(self, func: ast.expr) -> bool:
        return isinstance(func, ast.Name) and func.id == "map" and "map" not in self.assignments

    def mode(self, function: str, call: ast.Call, method: bool = False) -> str:
        """How to time a call.

        A sub, subn or split limited to one match runs a single search, and a pattern method given a
        constant endpos of at most SHORT_ENDPOS reads too little text to matter, so it is UNTIMED.
        """
        if method and function in ENDPOS_METHODS:
            node = call.args[2] if len(call.args) > 2 else _keyword(call, "endpos")
            end = self.value(node)
            if isinstance(end, int) and end <= SHORT_ENDPOS:
                return UNTIMED
        if function in MATCH_LIMITS:
            keyword, position = MATCH_LIMITS[function]
            position -= 1 if method else 0
            node = call.args[position] if len(call.args) > position else _keyword(call, keyword)
            limit = self.value(node)
            if isinstance(limit, int) and limit == 1:
                return "search"
        return _mode(function)

    def _method_modes(self, node: ast.AST) -> Optional[set[str]]:
        """How to time a pattern node read as node.method: called there, or kept to be called later.

        UNRESOLVED is among them when the call may not run as timed. A pos other than 0 lets the
        pattern see text before pos, which the attack inputs do not model: a match or fullmatch from
        there is not timed, and a search, findall or finditer is timed from the start, which covers
        the later starts unless an earlier match or a lookbehind changes what happens there. A match
        or fullmatch kept to be called later may be given a pos, so it is timed from the start too.
        """
        method = self.parents.get(node)
        if not isinstance(method, ast.Attribute) or method.attr not in PATTERN_METHODS:
            return None
        use = self.parents.get(method)
        if isinstance(use, ast.Call) and use.func is method:
            if any(keyword.arg is None for keyword in use.keywords) or any(
                isinstance(a, ast.Starred) for a in use.args
            ):
                return {UNRESOLVED}
            mode = self.mode(method.attr, use, method=True)
            start = use.args[1] if len(use.args) > 1 else _keyword(use, "pos")
            if mode == UNTIMED or method.attr not in ENDPOS_METHODS or start is None or self.value(start) == 0:
                return {mode}
            return {UNRESOLVED} if method.attr in ANCHORED_MODES else {mode, UNRESOLVED}
        mode = _mode(method.attr)
        if method.attr in ANCHORED_MODES and not self._called_per_item(method, use):
            return {mode, UNRESOLVED}
        return {mode}

    def _called_per_item(self, method: ast.Attribute, use: Optional[ast.AST]) -> bool:
        """Whether method is handed to the builtin filter, or map over one iterable, which call it with one item."""
        if not isinstance(use, ast.Call) or use.keywords or len(use.args) != 2 or use.args[0] is not method:
            return False
        if isinstance(use.args[1], ast.Starred):
            return False
        func = use.func
        return isinstance(func, ast.Name) and func.id in ("filter", "map") and func.id not in self.assignments

    def modes_of_compiled(self, call: ast.Call) -> Optional[set[str]]:
        """The methods to time a compiled regex with, or None when a use could read another binding.

        fullmatch when it is called, and the costliest other method it is called with; finditer when
        it is stored where the check cannot follow it, or has no use in its module. UNRESOLVED is among
        them when a use may not run as timed: see _method_modes.
        """
        direct = self._method_modes(call)
        if direct is not None:
            return direct - {UNTIMED}
        parent = self.parents.get(call)
        target: Optional[ast.expr] = None
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
            target = parent.targets[0]
        elif isinstance(parent, ast.AnnAssign):
            target = parent.target
        if target is None or not (isinstance(target, ast.Name) or _base(target) in ("self", "cls")):
            return {"finditer"}
        uses = self._uses(target)
        if uses is None:
            return None
        if not uses:
            return {"finditer"}
        methods = set().union(*(self._method_modes(use) or {"finditer"} for use in uses)) - {UNTIMED}
        timed = methods - {UNRESOLVED}
        if timed <= ANCHORED_MODES:
            return methods
        unanchored = max(timed - {"fullmatch"}, key=MODE_COST.__getitem__)
        return {unanchored} | (methods & {"fullmatch", UNRESOLVED})

    def _uses(self, target: ast.expr) -> Optional[list[ast.AST]]:
        """The loads of what target binds, or None when one could read another binding.

        A name or attribute bound more than once in the module is ambiguous, and so is an attribute
        read through anything but its class, or self or cls as the first parameter of its methods.
        """
        key = _key(target)
        if key is None or key in self.re_names or key in self.from_re or len(self.assignments.get(key, [])) != 1:
            return None
        uses: list[ast.AST] = []
        if isinstance(target, ast.Name):
            uses = self._loads(target.id, lambda node: isinstance(node, ast.Name))
            owner = self._owner_class(target)
            if owner is None:
                return uses
            key = "." + target.id
            if len(self.assignments.get(key, [])) != 1:
                return None
        else:
            base = _base(target)
            owner = self._receiver_class(target, base) if base in ("self", "cls") else None
            if owner is None:
                return None
        attributes = self._loads(key[1:], lambda node: isinstance(node, ast.Attribute))
        if not all(self._reads_owner(node, owner) for node in attributes):
            return None
        return uses + attributes

    def _reads_owner(self, node: ast.AST, owner: ast.ClassDef) -> bool:
        """Whether an attribute load reads owner's attribute: through its name, bound only by the class,
        or through self or cls as the receiver of one of its methods.
        """
        base = _base(node)
        if base == owner.name:
            return len(self.assignments.get(owner.name, [])) == 1
        return base in ("self", "cls") and self._receiver_class(node, base) is owner

    def _receiver_class(self, node: ast.AST, name: str) -> Optional[ast.ClassDef]:
        """The class whose instance or class name stands for where node reads it, if any.

        The nearest function binding name must be a method defined in that class's body, not a
        staticmethod, with name as its first parameter: only then is name the receiver.
        """
        function = self.parents.get(node)
        while function is not None and not (isinstance(function, FUNCTIONS) and name in _parameters(function)):
            if isinstance(function, ast.ClassDef):
                return None
            function = self.parents.get(function)
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        owner = self.parents.get(function)
        positional = function.args.posonlyargs + function.args.args
        if not isinstance(owner, ast.ClassDef) or not positional or positional[0].arg != name:
            return None
        if any(_name_of(decorator) == "staticmethod" for decorator in function.decorator_list):
            return None
        return owner

    def _loads(self, name: str, accept: Callable[[ast.AST], bool]) -> list[ast.AST]:
        return [node for node in self._named_loads.get(name, []) if accept(node)]

    def _owner_class(self, node: ast.AST) -> Optional[ast.ClassDef]:
        """The class whose body binds node, if node is not inside a function of its own."""
        parent = self.parents.get(node)
        while parent is not None and not isinstance(parent, (ast.ClassDef, *FUNCTIONS)):
            parent = self.parents.get(parent)
        return parent if isinstance(parent, ast.ClassDef) else None


def _mutable(value: Any) -> bool:
    return isinstance(value, list) or (isinstance(value, tuple) and any(_mutable(item) for item in value))


class _Iterated(list[Any]):
    """The items of a generator or map, which a loop or a join reads but formatting does not."""


def _holds_iterator(value: Any) -> bool:
    return isinstance(value, _Iterated) or (
        isinstance(value, (list, tuple)) and any(_holds_iterator(item) for item in value)
    )


def _size(value: Any) -> tuple[int, int]:
    """The characters and items in value, counted until they pass MAX_SIZE, and the items visited."""
    total, visits, stack = 0, 0, [value]
    while stack and total <= MAX_SIZE:
        item = stack.pop()
        visits += 1
        if isinstance(item, (str, bytes)):
            total += len(item)
        elif isinstance(item, (list, tuple)):
            total += len(item)
            stack.extend(item)
        else:
            total += 1
    return total, visits


class _TooLarge(Exception):
    """A regex would take too long to analyze: too many distinct characters, or attack inputs."""


class _OutOfSteps(Exception):
    """Resolving one call took more than MAX_STEPS evaluations."""


def _reads_fields(template: str) -> bool:
    """Whether str.format would read attributes or items of its arguments, or nest a field."""
    return any(
        any(mark in (field or "") + (spec or "") for mark in ".[{")
        for _, field, spec, _ in string.Formatter().parse(template)
    )


def _same(left: Any, right: Any) -> bool:
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return bool(left == right)


def _parameters(function: Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda]) -> set[str]:
    arguments = function.args
    names = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
    return {argument.arg for argument in names if argument is not None}


def _key(node: ast.AST) -> Optional[str]:
    """The binding key of a name, or of an attribute, which only class bodies and attributes bind."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return "." + node.attr
    return None


def _base(node: ast.AST) -> Optional[str]:
    return node.value.id if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) else None


def _name_of(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _bind(target: ast.expr, value: Any) -> Optional[dict[str, Any]]:
    if isinstance(target, ast.Name):
        return {target.id: value}
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (list, tuple))
        and len(value) == len(target.elts)
    ):
        bound: dict[str, Any] = {}
        for item, item_value in zip(target.elts, value):
            inner = _bind(item, item_value)
            if inner is None:
                return None
            bound.update(inner)
        return bound
    return None


def _keyword(call: ast.Call, name: str) -> Optional[ast.expr]:
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _mode(function: str) -> str:
    return function if function in ("match", "fullmatch", "search") else "finditer"


def _re_flag(name: str) -> Any:
    flag = getattr(re, name, None)
    return flag if isinstance(flag, re.RegexFlag) else _UNKNOWN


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
            return left + right if len(left) + len(right) <= MAX_SIZE else _UNKNOWN
        if isinstance(op, ast.BitOr) and isinstance(left, int) and isinstance(right, int):
            return left | right
        if isinstance(op, ast.Mod) and isinstance(left, (str, bytes)):
            return left % right
    except Exception:
        return _UNKNOWN
    return _UNKNOWN


def collect_regexes(root: Path, paths: Iterable[str], deadline: float = math.inf) -> tuple[list[Regex], list[str]]:
    """Return the regexes found under paths, and the locations of calls the check cannot resolve.

    A location followed by INTERNAL_ERROR and the error is a file or call skipped on an error of the
    check itself. Files not read by deadline, a time.monotonic() value, are listed as NOT_READ, and
    one whose reading it interrupts as NOT_FULLY_READ.
    """
    regexes: list[Regex] = []
    unresolved: list[str] = []
    for path in paths:
        base = root / path
        try:
            files = [base] if base.is_file() else sorted(base.rglob("*.py"))
        except Exception as error:
            unresolved.append(_internal_error(path, error))
            continue
        for file in files:
            try:
                relative = file.relative_to(root)
            except ValueError as error:
                unresolved.append(_internal_error(file.as_posix(), error))
                continue
            if EXCLUDED_DIRECTORIES.intersection(relative.parts):
                continue
            if time.monotonic() > deadline:
                unresolved.append(f"{relative.as_posix()}: {NOT_READ}")
                continue
            try:
                tree = ast.parse(file.read_bytes())
            except (SyntaxError, ValueError):
                continue
            except Exception as error:
                unresolved.append(_internal_error(relative.as_posix(), error))
                continue
            try:
                found, missing = _collect_module(tree, relative.as_posix(), deadline)
            except Exception as error:
                found, missing = [], [_internal_error(relative.as_posix(), error)]
            regexes.extend(found)
            unresolved.extend(missing)
    return regexes, unresolved


def _internal_error(location: str, error: Exception) -> str:
    return f"{location}: {INTERNAL_ERROR} ({type(error).__name__}: {error})"


def _collect_module(tree: ast.Module, path: str, deadline: float = math.inf) -> tuple[list[Regex], list[str]]:
    module = _Module(tree)
    regexes: list[Regex] = []
    unresolved: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if time.monotonic() > deadline:
            unresolved.append(f"{path}: {NOT_FULLY_READ}")
            break
        module.steps = 0
        try:
            found, missed = _collect_call(module, node, path)
        except _OutOfSteps:
            found, missed = [], True
        except Exception as error:
            unresolved.append(_internal_error(f"{path}:{node.lineno}", error))
            continue
        regexes.extend(found)
        if missed:
            unresolved.append(f"{path}:{node.lineno}")
    return regexes, unresolved


def _collect_call(module: _Module, node: ast.Call, path: str) -> tuple[list[Regex], bool]:
    """The regexes a call runs, and whether it also runs some the check cannot resolve."""
    function = module.re_function(node.func)
    if function is None:
        return [], module.lost_re_function(node.func)
    keywords = {keyword.arg: keyword.value for keyword in node.keywords}
    expanded = None in keywords or any(isinstance(arg, ast.Starred) for arg in node.args)
    pattern_node = node.args[0] if node.args else keywords.get("pattern")
    position = RE_FUNCTIONS[function]
    flags_node = node.args[position] if len(node.args) > position else keywords.get("flags")
    try:
        patterns = module.values(pattern_node) if pattern_node is not None else []
        flags = module.value(flags_node) if flags_node is not None else 0
    except RecursionError:
        patterns, flags = [], _UNKNOWN
    if expanded or not patterns or not isinstance(flags, int):
        return [], True
    if not all(isinstance(p, (str, bytes)) and len(p) <= MAX_PATTERN for p in patterns):
        return [], True
    flags = int(flags) & ~int(re.DEBUG)
    modes = module.modes_of_compiled(node) if function == "compile" else {module.mode(function, node)}
    if modes is None:
        return [], True
    timed = sorted(modes - {UNRESOLVED})
    regexes = [Regex(path, node.lineno, pattern, flags, mode) for pattern in dict.fromkeys(patterns) for mode in timed]
    return regexes, UNRESOLVED in modes


class _Analysis:
    """Attack inputs built from a pattern's parse tree.

    Each attack repeats a pump string that some part of the pattern can match, after a prefix
    that reaches that part and before a suffix that makes the match fail. Pumps are the texts a
    repeated subpattern matches, the same with its last character replaced by the delimiter just
    before or after the repeat (an escaped quote, for instance), the literal that follows a
    repeat, the text matched between two repeats alone or followed by a literal from elsewhere in
    the pattern, and the pattern's characters. Suffixes are fixed failing endings, plus one
    character of each class that none of those endings belongs to, so that a final negated class
    such as [^.]+$ can still fail. A newline doesn't count, since $ accepts one before it.
    Characters are represented by one per class of characters that every character set of the
    pattern treats alike, drawn from a fixed alphabet and the pattern's own characters.
    """

    def __init__(self, regex: Regex) -> None:
        self.is_bytes = isinstance(regex.pattern, bytes)
        pattern: Any = regex.pattern
        self.tree = sre_parse.parse(pattern, regex.flags)
        self._members: dict[tuple[str, int], frozenset[str]] = {}
        self.literals: list[str] = []
        self._set_chars: list[str] = []
        self.repeats: list[tuple[Any, int, str, str]] = []
        self.segments: list[str] = []
        self.openers: list[str] = []
        flags = self.tree.state.flags
        self._collect_literals(self.tree)
        distinct = len(set(self.literals + self._set_chars))
        if distinct > MAX_DISTINCT:
            raise _TooLarge(f"{distinct:,} distinct characters, more than {MAX_DISTINCT:,}")
        self._collect_single(self.tree, flags)
        sets = list(self._members.values())
        signatures: dict[tuple[bool, ...], str] = {}
        endings: dict[tuple[bool, ...], str] = {}
        for char in self._alphabet():
            signature = tuple(char in members for members in sets)
            signatures.setdefault(signature, char)
            if char != "\n":
                endings.setdefault(signature, char)
        self.representatives = list(signatures.values())
        covered = {tuple(c in members for members in sets) for c in SUFFIXES if len(c) == 1 and c != "\n"}
        self.suffixes = list(SUFFIXES) + [c for s, c in endings.items() if s not in covered]
        self._collect_repeats(self.tree, flags, "")

    def _alphabet(self) -> list[str]:
        chars = self.literals + list(ALPHABET) + self._set_chars
        return [c for c in dict.fromkeys(chars) if not self.is_bytes or ord(c) < 256]

    def _collect_literals(self, pattern: Any) -> None:
        for op, av in pattern:
            if op is _c.LITERAL:
                self.literals.append(chr(av))
            elif op is _c.NOT_LITERAL:
                self._set_chars.append(chr(av))
            elif op is _c.IN:
                for item_op, item_av in av:
                    if item_op is _c.LITERAL:
                        self._set_chars.append(chr(item_av))
                    elif item_op is _c.RANGE:
                        self._set_chars += [chr(item_av[0]), chr(item_av[1])]
            for child, _ in _children(op, av, 0):
                self._collect_literals(child)

    def _collect_single(self, pattern: Any, flags: int) -> None:
        for op, av in pattern:
            if op in SINGLE_CHAR_OPS:
                self._member(op, av, flags)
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
            return self._witnesses(av[-1], _scoped_flags(flags, av))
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
        literal_chars = list(dict.fromkeys(self.literals))[:4]
        chars = self.representatives[:8]
        pairs: list[tuple[str, str]] = []
        for item, flags, prefix, following in self.repeats:
            witnesses = [w for w in self._witnesses(item, flags) if w]
            delimiters = dict.fromkeys(prefix[-1:] + following[:1])
            pumps = [w[:-1] + d for w in witnesses if len(w) > 1 for d in delimiters]
            if following:
                pumps += [following] + [w + following for w in witnesses[:2]]
            for pump in witnesses + pumps:
                for start in dict.fromkeys(("", prefix, *chars[:1])):
                    pairs.append((start, pump))
        pumps = chars + self.segments + [chars[0] + s for s in self.segments if chars]
        openers = list(dict.fromkeys(self.openers + self.segments))[:OPENERS]
        pumps += [a + "x" + b for a in openers for b in literal_chars + openers if not b.startswith(a)]
        pairs += [("", pump) for pump in pumps]
        unique = list(dict.fromkeys(pairs))
        if len(unique) * len(self.suffixes) > MAX_ATTACKS:
            raise _TooLarge(f"{len(unique) * len(self.suffixes):,} attack inputs, more than {MAX_ATTACKS:,}")
        attacks = (Attack(start, pump, end) for start, pump in unique for end in self.suffixes)
        return [a for a in attacks if not self.is_bytes or all(ord(c) < 256 for c in a.prefix + a.pump + a.suffix)]


def _scoped_flags(flags: int, av: Any) -> int:
    """The flags inside a (?flags:...) group: a type flag it adds replaces the inherited one, as in CPython."""
    if av[1] & TYPE_FLAGS:
        flags &= ~TYPE_FLAGS
    return int((flags | av[1]) & ~av[2])


def _children(op: Any, av: Any, flags: int) -> Iterable[tuple[Any, int]]:
    if op is _c.SUBPATTERN:
        yield av[-1], _scoped_flags(flags, av)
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
    parts: list[str] = []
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
import signal
if hasattr(signal, "alarm"):
    signal.alarm(spec["alarm"])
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
def best(value, runs, enough):
    elapsed = None
    for _ in range(runs):
        started = time.process_time(); call(value); took = time.process_time() - started
        elapsed = took if elapsed is None else min(elapsed, took)
        if took >= enough:
            break
    return elapsed
gc.disable()
"""

_SCREEN = (
    _SETUP
    + r"""
def quick(prefix, pump, suffix, count):
    full = best(text(prefix, pump, suffix, count), 1, 0)
    if full < spec["min_seconds"]:
        return False
    return full >= spec["min_ratio"] * best(text(prefix, pump, suffix, max(1, count // 2)), 1, 0)
def careful(prefix, pump, suffix, count):
    half, full, double = (best(text(prefix, pump, suffix, max(1, n)), 5, 0.05) for n in (count // 2, count, 2 * count))
    return full >= spec["min_seconds"] and full >= spec["min_ratio"] * half and double >= spec["min_ratio"] * full
for index, (prefix, pump, suffix, count) in enumerate(spec["attacks"]):
    print("start", index, flush=True)
    if quick(prefix, pump, suffix, count) and careful(prefix, pump, suffix, count):
        print("hit", index, flush=True)
        break
print("done", flush=True)
"""
)

_TIME = (
    _SETUP
    + r"""
print(best(text(spec["prefix"], spec["pump"], spec["suffix"], spec["count"]), 3, 0.5))
"""
)


def _spec(regex: Regex, **extra: Any) -> str:
    pattern = regex.pattern.decode("latin-1") if isinstance(regex.pattern, bytes) else regex.pattern
    return json.dumps(
        {
            "pattern": pattern,
            "bytes": isinstance(regex.pattern, bytes),
            "flags": regex.flags,
            "mode": regex.mode,
            "alarm": _alarm(getattr(_WORKER, "run", None)),
        }
        | extra
    )


def screen(regex: Regex, attacks: list[Attack], start: int = 0) -> Optional[int]:
    """Return the index of the first attack from start whose CPU time grows superlinearly at a small size.

    A quick doubling check selects suspects; a suspect is a hit only when the time also grows by the
    same ratio over two doublings, each size timed up to five times.
    """
    payload = [[a.prefix, a.pump, a.suffix, a.count(SCREEN_LENGTH)] for a in attacks[start:]]
    spec = _spec(regex, attacks=payload, min_seconds=SCREEN_MIN_SECONDS, min_ratio=SCREEN_MIN_RATIO)
    process = _start_child(_SCREEN, bufsize=0)
    assert process.stdin is not None and process.stdout is not None
    try:
        process.stdin.write(spec.encode() + b"\n")
        process.stdin.close()
        try:
            index = _read_screen(process.stdout.fileno())
        except EOFError:
            process.wait()
            raise _ChildFailed(f"a screening child exited with status {process.returncode}") from None
        return None if index is None else start + index
    finally:
        _end_child(process)


class _Run:
    """The timing children of one run, which a stop kills and prevents from starting again.

    Each child also ends itself a minute after deadline, a time.monotonic() value, so that none
    outlives a run that was killed. A CPU-time limit would do the same, but it made timing several
    times slower on Linux.
    """

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.stopped = threading.Event()
        self.children: set[subprocess.Popen[bytes]] = set()
        self.lock = threading.Lock()

    def stop(self) -> None:
        with self.lock:
            self.stopped.set()
            for process in self.children:
                process.kill()


class _Stopped(Exception):
    """The run reached its time limit, so no child starts."""


class _ChildFailed(Exception):
    """A timing child exited before it finished."""


def _alarm(run: Optional[_Run]) -> int:
    """Seconds until a child of run, or of no run, ends itself: a minute past the deadline."""
    deadline = run.deadline if run is not None else time.monotonic() + TIME_LIMIT
    return math.ceil(min(max(deadline - time.monotonic(), 0.0) + 60, 2**31 - 1))


_WORKER = threading.local()


def _start_child(code: str, bufsize: int = -1) -> subprocess.Popen[bytes]:
    """Start a timing child, registered with the run of the calling worker thread, if any."""
    run: Optional[_Run] = getattr(_WORKER, "run", None)
    if run is None:
        return _popen(code, bufsize)
    with run.lock:
        if run.stopped.is_set():
            raise _Stopped
        process = _popen(code, bufsize)
        run.children.add(process)
    return process


def _popen(code: str, bufsize: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-I", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=bufsize,
    )


def _end_child(process: subprocess.Popen[bytes]) -> None:
    process.kill()
    process.wait()
    run: Optional[_Run] = getattr(_WORKER, "run", None)
    if run is not None:
        with run.lock:
            run.children.discard(process)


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
                raise EOFError
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                word, *rest = line.split()
                if word == b"done":
                    return None
                if word == b"hit":
                    return int(rest[0])
                started = int(rest[0])


def _time(regex: Regex, attack: Attack, count: int, timeout: Optional[float] = None) -> Optional[float]:
    """The smallest CPU time of up to three runs on count repetitions.

    None means the subprocess timed out, FAILED that it exited with an error.
    """
    spec = _spec(regex, prefix=attack.prefix, pump=attack.pump, suffix=attack.suffix, count=count)
    process = _start_child(_TIME)
    try:
        output, _ = process.communicate((spec + "\n").encode(), timeout=CONFIRM_TIMEOUT if timeout is None else timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        _end_child(process)
    return float(output) if process.returncode == 0 else FAILED


def _length(attack: Attack, count: int) -> int:
    return len(attack.prefix) + len(attack.pump) * count + len(attack.suffix)


def _series(regex: Regex, attack: Attack) -> tuple[list[tuple[int, float]], Optional[int]]:
    """CPU times for growing repetition counts, and the count that timed out, if any.

    The series starts from a count whose time is well below the target, halving the starting
    count when it is too slow, then grows by about sqrt(2) per step, or by one repetition while the
    count is small, until the target time is reached. It stops without a timeout and without
    reaching the target when the input would exceed the maximum length, when a run fails, or as
    soon as the last few steps grew linearly.
    """
    count = attack.count(CONFIRM_START_LENGTH)
    elapsed = _time(regex, attack, count, QUICK_TIMEOUT)
    while (elapsed is None or elapsed >= CONFIRM_START_SECONDS) and count > 1:
        count = max(1, count // 2)
        elapsed = _time(regex, attack, count, QUICK_TIMEOUT)
    if elapsed is None or elapsed == FAILED or elapsed >= CONFIRM_START_SECONDS:
        return [], None
    points = [(count, elapsed)]
    while elapsed < CONFIRM_TARGET_SECONDS:
        count = count + 1 if count < SMALL_COUNT else int(count * CONFIRM_STEP)
        if _length(attack, count) > CONFIRM_MAX_LENGTH:
            break
        timed = _time(regex, attack, count)
        if timed is None:
            return points, count
        if timed == FAILED:
            break
        elapsed = timed
        points.append((count, elapsed))
        spaced = _spaced([(n, t) for n, t in points if t >= CONFIRM_MIN_SECONDS])[-LINEAR_POINTS:]
        if len(spaced) == LINEAR_POINTS and max(_step_exponents(spaced)) < LINEAR_STEP_EXPONENT:
            break
    return points, None


def confirm(regex: Regex, attack: Attack) -> Optional[Finding]:
    """Measure how the CPU time grows with the number of repetitions, and return a finding if superlinear.

    Noise only ever adds time, so points that do not show a clear growth yet are timed again, keeping
    the smallest time of each, for a few rounds; a finding needs at least one such round.
    """
    points, timed_out = _series(regex, attack)
    if timed_out is not None:
        last_count, last_time = points[-1]
        again = _time(regex, attack, last_count)
        if again is None or again == FAILED or again >= CONFIRM_TARGET_SECONDS:
            return None
        if _time(regex, attack, timed_out) is not None:
            return None
        growth = (
            f"superlinear (going from {_length(attack, last_count):,} to {_length(attack, timed_out):,} chars "
            f"took the time from {last_time:.3f} s to over {CONFIRM_TIMEOUT:.0f} s)"
        )
        return Finding(regex, attack, growth, tuple((_length(attack, n), t) for n, t in points), timed_out)
    if not points or points[-1][1] < CONFIRM_TARGET_SECONDS:
        return None
    usable = [(n, t) for n, t in points if t >= CONFIRM_MIN_SECONDS]
    if len(usable) < MIN_POINTS or not _plausible(usable):
        return None
    run, spaced = _windows(usable)
    best = dict(run + spaced)
    for _ in range(RETIME_ROUNDS):
        for count in best:
            timed = _time(regex, attack, count)
            if timed is not None and timed > 0:
                best[count] = min(best[count], timed)
        verdict = _growth(sorted(best.items()))
        if verdict is not None:
            timings = tuple((_length(attack, n), best.get(n, t)) for n, t in points)
            return Finding(regex, attack, verdict, timings, points[-1][0])
    return None


def _growth(points: list[tuple[int, float]]) -> Optional[str]:
    """Describe the growth, or None unless it is superlinear at every step.

    Exponential growth is read on the last consecutive counts, polynomial growth on the last points
    at least SPACING apart.
    """
    run, spaced = _windows(points)
    if len(run) >= MIN_POINTS:
        logs = [math.log(t) for _, t in run]
        ratio = math.exp((logs[-1] - logs[0]) / (run[-1][0] - run[0][0]))
        if ratio >= MIN_RATIO_PER_PUMP and min(math.exp(b - a) for a, b in zip(logs, logs[1:])) >= MIN_STEP_RATIO:
            return f"exponential (time grows {ratio:.1f}x per repetition)"
    if len(spaced) < MIN_POINTS:
        return None
    exponent = _fitted_exponent(spaced)
    if exponent < MIN_EXPONENT or min(_step_exponents(spaced)) < MIN_STEP_EXPONENT:
        return None
    return f"polynomial (time grows as n**{exponent:.1f})"


def _windows(points: list[tuple[int, float]]) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """The points the verdict reads: the last consecutive counts, and the last points SPACING apart."""
    return _consecutive(points)[-CONSECUTIVE_POINTS:], _spaced(points)[-FIT_POINTS:]


def _plausible(points: list[tuple[int, float]]) -> bool:
    """Whether the points suggest a superlinear growth worth timing again."""
    run = _consecutive(points)
    if len(run) >= MIN_POINTS and (run[-1][1] / run[0][1]) ** (1 / (run[-1][0] - run[0][0])) >= MIN_STEP_RATIO:
        return True
    return _fitted_exponent(_spaced(points)) >= PLAUSIBLE_EXPONENT


def _consecutive(points: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """The last run of points whose counts follow each other one by one."""
    run = points[-1:]
    for point in reversed(points[:-1]):
        if point[0] != run[0][0] - 1:
            break
        run.insert(0, point)
    return run


def _spaced(points: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """The points, from the last one back, whose counts grow by at least SPACING from one to the next."""
    kept = points[-1:]
    for point in reversed(points[:-1]):
        if point[0] * SPACING <= kept[0][0]:
            kept.insert(0, point)
    return kept


def _fitted_exponent(points: list[tuple[int, float]]) -> float:
    if len(points) < 2:
        return 0.0
    sizes = [math.log(n) for n, _ in points]
    logs = [math.log(t) for _, t in points]
    mean_size, mean_log = sum(sizes) / len(sizes), sum(logs) / len(logs)
    spread = sum((s - mean_size) ** 2 for s in sizes)
    return sum((s - mean_size) * (lg - mean_log) for s, lg in zip(sizes, logs)) / spread


def _step_exponents(points: list[tuple[int, float]]) -> list[float]:
    return [math.log(tb / ta) / math.log(nb / na) for (na, ta), (nb, tb) in zip(points, points[1:])]


def analyze(regex: Regex) -> Optional[Finding]:
    re.compile(regex.pattern, regex.flags)
    analysis = _Analysis(regex)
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
    text = f"({attack.prefix!r} + {attack.pump!r} * {finding.repro_count} + {attack.suffix!r})"
    if isinstance(regex.pattern, bytes):
        text += ".encode('latin-1')"
    call = "list(rx.finditer(s))" if regex.mode == "finditer" else f"rx.{regex.mode}(s)"
    method = "every match of re.finditer, as sub, findall and split do" if regex.mode == "finditer" else regex.mode
    repro = (
        f"import re, time; rx = re.compile({regex.pattern!r}, {regex.flags}); s = {text}; "
        f"t = time.process_time(); {call}; print(time.process_time() - t)"
    )
    return "\n".join(
        [
            f"{regex.path}:{regex.line}: {finding.growth}, with {method}",
            f"    pattern: {regex.pattern!r}",
            f"    flags:   {flags}",
            f"    input:   {attack.describe()}",
            f"    timings: {timings} (CPU time)",
            f"    repro:   python3 -c {shlex.quote(repro)}",
        ]
    )


def main(argv: Optional[list[str]] = None) -> int:
    """Run the check. It fails only on a superlinear regex: an error of the check itself is reported and passes."""
    try:
        return _run(argv)
    except Exception:
        print(traceback.format_exc(), file=sys.stderr)
        print(f"The regex linearity check stopped on an {INTERNAL_ERROR} and checked nothing.", file=sys.stderr)
        return 0


def _analyze(regex: Regex) -> tuple[Optional[Finding], Optional[str]]:
    try:
        return analyze(regex), None
    except re.error as error:
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        return None, f"{regex.path}:{regex.line}: does not compile on Python {version} ({error})"
    except _TooLarge as error:
        return None, f"{regex.path}:{regex.line}: {error}"
    except Exception as error:
        return None, _internal_error(f"{regex.path}:{regex.line}", error)


def _run(argv: Optional[list[str]]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", default=list(DEFAULT_PATHS), help="paths relative to --root")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="regexes timed in parallel")
    parser.add_argument("--verbose", action="store_true", help="list the calls the check cannot resolve")
    parser.add_argument("--time-limit", type=float, default=TIME_LIMIT, help="seconds after which the check stops")
    args = parser.parse_args(argv)

    started = time.monotonic()
    deadline = started + args.time_limit
    regexes, unresolved = collect_regexes(args.root, args.paths, deadline)
    results, missed = _analyze_all(regexes, args.jobs, deadline)
    findings = [finding for finding, _ in results if finding is not None]
    try:
        unresolved += [f"{regex.path}:{regex.line}: {NOT_TIMED}" for regex in missed]
        _report(results, unresolved, findings, time.monotonic() - started, args)
    except Exception:
        print(traceback.format_exc(), file=sys.stderr)
        for finding in findings:
            print(f"{finding.regex.path}:{finding.regex.line}: {finding.growth}", file=sys.stderr)
    return 1 if findings else 0


def _analyze_all(
    regexes: list[Regex], jobs: int, deadline: float
) -> tuple[list[tuple[Optional[Finding], Optional[str]]], list[Regex]]:
    """Analyze regexes on jobs daemon threads until deadline: the results, and the regexes not analyzed.

    At the deadline the children still running are killed and no new one starts; the threads left
    are daemons, so they do not hold the process.
    """
    results: dict[int, tuple[Optional[Finding], Optional[str]]] = {}
    queue = list(range(len(regexes)))
    lock = threading.Lock()
    finished = threading.Event()
    run = _Run(deadline)

    def work() -> None:
        _WORKER.run = run
        while not run.stopped.is_set():
            with lock:
                if not queue:
                    return
                index = queue.pop(0)
            result = _analyze(regexes[index])
            with lock:
                if not run.stopped.is_set():
                    results[index] = result
                if len(results) == len(regexes):
                    finished.set()

    if regexes:
        for _ in range(max(1, jobs)):
            threading.Thread(target=work, daemon=True).start()
        finished.wait(min(max(0.0, deadline - time.monotonic()), threading.TIMEOUT_MAX))
    with lock:
        if len(results) < len(regexes):
            run.stop()
        done = [results[index] for index in sorted(results)]
        missed = [regex for index, regex in enumerate(regexes) if index not in results]
    return done, missed


def _report(
    results: list[tuple[Optional[Finding], Optional[str]]],
    unresolved: list[str],
    findings: list[Finding],
    elapsed: float,
    args: argparse.Namespace,
) -> None:
    stopped = [
        location for location in unresolved if any(note in location for note in (NOT_READ, NOT_FULLY_READ, NOT_TIMED))
    ]
    errors = [location for location in unresolved if INTERNAL_ERROR in location] + stopped
    errors += [error for _, error in results if error is not None]
    skipped = [location for location in unresolved if location not in errors]
    if args.verbose:
        for location in skipped:
            print(f"{location}: not resolved, not checked", file=sys.stderr)
    for error in errors:
        print(f"{error}, not checked", file=sys.stderr)
    if stopped:
        print(f"Stopped at the time limit of {args.time_limit:g} s.", file=sys.stderr)
    for finding in findings:
        print(format_finding(finding) + "\n", file=sys.stderr)
    checked = sum(1 for _, error in results if error is None)
    print(
        f"Checked {checked} regexes in {elapsed:.0f} s, "
        f"skipped {len(skipped)} calls it cannot resolve: {len(findings)} superlinear.",
        file=sys.stderr,
    )
    if errors:
        print(f"{len(errors)} more not checked, listed above.", file=sys.stderr)
    if findings:
        print(
            "Rewrite each regex above so that no two parts can match the same text and no failing "
            "attempt rescans what an earlier one scanned, and add a test that times its input.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    sys.exit(main())
