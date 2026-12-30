import typing as typing_alias
from typing import TYPE_CHECKING
from typing import TYPE_CHECKING as REBOUND
from typing import TYPE_CHECKING as TC_ALIAS


if TYPE_CHECKING:
    from tests.coverage.included_path import imported_in_function_lib  # noqa:F401
else:
    from tests.coverage.included_path import import_time_lib

if typing_alias.TYPE_CHECKING:
    from tests.coverage.included_path import layer2_dynamic  # noqa:F401

if TC_ALIAS:
    from tests.coverage.included_path import layer3_dynamic  # noqa:F401

# Single-line guard also shares a line with the guarded import.
if TYPE_CHECKING:
    from tests.coverage.included_path import in_context_lib  # noqa: E701, F401

# A runtime rebinding must not hide a real import.
REBOUND = True  # type: ignore[misc]  # noqa: F811
if REBOUND:
    from tests.coverage.included_path import preimported_dependency  # noqa:F401


def called_after_import():
    return import_time_lib
