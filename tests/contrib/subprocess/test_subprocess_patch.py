import pytest

from ddtrace.contrib.internal.subprocess.patch import _supported_versions
from ddtrace.contrib.internal.subprocess.patch import get_version


@pytest.mark.subprocess()
def test_patch_lifecycle() -> None:
    from subprocess import Popen

    from ddtrace.contrib.internal.subprocess.patch import patch
    from ddtrace.contrib.internal.subprocess.patch import unpatch
    from ddtrace.internal.settings.asm import config as asm_config
    from ddtrace.internal.utils.wrappers import iswrapped

    asm_config._asm_enabled = True
    asm_config._ep_enabled = True
    asm_config._load_modules = True

    # Access the wrappers without binding their descriptors so identity checks are stable.
    methods = vars(Popen)
    original_init = methods["__init__"]
    original_wait = methods["wait"]
    assert not iswrapped(original_init)
    assert not iswrapped(original_wait)

    patch()
    wrapped_init = methods["__init__"]
    wrapped_wait = methods["wait"]
    assert iswrapped(wrapped_init)
    assert iswrapped(wrapped_wait)
    patch()
    assert methods["__init__"] is wrapped_init
    assert methods["wait"] is wrapped_wait

    unpatch()
    assert methods["__init__"] is original_init
    assert methods["wait"] is original_wait

    patch()
    assert iswrapped(methods["__init__"])
    assert iswrapped(methods["wait"])
    unpatch()
    assert methods["__init__"] is original_init
    assert methods["wait"] is original_wait


def test_get_version() -> None:
    version = get_version()
    assert type(version) is str
    assert version == ""


def test_supported_versions() -> None:
    assert _supported_versions()["subprocess"]
