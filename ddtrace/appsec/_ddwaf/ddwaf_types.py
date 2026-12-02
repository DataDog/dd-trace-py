from collections.abc import Mapping
from collections.abc import Sequence
import ctypes
from enum import Enum
from enum import IntEnum
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.appsec._utils import _observator
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import ddwaf as _native_ddwaf
from ddtrace.internal.settings.asm import config as asm_config


DDWafInputType = Union[None, int, float, str, Sequence["DDWafInputType"], Mapping[str, "DDWafInputType"]]

DDWafOutputType = Union[None, int, float, str, list["DDWafOutputType"], dict[str, "DDWafOutputType"]]


class DDWafSqlTokenizer(str, Enum):
    GENERIC = "generic"
    MYSQL = "mysql"
    ORACLE = "oracle"
    POSTGRESQL = "postgresql"
    SQLITE = "sqlite"


log = get_logger(__name__)

ABI_MAJOR = 2

#
# Constants
#

DDWAF_MAX_STRING_LENGTH = 4096
DDWAF_MAX_CONTAINER_DEPTH = 20
DDWAF_MAX_CONTAINER_SIZE = 256
DDWAF_NO_LIMIT = 1 << 31
DDWAF_DEPTH_NO_LIMIT = 1000

# Containers store their size/capacity in a uint16, so they cannot hold more than this.
DDWAF_OBJ_MAX_CAPACITY = 0xFFFF


# Type tags are not a bitfield: UNSIGNED (0x06) overlaps BOOL (0x02) | SIGNED (0x04), so compare
# with exact equality, never bitmasks. Strings have 3 variants (heap, literal, inline "small").
class DDWAF_OBJ_TYPE(IntEnum):
    DDWAF_OBJ_INVALID = 0
    # Null type, only used for its semantical value
    DDWAF_OBJ_NULL = 0x01
    # Value shall be decoded as a bool
    DDWAF_OBJ_BOOL = 0x02
    # Value shall be decoded as an int64_t
    DDWAF_OBJ_SIGNED = 0x04
    # Value shall be decoded as a uint64_t
    DDWAF_OBJ_UNSIGNED = 0x06
    # 64-bit float (or double) type
    DDWAF_OBJ_FLOAT = 0x08
    # Value shall be decoded as a UTF-8 string of length size, stored on the heap
    DDWAF_OBJ_STRING = 0x10
    # Read-only C string that is never freed on destruction
    DDWAF_OBJ_LITERAL_STRING = 0x12
    # UTF-8 string of at most 14 bytes stored inline in the object (no allocation)
    DDWAF_OBJ_SMALL_STRING = 0x14
    # Array of ddwaf_object of length size
    DDWAF_OBJ_ARRAY = 0x20
    # Map: array of ddwaf_object_kv of length size
    DDWAF_OBJ_MAP = 0x40


# Set of all the string variants for quick membership tests
_STRING_TYPES = frozenset(
    (
        DDWAF_OBJ_TYPE.DDWAF_OBJ_STRING,
        DDWAF_OBJ_TYPE.DDWAF_OBJ_LITERAL_STRING,
    )
)


class DDWAF_RET_CODE(IntEnum):
    DDWAF_ERR_INTERNAL = -3
    DDWAF_ERR_INVALID_OBJECT = -2
    DDWAF_ERR_INVALID_ARGUMENT = -1
    DDWAF_OK = 0
    DDWAF_MATCH = 1


class DDWAF_LOG_LEVEL(IntEnum):
    DDWAF_LOG_TRACE = 0
    DDWAF_LOG_DEBUG = 1
    DDWAF_LOG_INFO = 2
    DDWAF_LOG_WARN = 3
    DDWAF_LOG_ERROR = 4
    DDWAF_LOG_OFF = 5


# Opaque native handle addresses (int / usize from libddwaf-sys).
ddwaf_allocator = int
ddwaf_handle = int
ddwaf_context = int
ddwaf_subcontext = int
ddwaf_builder = int


#
# Objects Definitions
#


# The ddwaf_object is a 16-byte tagged union. Field definitions are wired up after the
# class bodies to allow the cyclic references (array -> object, map -> object_kv -> object).
class ddwaf_object(ctypes.Union):
    """ctypes view of the libddwaf 2.0 ``ddwaf_object`` 16-byte tagged union."""

    type: int
    value: "_ddwaf_object_value"

    def __init__(
        self,
        struct: Optional[DDWafInputType] = None,
        observator: Optional[_observator] = None,
        max_objects: int = DDWAF_MAX_CONTAINER_SIZE,
        max_depth: int = DDWAF_MAX_CONTAINER_DEPTH,
        max_string_length: int = DDWAF_MAX_STRING_LENGTH,
    ) -> None:
        if observator is None:
            observator = _observator()
        # Build through an address (uniform with the slot addresses returned by insert/insert_key).
        _build_ddwaf_object(ctypes.addressof(self), struct, observator, max_objects, max_depth, max_string_length)

    @classmethod
    def create_without_limits(cls, struct: DDWafInputType) -> "ddwaf_object":
        return cls(struct, max_objects=DDWAF_NO_LIMIT, max_depth=DDWAF_DEPTH_NO_LIMIT, max_string_length=DDWAF_NO_LIMIT)

    @classmethod
    def from_json_bytes(cls, data: bytes) -> Optional["ddwaf_object"]:
        """Create a ddwaf_object from a JSON string as bytes."""
        obj = cls.__new__(cls)
        if not ddwaf_object_from_json(obj, data, len(data), DEFAULT_ALLOCATOR):
            log.debug("Failed to create ddwaf_object from JSON: %s", data)
            # Free any partial allocation (no-op on the zero-initialised INVALID object).
            ddwaf_object_destroy(obj, DEFAULT_ALLOCATOR)
            return None
        return obj

    @property
    def struct(self) -> DDWafOutputType:
        """Generate a python structure from ddwaf_object"""
        t = self.type
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_SMALL_STRING:
            sstr = self.value.sstr
            if not sstr.size:
                return ""
            # Length-based read: slicing the c_char array would truncate at an embedded NUL.
            return ctypes.string_at(ctypes.addressof(sstr) + _SMALL_STRING_DATA_OFFSET, sstr.size).decode(
                "UTF-8", errors="ignore"
            )
        if t in _STRING_TYPES:
            s = self.value.str
            if not s.ptr or not s.size:
                return ""
            return ctypes.string_at(s.ptr, s.size).decode("UTF-8", errors="ignore")
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_MAP:
            m = self.value.map
            return {m.ptr[i].key.struct: m.ptr[i].val.struct for i in range(m.size)}
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_ARRAY:
            a = self.value.array
            return [a.ptr[i].struct for i in range(a.size)]
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_SIGNED:
            return self.value.i64.val
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_UNSIGNED:
            return self.value.u64.val
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_BOOL:
            return self.value.b8.val
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_FLOAT:
            return self.value.f64.val
        if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_NULL or t == DDWAF_OBJ_TYPE.DDWAF_OBJ_INVALID:
            return None
        log.debug("ddwaf_object struct: unknown object type: %s", repr(t))
        return None

    def __repr__(self) -> str:
        return repr(self.struct)


ddwaf_object_p = ctypes.POINTER(ddwaf_object)


class ddwaf_object_kv(ctypes.Structure):
    """A key/value pair stored in a ddwaf_object map. Fields are wired up below."""


ddwaf_object_kv_p = ctypes.POINTER(ddwaf_object_kv)


class _ddwaf_object_bool(ctypes.Structure):
    type: int
    val: bool
    _fields_ = [("type", ctypes.c_uint8), ("val", ctypes.c_bool)]


class _ddwaf_object_signed(ctypes.Structure):
    type: int
    val: int
    _fields_ = [("type", ctypes.c_uint8), ("val", ctypes.c_int64)]


class _ddwaf_object_unsigned(ctypes.Structure):
    type: int
    val: int
    _fields_ = [("type", ctypes.c_uint8), ("val", ctypes.c_uint64)]


class _ddwaf_object_float(ctypes.Structure):
    type: int
    val: float
    _fields_ = [("type", ctypes.c_uint8), ("val", ctypes.c_double)]


class _ddwaf_object_string(ctypes.Structure):
    type: int
    size: int
    val: bytes
    # ``ptr`` is a raw pointer read with ctypes.string_at using the explicit size
    # (the buffer is not necessarily NUL-terminated in libddwaf 2.0).
    _fields_ = [("type", ctypes.c_uint8), ("size", ctypes.c_uint32), ("ptr", ctypes.c_void_p)]


class _ddwaf_object_small_string(ctypes.Structure):
    type: int
    size: int
    val: bytes
    _fields_ = [("type", ctypes.c_uint8), ("size", ctypes.c_uint8), ("data", ctypes.c_char * 14)]


# Byte offset of the inline data buffer within a small string, used for length-based reads.
_SMALL_STRING_DATA_OFFSET = _ddwaf_object_small_string.data.offset


class _ddwaf_object_array(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("capacity", ctypes.c_uint16),
        ("ptr", ddwaf_object_p),
    ]


class _ddwaf_object_map(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("capacity", ctypes.c_uint16),
        ("ptr", ddwaf_object_kv_p),
    ]


class _ddwaf_object_value(ctypes.Union):
    b8: _ddwaf_object_bool
    i64: _ddwaf_object_signed
    u64: _ddwaf_object_unsigned
    f64: _ddwaf_object_float
    str: _ddwaf_object_string
    sstr: _ddwaf_object_small_string
    array: _ddwaf_object_array
    map: _ddwaf_object_map
    _fields_ = [
        ("b8", _ddwaf_object_bool),
        ("i64", _ddwaf_object_signed),
        ("u64", _ddwaf_object_unsigned),
        ("f64", _ddwaf_object_float),
        ("str", _ddwaf_object_string),
        ("sstr", _ddwaf_object_small_string),
        ("array", _ddwaf_object_array),
        ("map", _ddwaf_object_map),
    ]


ddwaf_object._fields_ = [
    ("type", ctypes.c_uint8),
    ("value", _ddwaf_object_value),
]

ddwaf_object_kv._fields_ = [
    ("key", ddwaf_object),
    ("val", ddwaf_object),
]


#
# Recursive builder for ddwaf_object (serialization of python structures).
#
# Each `self` is a raw integer address of a `ddwaf_object` (top level via `ctypes.addressof`, or a
# slot inside a parent container returned by `ddwaf_object_insert` / `ddwaf_object_insert_key`),
# forwarded directly to the native `set_*` / `insert` functions.
#


def _build_sequence(
    self: int,
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> None:
    if max_depth <= 0:
        observator.set_container_depth(DDWAF_MAX_CONTAINER_DEPTH)
        max_objects = 0
    elif max_objects > DDWAF_OBJ_MAX_CAPACITY:
        # Container size is a uint16; cap inserts (even on the no-limit path) so it can't wrap.
        max_objects = DDWAF_OBJ_MAX_CAPACITY
    # Reserve only what we will actually insert (bounded by max_objects, always <= uint16 max).
    ddwaf_object_set_array(self, min(len(struct), max_objects), DEFAULT_ALLOCATOR)
    for counter_object, elt in enumerate(struct):
        if counter_object >= max_objects:
            observator.set_container_size(len(struct))
            break
        slot = ddwaf_object_insert(self, DEFAULT_ALLOCATOR)
        _build_ddwaf_object(slot, elt, observator, max_objects, max_depth - 1, max_string_length)


def _build_mapping(
    self: int,
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> None:
    if max_depth <= 0:
        observator.set_container_depth(DDWAF_MAX_CONTAINER_DEPTH)
        max_objects = 0
    elif max_objects > DDWAF_OBJ_MAX_CAPACITY:
        # Container size is a uint16; cap inserts (even on the no-limit path) so it can't wrap.
        max_objects = DDWAF_OBJ_MAX_CAPACITY
    # Reserve only what we will actually insert (bounded by max_objects, always <= uint16 max).
    ddwaf_object_set_map(self, min(len(struct), max_objects), DEFAULT_ALLOCATOR)
    # order is unspecified and could lead to problems if max_objects is reached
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
        slot = ddwaf_object_insert_key(self, res_key, DEFAULT_ALLOCATOR)
        _build_ddwaf_object(slot, val, observator, max_objects, max_depth - 1, max_string_length)
        counter_object += 1


def _build_ddwaf_object(
    self: int,
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> None:
    """Recursive builder for ddwaf_object.

    Uses type identity checks ordered by frequency (dict/str/list dominate WAF payloads)
    with leaf handlers inlined to avoid function call overhead. Container types delegate
    to separate functions since their logic is more complex. Falls back to isinstance for
    Sequence/Mapping subclasses.
    """
    t = type(struct)
    if t is dict:
        _build_mapping(self, struct, observator, max_objects, max_depth, max_string_length)
    elif t is str:
        encoded = struct.encode("UTF-8", errors="ignore")
        if len(encoded) > max_string_length:
            observator.set_string_length(len(encoded))
            encoded = encoded[:max_string_length]
        ddwaf_object_set_string(self, encoded, DEFAULT_ALLOCATOR)
    elif t is list:
        _build_sequence(self, struct, observator, max_objects, max_depth, max_string_length)
    elif t is int:
        ddwaf_object_set_signed(self, struct)
    elif t is bool:
        ddwaf_object_set_bool(self, struct)
    elif t is float:
        ddwaf_object_set_float(self, struct)
    elif t is bytes:
        if len(struct) > max_string_length:
            observator.set_string_length(len(struct))
            struct = struct[:max_string_length]
        ddwaf_object_set_string(self, struct, DEFAULT_ALLOCATOR)
    elif struct is None:
        ddwaf_object_set_null(self)
    elif isinstance(struct, Sequence):
        _build_sequence(self, struct, observator, max_objects, max_depth, max_string_length)
    elif isinstance(struct, Mapping):
        _build_mapping(self, struct, observator, max_objects, max_depth, max_string_length)
    else:
        encoded = str(struct).encode("UTF-8", errors="ignore")
        if len(encoded) > max_string_length:
            observator.set_string_length(len(encoded))
            encoded = encoded[:max_string_length]
        ddwaf_object_set_string(self, encoded, DEFAULT_ALLOCATOR)


#
# 1:1 native bindings backed by libddwaf-sys (`ddtrace.internal.native._native.ddwaf`)
#

ddwaf_get_version = _native_ddwaf.ddwaf_get_version
ddwaf_get_default_allocator = _native_ddwaf.ddwaf_get_default_allocator
ddwaf_destroy = _native_ddwaf.ddwaf_destroy
ddwaf_known_addresses = _native_ddwaf.ddwaf_known_addresses
ddwaf_context_init = _native_ddwaf.ddwaf_context_init
ddwaf_context_destroy = _native_ddwaf.ddwaf_context_destroy
ddwaf_subcontext_init = _native_ddwaf.ddwaf_subcontext_init
ddwaf_subcontext_destroy = _native_ddwaf.ddwaf_subcontext_destroy
ddwaf_builder_init = _native_ddwaf.ddwaf_builder_init
ddwaf_builder_build_instance = _native_ddwaf.ddwaf_builder_build_instance
ddwaf_builder_destroy = _native_ddwaf.ddwaf_builder_destroy
ddwaf_object_set_string = _native_ddwaf.ddwaf_object_set_string
ddwaf_object_set_signed = _native_ddwaf.ddwaf_object_set_signed
ddwaf_object_set_unsigned = _native_ddwaf.ddwaf_object_set_unsigned
ddwaf_object_set_bool = _native_ddwaf.ddwaf_object_set_bool
ddwaf_object_set_float = _native_ddwaf.ddwaf_object_set_float
ddwaf_object_set_null = _native_ddwaf.ddwaf_object_set_null
ddwaf_object_set_array = _native_ddwaf.ddwaf_object_set_array
ddwaf_object_set_map = _native_ddwaf.ddwaf_object_set_map
ddwaf_object_insert = _native_ddwaf.ddwaf_object_insert
ddwaf_object_insert_key = _native_ddwaf.ddwaf_object_insert_key


def ddwaf_object_destroy(obj: ddwaf_object, alloc: ddwaf_allocator) -> None:
    _native_ddwaf.ddwaf_object_destroy(ctypes.addressof(obj), alloc)


def ddwaf_object_free(obj: ddwaf_object) -> None:
    """Compatibility helper: destroy an object using the default allocator."""
    ddwaf_object_destroy(obj, DEFAULT_ALLOCATOR)


def ddwaf_object_from_json(output: ddwaf_object, json_str: bytes, length: int, alloc: ddwaf_allocator) -> bool:
    return _native_ddwaf.ddwaf_object_from_json(ctypes.addressof(output), json_str[:length], alloc)


def ddwaf_init(ruleset_map: ddwaf_object, diagnostics: Optional[ddwaf_object] = None) -> ddwaf_handle:
    diag_addr = ctypes.addressof(diagnostics) if diagnostics is not None else 0
    return _native_ddwaf.ddwaf_init(ctypes.addressof(ruleset_map), diag_addr)


def ddwaf_context_eval(
    context: ddwaf_context,
    data: ddwaf_object,
    alloc: ddwaf_allocator,
    result: ddwaf_object,
    timeout: int,
) -> int:
    # Wrap modulo 2**64 identically to ctypes.c_uint64 so out-of-range timeouts never raise before C takes ownership.
    return _native_ddwaf.ddwaf_context_eval(
        context, ctypes.addressof(data), alloc, ctypes.addressof(result), timeout & 0xFFFFFFFFFFFFFFFF
    )


def ddwaf_subcontext_eval(
    context: ddwaf_subcontext,
    data: ddwaf_object,
    alloc: ddwaf_allocator,
    result: ddwaf_object,
    timeout: int,
) -> int:
    return _native_ddwaf.ddwaf_subcontext_eval(
        context, ctypes.addressof(data), alloc, ctypes.addressof(result), timeout & 0xFFFFFFFFFFFFFFFF
    )


def ddwaf_builder_add_or_update_config(
    builder: ddwaf_builder,
    path: bytes,
    path_len: int,
    config: ddwaf_object,
    diagnostics: ddwaf_object,
) -> bool:
    return _native_ddwaf.ddwaf_builder_add_or_update_config(
        builder, path[:path_len], ctypes.addressof(config), ctypes.addressof(diagnostics)
    )


def ddwaf_builder_remove_config(builder: ddwaf_builder, path: bytes, path_len: int) -> bool:
    return _native_ddwaf.ddwaf_builder_remove_config(builder, path[:path_len])


def ddwaf_builder_get_config_paths(builder: ddwaf_builder, _paths: None, filter_bytes: bytes, filter_len: int) -> int:
    return _native_ddwaf.ddwaf_builder_get_config_paths(builder, filter_bytes[:filter_len])


# Validate the linked or system-loaded library on first import.
asm_config._ddwaf_version = ddwaf_get_version().decode()

# A system libddwaf is whatever the linker resolved, and libddwaf sets no SOVERSION upstream,
# so the major version is only known here.
if not asm_config._ddwaf_version.startswith("%d." % ABI_MAJOR):
    raise RuntimeError("libddwaf %s is not supported, ddtrace requires %d.x" % (asm_config._ddwaf_version, ABI_MAJOR))

# The default allocator is a process-wide singleton, always valid and never destroyed.
DEFAULT_ALLOCATOR = ddwaf_get_default_allocator()
