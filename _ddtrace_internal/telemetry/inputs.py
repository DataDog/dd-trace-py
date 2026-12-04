"""Resolve what telemetry reports for its library from the library's first-party entry point.

The declaring distribution supplies the name and version without importing the provider. The provider supplies
is_library_code and integration_of, and may supply the settings telemetry reports: configurations(),
dependency_metadata_enabled(), endpoint_collection_enabled() and endpoint_collection_limit(). A hook the provider
does not define keeps its default. The provider loads when telemetry first needs it; the hooks are called on each
use, so runtime changes to the settings behind them apply.


Extracted from dd-trace-py (``ddtrace/internal/telemetry/inputs.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Iterable
from typing import NamedTuple
from typing import Optional

from _ddtrace_internal.logger import get_logger
from _ddtrace_internal.utils.entry_points import first_party_entry_points
from _ddtrace_internal.utils.semver import pep440_to_semver


if TYPE_CHECKING:
    from importlib.metadata import EntryPoint


log = get_logger(__name__)
_GROUP = "ddtrace_internal.library"


class Library(NamedTuple):
    """The library telemetry reports for."""

    name: str
    version: str
    product_version: str


class _Provider(NamedTuple):
    is_library_code: Callable[[str], bool]
    integration_of: Callable[[str], Optional[str]]
    configurations: Callable[[], Iterable[Any]]
    dependency_metadata_enabled: Callable[[], Any]
    endpoint_collection_enabled: Callable[[], Any]
    endpoint_collection_limit: Callable[[], Any]


DEFAULT_ENDPOINT_COLLECTION_LIMIT = 300
_UNKNOWN_LIBRARY = Library("", "0.0.0", "0.0.0")
_NO_PROVIDER = _Provider(
    is_library_code=lambda _: False,
    integration_of=lambda _: None,
    configurations=lambda: (),
    dependency_metadata_enabled=lambda: False,
    endpoint_collection_enabled=lambda: True,
    endpoint_collection_limit=lambda: DEFAULT_ENDPOINT_COLLECTION_LIMIT,
)
_library_provider: Optional[tuple[Library, Optional["EntryPoint"]]] = None
_provider: Optional[_Provider] = None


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


def _get_provider() -> _Provider:
    global _provider

    if _provider is None:
        _, entry_point = _find_library_provider()
        hooks = _NO_PROVIDER
        if entry_point is not None:
            try:
                provider = entry_point.load()
                defined = {name: getattr(provider, name) for name in _Provider._fields if hasattr(provider, name)}
                hooks = _NO_PROVIDER._replace(**defined)
            except Exception:
                log.debug("Failed to load the %s entry point %s", _GROUP, entry_point.value, exc_info=True)
        _provider = hooks
    return _provider


def load_attribution() -> None:
    """Load the provider while the library is importing, so it is available if that import fails."""
    _get_provider()


def is_library_code(filename: str) -> bool:
    """Return whether filename belongs to the library."""
    return _get_provider().is_library_code(filename)


def get_integration(filename: str) -> Optional[str]:
    """Return the name of the integration the library says filename belongs to, or None."""
    return _get_provider().integration_of(filename)


def get_configurations() -> tuple[Any, ...]:
    """Return the configurations the library asks telemetry to report."""
    return tuple(_get_provider().configurations())


def dependency_metadata_enabled() -> bool:
    """Return whether dependencies are reported with their metadata. False unless the library says so."""
    return bool(_get_provider().dependency_metadata_enabled())


def endpoint_collection_enabled() -> bool:
    """Return whether HTTP endpoints are reported. True unless the library says otherwise."""
    return bool(_get_provider().endpoint_collection_enabled())


def endpoint_collection_limit() -> int:
    """Return how many endpoints a message may carry. DEFAULT_ENDPOINT_COLLECTION_LIMIT unless the library says."""
    return int(_get_provider().endpoint_collection_limit())
