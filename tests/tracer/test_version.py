import importlib
import importlib.metadata
import sys
import types
from unittest import mock

import ddtrace.version


def test_version_matches_package_metadata():
    """Source checkouts have no baked _static_version.py: the metadata scan resolves the version."""
    assert ddtrace.version.__version__ == importlib.metadata.version("ddtrace")


def test_version_prefers_baked_static_version():
    """A wheel-baked _static_version module wins over the importlib.metadata scan."""
    fake = types.ModuleType("ddtrace._static_version")
    fake.__version__ = "9.9.9"
    with mock.patch.dict(sys.modules, {"ddtrace._static_version": fake}):
        importlib.reload(ddtrace.version)
        try:
            assert ddtrace.version.__version__ == "9.9.9"
        finally:
            importlib.reload(ddtrace.version)
