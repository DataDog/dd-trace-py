"""Maintain a separate module for the version to avoid circular imports."""

__all__ = ["__version__"]

try:
    # Wheels carry a static version baked at build time; use it and never pay the
    # importlib.metadata scan at import. Source checkouts and editable installs do
    # not have the file and resolve the version from package metadata instead.
    from ._static_version import __version__ as _baked_version

    __version__: str = _baked_version
except ImportError:
    import importlib.metadata

    try:
        __version__ = importlib.metadata.version("ddtrace")
    except Exception:
        try:
            _distributions = importlib.metadata.packages_distributions().get(__package__ or __name__)
            __version__ = importlib.metadata.version(_distributions[0] if _distributions else "ddtrace")
        except Exception:
            __version__ = "0.0.0"
