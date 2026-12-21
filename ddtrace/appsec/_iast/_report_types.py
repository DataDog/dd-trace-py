import dataclasses
import json
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import Optional
from typing import TypedDict
from typing import Union
from typing import cast
import zlib


if TYPE_CHECKING:
    from ddtrace.appsec._iast._taint_tracking import OriginType


ATTRS_TO_SKIP = frozenset({"_ranges", "_evidences_with_no_sources", "dialect"})
SourceOrigin = Union[str, "OriginType"]


class NotNoneDictable:
    """Serialize dataclasses without unset or internal fields."""

    __dataclass_fields__: ClassVar[dict[str, dataclasses.Field[Any]]]

    def _to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(
            self,
            dict_factory=lambda x: {k: v for k, v in x if v is not None and k not in ATTRS_TO_SKIP},
        )


@dataclasses.dataclass
class Source(NotNoneDictable):
    origin: SourceOrigin
    name: str
    redacted: Optional[bool] = dataclasses.field(default=None, repr=False)
    value: Optional[str] = dataclasses.field(default=None, repr=False)
    pattern: Optional[str] = dataclasses.field(default=None, repr=False)

    def __hash__(self) -> int:
        """Hash on (origin, name) so a source keeps its hash after its value is cleared.

        Used for set membership; range attribution also considers the source value.
        """
        return hash((self.origin, self.name))


class EvidenceRange(TypedDict):
    start: int
    end: int
    source: Source


class TaintedEvidenceRange(EvidenceRange):
    length: int


class EvidenceValuePart(TypedDict, total=False):
    value: Optional[str]
    source: int
    redacted: bool
    pattern: str


@dataclasses.dataclass(eq=False)
class Evidence(NotNoneDictable):
    dialect: Optional[str] = None
    value: Optional[str] = None
    _ranges: list[TaintedEvidenceRange] = dataclasses.field(default_factory=list)
    valueParts: Optional[list[EvidenceValuePart]] = None

    def _valueParts_hash(self) -> Optional[int]:
        if not self.valueParts:
            return None

        _hash = 0
        for part in self.valueParts:
            json_str = json.dumps(part, sort_keys=True)
            part_hash = zlib.crc32(json_str.encode())
            _hash ^= part_hash

        return _hash

    def __hash__(self) -> int:
        return hash((self.value, self._valueParts_hash()))

    def __eq__(self, other: object) -> bool:
        evidence = cast(Evidence, other)
        return self.value == evidence.value and self._valueParts_hash() == evidence._valueParts_hash()
