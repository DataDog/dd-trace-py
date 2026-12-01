from collections.abc import Mapping
from collections.abc import Sequence
import contextlib
from typing import Any
from typing import Callable
from typing import Optional
from typing import Protocol
from typing import TypeVar
from typing import Union

from ddtrace.appsec._ddwaf._types import DDWAF_DEPTH_NO_LIMIT
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_DEPTH
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_SIZE
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_STRING_LENGTH
from ddtrace.appsec._ddwaf._types import DDWAF_NO_LIMIT
from ddtrace.appsec._ddwaf._types import DDWAF_OBJ_MAX_CAPACITY
from ddtrace.appsec._ddwaf._types import DDWafInputType
from ddtrace.appsec._ddwaf._types import DDWafOutputType
from ddtrace.appsec._ddwaf._types import WafEvent
from ddtrace.appsec._ddwaf._types import _observator


_Bytes = bytes
_WafObjT = TypeVar("_WafObjT", bound="WafObjectProtocol")


class EvalResult:
    """Decoded outcome of a single WAF context or subcontext evaluation."""

    __slots__ = (
        "return_code",
        "events",
        "actions",
        "duration_ns",
        "timeout",
        "attributes",
        "keep",
        "valid",
    )

    def __init__(
        self,
        return_code: int,
        events: Optional[list[WafEvent]] = None,
        actions: Optional[dict[str, Any]] = None,
        duration_ns: float = 0,
        timeout: bool = False,
        attributes: Optional[dict[str, Any]] = None,
        keep: bool = False,
        valid: bool = True,
    ) -> None:
        self.return_code = return_code
        self.events: list[WafEvent] = events if events is not None else []
        self.actions: dict[str, Any] = actions if actions is not None else {}
        self.duration_ns = duration_ns
        self.timeout = timeout
        self.attributes: dict[str, Any] = attributes if attributes is not None else {}
        self.keep = keep
        self.valid = valid


class WafObjectProtocol(Protocol):
    @classmethod
    def null(cls: type[_WafObjT]) -> _WafObjT: ...

    @classmethod
    def bool(cls: type[_WafObjT], value: bool) -> _WafObjT: ...

    @classmethod
    def signed(cls: type[_WafObjT], value: int) -> _WafObjT: ...

    @classmethod
    def unsigned(cls: type[_WafObjT], value: int) -> _WafObjT: ...

    @classmethod
    def float(cls: type[_WafObjT], value: float) -> _WafObjT: ...

    @classmethod
    def bytes(cls: type[_WafObjT], value: _Bytes) -> _WafObjT: ...

    @classmethod
    def array(cls: type[_WafObjT], items: Sequence[_WafObjT]) -> _WafObjT: ...

    @classmethod
    def map(cls: type[_WafObjT], entries: Sequence[tuple[_Bytes, _WafObjT]]) -> _WafObjT: ...

    @classmethod
    def from_json(cls: type[_WafObjT], data: _Bytes) -> Optional[_WafObjT]: ...

    def to_python(self) -> DDWafOutputType: ...


class ContextProtocol(Protocol[_WafObjT]):
    def subcontext(self) -> Optional["ContextProtocol[_WafObjT]"]: ...

    def eval(self, data: _WafObjT, timeout_us: int) -> EvalResult: ...


class HandleProtocol(Protocol[_WafObjT]):
    def known_addresses(self) -> list[str]: ...

    def context(self) -> Optional[ContextProtocol[_WafObjT]]: ...


class BuilderProtocol(Protocol[_WafObjT]):
    def add_or_update_config(self, path: str, config: Union[_Bytes, _WafObjT]) -> tuple[bool, dict[str, Any]]: ...

    def remove_config(self, path: str) -> bool: ...

    def config_paths_count(self, filter_str: Optional[str] = None) -> int: ...

    def build(self) -> Optional[HandleProtocol[_WafObjT]]: ...


class WafBackend(Protocol[_WafObjT]):
    @property
    def WafObject(self) -> type[_WafObjT]: ...

    @property
    def Builder(self) -> type[BuilderProtocol[_WafObjT]]: ...

    def load(
        self,
        library_path: Optional[str] = None,
        load_context: Optional[Callable[[], contextlib.AbstractContextManager[Any]]] = None,
    ) -> tuple[str, str]: ...

    def version(self) -> str: ...

    def encode_object(
        self,
        struct: Optional[DDWafInputType] = None,
        observator: Optional[_observator] = None,
        max_objects: int = DDWAF_MAX_CONTAINER_SIZE,
        max_depth: int = DDWAF_MAX_CONTAINER_DEPTH,
        max_string_length: int = DDWAF_MAX_STRING_LENGTH,
    ) -> _WafObjT: ...


def _encode_sequence(
    waf_object_cls: type[_WafObjT],
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> _WafObjT:
    if max_depth <= 0:
        observator.set_container_depth(DDWAF_MAX_CONTAINER_DEPTH)
        max_objects = 0
    elif max_objects > DDWAF_OBJ_MAX_CAPACITY:
        # Container size is a uint16; cap inserts (even on the no-limit path) so it can't wrap.
        max_objects = DDWAF_OBJ_MAX_CAPACITY
    items: list[_WafObjT] = []
    for counter_object, elt in enumerate(struct):
        if counter_object >= max_objects:
            observator.set_container_size(len(struct))
            break
        items.append(_encode_value(waf_object_cls, elt, observator, max_objects, max_depth - 1, max_string_length))
    return waf_object_cls.array(items)


def _encode_mapping(
    waf_object_cls: type[_WafObjT],
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> _WafObjT:
    if max_depth <= 0:
        observator.set_container_depth(DDWAF_MAX_CONTAINER_DEPTH)
        max_objects = 0
    elif max_objects > DDWAF_OBJ_MAX_CAPACITY:
        # Container size is a uint16; cap inserts (even on the no-limit path) so it can't wrap.
        max_objects = DDWAF_OBJ_MAX_CAPACITY
    entries: list[tuple[bytes, _WafObjT]] = []
    counter_object = 0
    for key, val in struct.items():
        kt = type(key)
        if kt is str:
            res_key = key.encode("UTF-8", errors="ignore")
        elif kt is bytes:
            res_key = key
        else:  # discards non string keys
            continue
        if counter_object >= max_objects:
            observator.set_container_size(len(struct))
            break
        if len(res_key) > max_string_length:
            observator.set_string_length(len(res_key))
            res_key = res_key[:max_string_length]
        encoded_val = _encode_value(waf_object_cls, val, observator, max_objects, max_depth - 1, max_string_length)
        entries.append((res_key, encoded_val))
        counter_object += 1
    return waf_object_cls.map(entries)


def _encode_value(
    waf_object_cls: type[_WafObjT],
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> _WafObjT:
    """Recursively encode a Python value into an owned WafObject using its factory constructors.

    Uses type identity checks ordered by frequency (dict/str/list dominate WAF payloads)
    and falls back to isinstance for Sequence/Mapping subclasses.
    """
    t = type(struct)
    if t is dict:
        return _encode_mapping(waf_object_cls, struct, observator, max_objects, max_depth, max_string_length)
    if t is str:
        encoded = struct.encode("UTF-8", errors="ignore")
        if len(encoded) > max_string_length:
            observator.set_string_length(len(encoded))
            encoded = encoded[:max_string_length]
        return waf_object_cls.bytes(encoded)
    if t is list:
        return _encode_sequence(waf_object_cls, struct, observator, max_objects, max_depth, max_string_length)
    if t is int:
        return waf_object_cls.signed(struct)
    if t is bool:
        return waf_object_cls.bool(struct)
    if t is float:
        return waf_object_cls.float(struct)
    if t is bytes:
        if len(struct) > max_string_length:
            observator.set_string_length(len(struct))
            struct = struct[:max_string_length]
        return waf_object_cls.bytes(struct)
    if struct is None:
        return waf_object_cls.null()
    if isinstance(struct, Sequence):
        return _encode_sequence(waf_object_cls, struct, observator, max_objects, max_depth, max_string_length)
    if isinstance(struct, Mapping):
        return _encode_mapping(waf_object_cls, struct, observator, max_objects, max_depth, max_string_length)
    encoded = str(struct).encode("UTF-8", errors="ignore")
    if len(encoded) > max_string_length:
        observator.set_string_length(len(encoded))
        encoded = encoded[:max_string_length]
    return waf_object_cls.bytes(encoded)


def encode_object(
    waf_object_cls: type[_WafObjT],
    struct: Optional[DDWafInputType] = None,
    observator: Optional[_observator] = None,
    max_objects: int = DDWAF_MAX_CONTAINER_SIZE,
    max_depth: int = DDWAF_MAX_CONTAINER_DEPTH,
    max_string_length: int = DDWAF_MAX_STRING_LENGTH,
) -> _WafObjT:
    if observator is None:
        observator = _observator()
    return _encode_value(waf_object_cls, struct, observator, max_objects, max_depth, max_string_length)


def encode_without_limits(
    backend: WafBackend[_WafObjT],
    struct: Optional[DDWafInputType],
) -> _WafObjT:
    return backend.encode_object(
        struct,
        max_objects=DDWAF_NO_LIMIT,
        max_depth=DDWAF_DEPTH_NO_LIMIT,
        max_string_length=DDWAF_NO_LIMIT,
    )
