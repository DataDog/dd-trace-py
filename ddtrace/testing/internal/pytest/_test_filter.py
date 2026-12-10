"""Run only some of the tests of some test files, as ``--ddtrace-test-filter`` names them.

The option names a JSON file of the directory pytest runs in and, for each filtered test file, the test IDs the
session keeps or drops:

    {"dir": "/repo",
     "files": {"tests/test_x.py": {"keep": ["tests/test_x.py::test_a"]},
               "tests/test_y.py": {"drop": ["tests/test_y.py::TestC::test_m"]}}}

File paths are relative to "dir". An ID matches the test whose name in its file (the node ID after the first "::") is
the ID's, or a test under it: a parametrization of it (name + "[...]") or a method of a named class (name + "::...").
Unlike ``--deselect``, which compares node ID prefixes, "test_a" does not match "test_ab". IDs that match nothing are
ignored.

Only a session started in "dir" applies the filter, and so do its xdist workers; any other session that gets the
option, such as through PYTEST_ADDOPTS, ignores it. The option's path must be absolute. After filtering, the
filter's path + ".applied" is written.
"""

from __future__ import annotations

import json
import logging
import os
import typing as t

import pytest

from ddtrace.internal.logger import logger_name


log = logging.getLogger(logger_name(__name__))

TEST_FILTER_OPTION_DEST = "ddtrace-test-filter"

_F = t.TypeVar("_F", bound=t.Callable[..., t.Any])


def _tryfirst(function: _F) -> _F:
    """pytest.hookimpl(tryfirst=True), typed: the decorator keeps the hook's signature."""
    return t.cast(_F, pytest.hookimpl(tryfirst=True)(function))


def matches(name: str, names: t.AbstractSet[str]) -> bool:
    """Whether a test's name in its file, or a class or function it lies under, is in names."""
    if name in names:
        return True
    for i, char in enumerate(name):
        if char == "[":
            # Parameters end the name, and may hold "::" themselves.
            return name[:i] in names
        if char == ":" and name.startswith("::", i) and name[:i] in names:
            return True
    return False


def _name_in_file(nodeid: str) -> str:
    return nodeid.split("::", 1)[1] if "::" in nodeid else ""


def _relative(root: str, path: str) -> str:
    # Symlinks below root are not resolved: a symlink to a test file is a file of its own, as it is for pytest.
    return os.path.normpath(os.path.relpath(os.path.join(root, path), root))


def _absolute(root: str, path: str) -> str:
    # normcase: on Windows, drive letters and paths match whatever their case.
    return os.path.normcase(os.path.normpath(os.path.join(root, path)))


def _within(path: str, argument: str) -> bool:
    """Whether path is argument or lies under it; both absolute and normalized."""
    return path == argument or path.startswith(argument.rstrip(os.sep) + os.sep)


def _is_absolute(path: str) -> bool:
    # On Windows, a path such as \plans\filter.json has a root but no drive, so it depends on the current drive.
    return os.path.isabs(path) and (os.name != "nt" or bool(os.path.splitdrive(path)[0]))


def _is_string_list(value: t.Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _parse(data: t.Any) -> tuple[str, dict[str, tuple[bool, list[str]]]]:
    """The filter's directory and its rules by file, or ValueError for a file of another shape."""
    if not isinstance(data, dict) or not isinstance(data.get("dir"), str) or not isinstance(data.get("files"), dict):
        raise ValueError('expected an object with a "dir" string and a "files" object')
    # A relative directory would match whichever directory each pytest process starts in.
    if not _is_absolute(data["dir"]):
        raise ValueError(f'"dir" must be an absolute path, not {data["dir"]!r}')
    rules = {}
    for file, rule in data["files"].items():
        if not isinstance(rule, dict) or len(rule) != 1 or not ({"keep", "drop"} & rule.keys()):
            raise ValueError(f'the rule of {file!r} must be an object with one "keep" or "drop" list')
        keep = "keep" in rule
        ids = rule["keep" if keep else "drop"]
        if not _is_string_list(ids):
            raise ValueError(f"the test IDs of {file!r} must be a list of strings")
        rules[file] = (keep, ids)
    return data["dir"], rules


class TestFilter:
    """The tests of filtered test files that this session keeps or drops; see the module docstring."""

    __test__ = False

    def __init__(self, path: str, root: str, files: dict[str, tuple[bool, frozenset[str]]]) -> None:
        self.path = path
        self.root = root
        # Relative path of a filtered file -> (whether the names are the tests it keeps, names in the file).
        self.files = files

    @classmethod
    def load(cls, config: pytest.Config) -> t.Optional[TestFilter]:
        """The session's filter, or None without one or when the session did not start in the filter's directory."""
        path = config.getoption(TEST_FILTER_OPTION_DEST, None)
        if path is None:
            return None
        # A relative path would resolve elsewhere in a pytest session that a test starts in another directory.
        if not _is_absolute(path):
            raise pytest.UsageError(f"The test filter path must be absolute, not {path!r}")
        try:
            # Binary, so that the JSON decoder detects the encoding instead of using the locale's.
            with open(path, "rb") as f:
                directory, rules = _parse(json.load(f))
        except (OSError, ValueError) as e:
            raise pytest.UsageError(f"Cannot read the test filter {path}: {e}") from e

        root = str(config.invocation_params.dir)
        if os.path.realpath(root) != os.path.realpath(directory):
            log.debug("Ignoring the test filter %s of a session started in %s, not %s", path, directory, root)
            return None

        files = {
            _relative(root, file): (keep, frozenset(_name_in_file(i) for i in ids))
            for file, (keep, ids) in rules.items()
        }
        return cls(path, root, files)

    def check_arguments(self, args: t.Sequence[str]) -> None:
        """Refuse a run in which a filtered file is not among pytest's arguments, so its tests would run nowhere."""
        given = [_absolute(self.root, arg.split("::", 1)[0]) for arg in args]
        missing = sorted(
            file for file in self.files if not any(_within(_absolute(self.root, file), argument) for argument in given)
        )
        if missing:
            raise pytest.UsageError(
                f"The test filter {self.path} names files that are not among pytest's arguments: {', '.join(missing)}"
            )

    def apply(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        """Deselect the items the filter drops, and mark the filter applied."""
        relative_paths: dict[str, str] = {}
        selected, deselected = [], []
        for item in items:
            file = str(getattr(item, "path", None) or item.fspath)
            if file not in relative_paths:
                relative_paths[file] = _relative(self.root, file)
            rule = self.files.get(relative_paths[file])
            if rule is None:
                selected.append(item)
                continue
            keep, names = rule
            if matches(_name_in_file(item.nodeid), names) == keep:
                selected.append(item)
            else:
                deselected.append(item)
        if deselected:
            config.hook.pytest_deselected(items=deselected)
            items[:] = selected
        with open(self.path + ".applied", "w"):
            pass


class TestFilterPlugin:
    """Applies ``--ddtrace-test-filter`` whether or not Test Optimization runs in this session."""

    __test__ = False

    def __init__(self) -> None:
        self.test_filter: t.Optional[TestFilter] = None

    # tryfirst: refuse a filter before Test Optimization starts its session, in the xdist controller as in the workers.
    @_tryfirst
    def pytest_sessionstart(self, session: pytest.Session) -> None:
        self.test_filter = TestFilter.load(session.config)
        # Module names given with --pyargs aren't paths, so their files can't be checked here.
        if self.test_filter is not None and not session.config.getoption("pyargs", False):
            self.test_filter.check_arguments(session.config.args)

    # tryfirst: deselect before other plugins, such as Test Optimization, select among the items.
    @_tryfirst
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        if self.test_filter is not None:
            self.test_filter.apply(config, items)
