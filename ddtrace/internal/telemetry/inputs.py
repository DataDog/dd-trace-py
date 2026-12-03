"""Resolve telemetry's library identity and error attribution from its first-party entry point.

The declaring distribution supplies the name and version without importing the provider. The provider
supplies is_library_code and integration_of, loaded when the exception hook is installed.
"""

from typing import TYPE_CHECKING
from typing import Callable
from typing import NamedTuple
from typing import Optional

from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.entry_points import first_party_entry_points
from ddtrace.internal.utils.semver import pep440_to_semver


if TYPE_CHECKING:
    from importlib.metadata import EntryPoint


log = get_logger(__name__)
_GROUP = "ddtrace_internal.library"


class Library(NamedTuple):
    """The library telemetry reports for."""

    name: str
    version: str
    product_version: str


class _Attribution(NamedTuple):
    is_library_code: Callable[[str], bool]
    integration_of: Callable[[str], Optional[str]]


_UNKNOWN_LIBRARY = Library("", "0.0.0", "0.0.0")
_NO_ATTRIBUTION = _Attribution(lambda _: False, lambda _: None)
_library_provider: Optional[tuple[Library, Optional["EntryPoint"]]] = None
_attribution: Optional[_Attribution] = None


def _find_library_provider() -> tuple[Library, Optional["EntryPoint"]]:
    global _library_provider

    if _library_provider is None:
        try:
            candidates = first_party_entry_points(_GROUP)
        except Exception:
            log.debug("Failed to look up the %s entry points", _GROUP, exc_info=True)
            candidates = []

        for entry_point, dist in candidates:
            try:
                metadata = dist.metadata
                name = metadata["Name"] if "Name" in metadata else None
                version = metadata["Version"] if "Version" in metadata else None
                if not name or not version:
                    raise ValueError("Library metadata requires Name and Version")
                library = Library(name, version, pep440_to_semver(version))
            except Exception:
                log.debug("Invalid library metadata for %s", entry_point.name, exc_info=True)
                continue
            _library_provider = library, entry_point
            break
        else:
            _library_provider = _UNKNOWN_LIBRARY, None
    return _library_provider


def get_library() -> Library:
    """Return the library identity without importing the provider."""
    return _find_library_provider()[0]


def _get_attribution() -> _Attribution:
    global _attribution

    if _attribution is None:
        _, entry_point = _find_library_provider()
        attribution = _NO_ATTRIBUTION
        if entry_point is not None:
            try:
                provider = entry_point.load()
                attribution = _Attribution(provider.is_library_code, provider.integration_of)
            except Exception:
                log.debug("Failed to load the %s entry point %s", _GROUP, entry_point.value, exc_info=True)
        _attribution = attribution
    return _attribution


def load_attribution() -> None:
    """Load the provider while the library is importing, so it is available if that import fails."""
    _get_attribution()


def is_library_code(filename: str) -> bool:
    """Return whether filename belongs to the library."""
    return _get_attribution().is_library_code(filename)


def get_integration(filename: str) -> Optional[str]:
    """Return the name of the integration the library says filename belongs to, or None."""
    return _get_attribution().integration_of(filename)
