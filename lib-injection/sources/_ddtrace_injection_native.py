"""Check native package resolution before SSI imports the tracer."""

from __future__ import annotations

from importlib.machinery import EXTENSION_SUFFIXES
from importlib.machinery import ExtensionFileLoader
from importlib.machinery import ModuleSpec
from importlib.machinery import SourceFileLoader
from importlib.util import find_spec
from importlib.util import spec_from_loader
import os
import sys


_NATIVE_PACKAGE = "_ddtrace_native"
_NATIVE_EXTENSION = "_ddtrace_native._native"
_MISSING = "missing_native_dependency"
_INCOMPATIBLE = "incompatible_native_dependency"


def _find_extension(path: list[str]) -> ModuleSpec | None:
    if _NATIVE_EXTENSION in sys.modules:
        return find_spec(_NATIVE_EXTENSION)  # The cache lookup does not import the parent.

    # find_spec on an uncached dotted name imports its parent. Pass the validated
    # search path directly to the same finders that would handle the real import.
    spec: ModuleSpec | None
    for finder in sys.meta_path:
        find = getattr(finder, "find_spec", None)
        if find is not None:
            spec = find(_NATIVE_EXTENSION, path, None)
        elif sys.version_info < (3, 12):
            loader = getattr(finder, "find_module", lambda *_: None)(_NATIVE_EXTENSION, path)
            spec = spec_from_loader(_NATIVE_EXTENSION, loader) if loader is not None else None
        else:
            continue
        if spec is not None:
            return spec
    return None


class ValidatedNativeFinder:
    def __init__(self, package: ModuleSpec, extension: ModuleSpec) -> None:
        self._specs = {package.name: package, extension.name: extension}

    def find_spec(self, fullname: str, path: object = None, target: object = None) -> ModuleSpec | None:
        return self._specs.get(fullname)


def check_native_dependency(
    bundle_dir: str, site_packages: str
) -> tuple[ValidatedNativeFinder, None] | tuple[None, tuple[str, str]]:
    root = os.path.realpath(bundle_dir)
    package_dir = os.path.join(os.path.abspath(site_packages), _NATIVE_PACKAGE)
    expected = os.path.join(root, os.path.relpath(package_dir, bundle_dir))
    # OCI deduplicates files, not directories. Only this tree may supply the search path.
    if os.path.realpath(package_dir) != expected or os.path.commonpath((root, expected)) != root:
        return None, (_INCOMPATIBLE, "Invalid bundled native package directory %r" % package_dir)

    initializer = os.path.join(package_dir, "__init__.py")
    if os.path.commonpath((root, os.path.realpath(initializer))) != root:
        return None, (_INCOMPATIBLE, "Bundled native initializer points outside the artifact: %r" % initializer)
    if not os.path.isfile(initializer):
        return None, (_MISSING, "Bundled native initializer not found: %r" % initializer)

    try:
        cached_package = sys.modules.get(_NATIVE_PACKAGE)
        package = find_spec(_NATIVE_PACKAGE)
        if (
            package is None
            or package.name != _NATIVE_PACKAGE
            or type(package.loader) is not SourceFileLoader
            or package.loader.name != _NATIVE_PACKAGE
            or package.loader.path != package.origin
            or package.origin != initializer
            or list(package.submodule_search_locations or ()) != [package_dir]
            or (
                cached_package is not None
                and (
                    getattr(cached_package, "__path__", None) != [package_dir]
                    or getattr(cached_package, "__file__", None) != initializer
                )
            )
        ):
            return None, (_INCOMPATIBLE, "_ddtrace_native does not resolve to the bundled package %r" % package_dir)

        extension = _find_extension([package_dir])
    except (ImportError, ValueError) as exc:
        return None, (_INCOMPATIBLE, "Could not resolve bundled native dependency: %s" % exc)

    cached_extension = sys.modules.get(_NATIVE_EXTENSION)
    extension_files = [os.path.join(package_dir, "_native" + suffix) for suffix in EXTENSION_SUFFIXES]
    if (
        extension is None
        and _NATIVE_EXTENSION not in sys.modules
        and not any(os.path.lexists(path) for path in extension_files)
    ):
        return None, (_MISSING, "Bundled native extension not found in %r" % package_dir)
    if (
        extension is None
        or extension.name != _NATIVE_EXTENSION
        or type(extension.loader) is not ExtensionFileLoader
        or extension.loader.name != _NATIVE_EXTENSION
        or extension.loader.path != extension.origin
        or extension.origin is None
        or extension.origin not in extension_files
        or (cached_extension is not None and getattr(cached_extension, "__file__", None) != extension.origin)
        or os.path.commonpath((root, os.path.realpath(extension.origin))) != root
        or not os.path.isfile(extension.origin)
    ):
        return None, (
            _INCOMPATIBLE,
            "_ddtrace_native._native does not resolve to the bundled extension in %r" % package_dir,
        )
    return ValidatedNativeFinder(package, extension), None
