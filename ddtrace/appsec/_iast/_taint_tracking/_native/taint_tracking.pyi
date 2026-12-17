from collections.abc import Sequence
from typing import Any
from typing import ClassVar
from typing import Optional
from typing import Union

class OriginType:
    PARAMETER: ClassVar[OriginType]
    PARAMETER_NAME: ClassVar[OriginType]
    HEADER: ClassVar[OriginType]
    HEADER_NAME: ClassVar[OriginType]
    PATH: ClassVar[OriginType]
    BODY: ClassVar[OriginType]
    QUERY: ClassVar[OriginType]
    PATH_PARAMETER: ClassVar[OriginType]
    COOKIE: ClassVar[OriginType]
    COOKIE_NAME: ClassVar[OriginType]
    GRPC_BODY: ClassVar[OriginType]
    def __int__(self) -> int: ...
    @property
    def name(self) -> str: ...
    @property
    def value(self) -> int: ...

class TagMappingMode:
    Normal: ClassVar[TagMappingMode]
    Mapper: ClassVar[TagMappingMode]
    Mapper_Replace: ClassVar[TagMappingMode]

class VulnerabilityType:
    CODE_INJECTION: ClassVar[VulnerabilityType]
    COMMAND_INJECTION: ClassVar[VulnerabilityType]
    HEADER_INJECTION: ClassVar[VulnerabilityType]
    UNVALIDATED_REDIRECT: ClassVar[VulnerabilityType]
    INSECURE_COOKIE: ClassVar[VulnerabilityType]
    NO_HTTPONLY_COOKIE: ClassVar[VulnerabilityType]
    NO_SAMESITE_COOKIE: ClassVar[VulnerabilityType]
    PATH_TRAVERSAL: ClassVar[VulnerabilityType]
    SQL_INJECTION: ClassVar[VulnerabilityType]
    SSRF: ClassVar[VulnerabilityType]
    STACKTRACE_LEAK: ClassVar[VulnerabilityType]
    UNTRUSTED_SERIALIZATION: ClassVar[VulnerabilityType]
    WEAK_CIPHER: ClassVar[VulnerabilityType]
    WEAK_HASH: ClassVar[VulnerabilityType]
    WEAK_RANDOMNESS: ClassVar[VulnerabilityType]
    XSS: ClassVar[VulnerabilityType]
    @property
    def name(self) -> str: ...

class Source:
    def __init__(
        self,
        name: Union[str, bytes, bytearray, int] = ...,
        value: Union[str, bytes, bytearray] = ...,
        origin: OriginType = ...,
    ) -> None: ...
    def to_string(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def value(self) -> str: ...
    @property
    def origin(self) -> OriginType: ...

class TaintRange_:
    @property
    def start(self) -> int: ...
    @property
    def length(self) -> int: ...
    @property
    def source(self) -> Source: ...
    @property
    def secure_marks(self) -> int: ...
    def get_hash(self) -> int: ...
    def add_secure_mark(self, mark: VulnerabilityType, /) -> None: ...
    def has_secure_mark(self, mark: VulnerabilityType, /) -> bool: ...
    def has_origin(self, origin: OriginType, /) -> bool: ...

def get_ranges(string_input: object, context_id: Optional[int] = ...) -> list[TaintRange_]: ...
def origin_to_str(origin: OriginType) -> str: ...
def set_ranges(pyobject: object, /, ranges: Sequence[TaintRange_], contextid: int) -> bool: ...

# Other native exports are not typed yet.
def __getattr__(name: str) -> Any: ...
