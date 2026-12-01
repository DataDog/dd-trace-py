from collections.abc import Mapping
from collections.abc import Sequence
import contextlib
import ctypes
import ctypes.util
from enum import IntEnum
import logging
import os.path
from platform import machine
from platform import system
import sys
from typing import Any
from typing import Callable
from typing import Optional

from ddtrace.appsec._ddwaf._types import DDWAF_DEPTH_NO_LIMIT
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_DEPTH
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_SIZE
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_STRING_LENGTH
from ddtrace.appsec._ddwaf._types import DDWAF_NO_LIMIT
from ddtrace.appsec._ddwaf._types import DDWAF_OBJ_MAX_CAPACITY
from ddtrace.appsec._ddwaf._types import DDWafInputType
from ddtrace.appsec._ddwaf._types import DDWafOutputType
from ddtrace.appsec._ddwaf._types import DDWafSqlTokenizer  # noqa: F401
from ddtrace.appsec._ddwaf._types import _observator
from ddtrace.internal import _libddwaf_platform
from ddtrace.internal import forksafe


log = logging.getLogger(__name__)

#
# Dynamic loading of libddwaf: either the library bundled in the package, or, when the build
# bundled none, the names the dynamic linker may resolve (see ddtrace.internal._libddwaf_platform).
#

_load_lock = forksafe.Lock()
_loaded = False
_loaded_library: Optional[str] = None
_version: Optional[str] = None

ddwaf: ctypes.CDLL
DEFAULT_ALLOCATOR: "ddwaf_allocator"


def default_library_path() -> str:
    """Resolve the default bundled or system libddwaf path for this platform."""
    libddwaf_dir = os.path.join(os.path.dirname(__file__), "libddwaf")
    return _libddwaf_platform.resolve_library(libddwaf_dir, system(), machine(), sys.maxsize > (1 << 32))


def _load_library(
    library_path: Optional[str] = None,
    load_context: Optional[Callable[[], contextlib.AbstractContextManager[Any]]] = None,
) -> tuple[ctypes.CDLL, str]:
    ctx_factory = load_context or contextlib.nullcontext
    if system() == "Linux":
        with ctx_factory():
            try:
                ctypes.CDLL(ctypes.util.find_library("rt"), mode=ctypes.RTLD_GLOBAL)
            except Exception:  # nosec
                pass

    if library_path is not None and os.path.dirname(library_path):
        candidates: tuple[str, ...] = (library_path,)
    else:
        target = library_path if library_path is not None else default_library_path()
        candidates = _libddwaf_platform.load_candidates(target, system())
    failures = []
    for candidate in candidates:
        with ctx_factory():
            try:
                library = ctypes.CDLL(candidate)
            except OSError as e:
                if len(candidates) == 1:
                    raise
                failures.append("%s: %s" % (candidate, e))
                continue
        return library, candidate
    raise OSError("could not load libddwaf (%s)" % ", ".join(failures) or "no candidate")


def load(
    library_path: Optional[str] = None,
    load_context: Optional[Callable[[], contextlib.AbstractContextManager[Any]]] = None,
) -> tuple[str, str]:
    """Load libddwaf once and return (version, loaded_library_path).

    Safe to call multiple times; subsequent calls return the cached values.
    """
    global _loaded, _loaded_library, _version
    if _loaded and _version is not None and _loaded_library is not None:
        return _version, _loaded_library
    with _load_lock:
        if _loaded and _version is not None and _loaded_library is not None:
            return _version, _loaded_library
        library, loaded_path = _load_library(library_path=library_path, load_context=load_context)
        _bind_functions(library)
        loaded_version = ddwaf_get_version().decode()
        # A system libddwaf is whatever the linker resolved, and libddwaf sets no SOVERSION upstream,
        # so the major version is only known here.
        if not loaded_version.startswith("%d." % _libddwaf_platform.ABI_MAJOR):
            raise RuntimeError(
                "libddwaf %s loaded from %s is not supported, ddtrace requires %d.x"
                % (loaded_version, loaded_path, _libddwaf_platform.ABI_MAJOR)
            )
        _version = loaded_version
        _loaded_library = loaded_path
        _loaded = True
        return loaded_version, loaded_path


def version() -> str:
    """Return the loaded libddwaf version string, loading the library if needed."""
    loaded_version, _ = load()
    return loaded_version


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


# An allocator is an opaque pointer (`typedef struct _ddwaf_allocator *ddwaf_allocator;`)
ddwaf_allocator = ctypes.c_void_p
ddwaf_handle = ctypes.c_void_p  # mainly an abstract type in the interface
ddwaf_context = ctypes.c_void_p  # mainly an abstract type in the interface
ddwaf_subcontext = ctypes.c_void_p  # mainly an abstract type in the interface
ddwaf_builder = ctypes.c_void_p  # mainly an abstract type in the interface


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
        if not _loaded:
            load()
        if observator is None:
            observator = _observator()
        # Build through a pointer (uniform with the slots returned by insert/insert_key).
        _build_ddwaf_object(ctypes.pointer(self), struct, observator, max_objects, max_depth, max_string_length)

    @classmethod
    def create_without_limits(cls, struct: DDWafInputType) -> "ddwaf_object":
        return cls(struct, max_objects=DDWAF_NO_LIMIT, max_depth=DDWAF_DEPTH_NO_LIMIT, max_string_length=DDWAF_NO_LIMIT)

    @classmethod
    def from_json_bytes(cls, data: bytes) -> Optional["ddwaf_object"]:
        """Create a ddwaf_object from a JSON string as bytes."""
        if not _loaded:
            load()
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
# Each ``self`` is either a freshly allocated ``ddwaf_object`` (top level) or a pointer to a
# slot inside a parent container (returned by ddwaf_object_insert / ddwaf_object_insert_key).
# ``self`` is always a pointer to the ddwaf_object being filled (ctypes.pointer(top_level) or a
# slot from ddwaf_object_insert/insert_key); it is only forwarded to the set_*/insert C functions.
#


def _build_sequence(
    self: "ctypes._Pointer[ddwaf_object]",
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
    self: "ctypes._Pointer[ddwaf_object]",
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
        slot = ddwaf_object_insert_key(self, res_key, len(res_key), DEFAULT_ALLOCATOR)
        _build_ddwaf_object(slot, val, observator, max_objects, max_depth - 1, max_string_length)
        counter_object += 1


def _build_ddwaf_object(
    self: "ctypes._Pointer[ddwaf_object]",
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
        ddwaf_object_set_string(self, encoded, len(encoded), DEFAULT_ALLOCATOR)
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
        ddwaf_object_set_string(self, struct, len(struct), DEFAULT_ALLOCATOR)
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
        ddwaf_object_set_string(self, encoded, len(encoded), DEFAULT_ALLOCATOR)


ddwaf_log_cb = ctypes.POINTER(
    ctypes.CFUNCTYPE(
        None, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint, ctypes.c_char_p, ctypes.c_uint64
    )
)


#
# Allocators & Function Prototypes (bound lazily by load())
#

ddwaf_get_default_allocator: Callable[[], ddwaf_allocator]
ddwaf_object_destroy: Callable[[ddwaf_object, ddwaf_allocator], None]
ddwaf_init: Callable[[ddwaf_object, ddwaf_object], ddwaf_handle]
ddwaf_destroy: Callable[[ddwaf_handle], None]
ddwaf_known_addresses: Callable[[ddwaf_handle, ctypes.c_uint32], "ctypes._Pointer[ctypes.c_char_p]"]
ddwaf_context_init: Callable[[ddwaf_handle, ddwaf_allocator], ddwaf_context]
ddwaf_context_eval: Callable[[ddwaf_context, ddwaf_object, ddwaf_allocator, ddwaf_object, int], int]
ddwaf_context_destroy: Callable[[ddwaf_context], None]
ddwaf_subcontext_init: Callable[[ddwaf_context], ddwaf_subcontext]
ddwaf_subcontext_eval: Callable[[ddwaf_subcontext, ddwaf_object, ddwaf_allocator, ddwaf_object, int], int]
ddwaf_subcontext_destroy: Callable[[ddwaf_subcontext], None]
ddwaf_builder_init: Callable[[], ddwaf_builder]
ddwaf_builder_add_or_update_config: Callable[[ddwaf_builder, bytes, int, ddwaf_object, ddwaf_object], bool]
ddwaf_builder_remove_config: Callable[[ddwaf_builder, bytes, int], bool]
ddwaf_builder_build_instance: Callable[[ddwaf_builder], ddwaf_handle]
ddwaf_builder_get_config_paths: Callable[[ddwaf_builder, None, bytes, int], int]
ddwaf_builder_destroy: Callable[[ddwaf_builder], None]
ddwaf_object_set_string: Callable[
    ["ctypes._Pointer[ddwaf_object]", bytes, int, ddwaf_allocator], "ctypes._Pointer[ddwaf_object]"
]
ddwaf_object_set_signed: Callable[["ctypes._Pointer[ddwaf_object]", int], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_set_unsigned: Callable[["ctypes._Pointer[ddwaf_object]", int], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_set_bool: Callable[["ctypes._Pointer[ddwaf_object]", bool], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_set_float: Callable[["ctypes._Pointer[ddwaf_object]", float], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_set_null: Callable[["ctypes._Pointer[ddwaf_object]"], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_set_array: Callable[
    ["ctypes._Pointer[ddwaf_object]", int, ddwaf_allocator], "ctypes._Pointer[ddwaf_object]"
]
ddwaf_object_set_map: Callable[["ctypes._Pointer[ddwaf_object]", int, ddwaf_allocator], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_insert: Callable[["ctypes._Pointer[ddwaf_object]", ddwaf_allocator], "ctypes._Pointer[ddwaf_object]"]
ddwaf_object_insert_key: Callable[
    ["ctypes._Pointer[ddwaf_object]", bytes, int, ddwaf_allocator], "ctypes._Pointer[ddwaf_object]"
]
ddwaf_object_from_json: Callable[[ddwaf_object, bytes, int, ddwaf_allocator], bool]
ddwaf_get_version: Callable[[], bytes]
ddwaf_set_log_cb: Callable[[Any, int], bool]


def ddwaf_object_free(obj: ddwaf_object) -> None:
    """Compatibility helper: destroy an object using the default allocator."""
    ddwaf_object_destroy(obj, DEFAULT_ALLOCATOR)


def _bind_functions(library: ctypes.CDLL) -> None:
    global ddwaf, DEFAULT_ALLOCATOR
    global ddwaf_get_default_allocator, ddwaf_object_destroy
    global ddwaf_init, ddwaf_destroy, ddwaf_known_addresses
    global ddwaf_context_init, ddwaf_context_eval, ddwaf_context_destroy
    global ddwaf_subcontext_init, ddwaf_subcontext_eval, ddwaf_subcontext_destroy
    global ddwaf_builder_init, ddwaf_builder_add_or_update_config, ddwaf_builder_remove_config
    global ddwaf_builder_build_instance, ddwaf_builder_get_config_paths, ddwaf_builder_destroy
    global ddwaf_object_set_string, ddwaf_object_set_signed, ddwaf_object_set_unsigned
    global ddwaf_object_set_bool, ddwaf_object_set_float, ddwaf_object_set_null
    global ddwaf_object_set_array, ddwaf_object_set_map
    global ddwaf_object_insert, ddwaf_object_insert_key, ddwaf_object_from_json
    global ddwaf_get_version, ddwaf_set_log_cb

    ddwaf = library

    ddwaf_get_default_allocator = ctypes.CFUNCTYPE(ddwaf_allocator)(
        ("ddwaf_get_default_allocator", library),
        (),
    )

    # The default allocator is a process-wide singleton, always valid and never destroyed.
    DEFAULT_ALLOCATOR = ddwaf_get_default_allocator()

    ddwaf_object_destroy = ctypes.CFUNCTYPE(None, ddwaf_object_p, ddwaf_allocator)(
        ("ddwaf_object_destroy", library),
        (
            (1, "object"),
            (1, "alloc"),
        ),
    )

    ddwaf_init = ctypes.CFUNCTYPE(ddwaf_handle, ddwaf_object_p, ddwaf_object_p)(
        ("ddwaf_init", library),
        (
            (1, "ruleset_map"),
            (1, "diagnostics", None),
        ),
    )

    ddwaf_destroy = ctypes.CFUNCTYPE(None, ddwaf_handle)(
        ("ddwaf_destroy", library),
        ((1, "handle"),),
    )

    ddwaf_known_addresses = ctypes.CFUNCTYPE(
        ctypes.POINTER(ctypes.c_char_p), ddwaf_handle, ctypes.POINTER(ctypes.c_uint32)
    )(
        ("ddwaf_known_addresses", library),
        (
            (1, "handle"),
            (1, "size"),
        ),
    )

    ddwaf_context_init = ctypes.CFUNCTYPE(ddwaf_context, ddwaf_handle, ddwaf_allocator)(
        ("ddwaf_context_init", library),
        (
            (1, "handle"),
            (1, "output_alloc"),
        ),
    )

    ddwaf_context_eval = ctypes.CFUNCTYPE(
        ctypes.c_int, ddwaf_context, ddwaf_object_p, ddwaf_allocator, ddwaf_object_p, ctypes.c_uint64
    )(
        ("ddwaf_context_eval", library),
        (
            (1, "context"),
            (1, "data"),
            (1, "alloc"),
            (1, "result"),
            (1, "timeout"),
        ),
    )

    ddwaf_context_destroy = ctypes.CFUNCTYPE(None, ddwaf_context)(
        ("ddwaf_context_destroy", library),
        ((1, "context"),),
    )

    ddwaf_subcontext_init = ctypes.CFUNCTYPE(ddwaf_subcontext, ddwaf_context)(
        ("ddwaf_subcontext_init", library),
        ((1, "context"),),
    )

    ddwaf_subcontext_eval = ctypes.CFUNCTYPE(
        ctypes.c_int, ddwaf_subcontext, ddwaf_object_p, ddwaf_allocator, ddwaf_object_p, ctypes.c_uint64
    )(
        ("ddwaf_subcontext_eval", library),
        (
            (1, "subcontext"),
            (1, "data"),
            (1, "alloc"),
            (1, "result"),
            (1, "timeout"),
        ),
    )

    ddwaf_subcontext_destroy = ctypes.CFUNCTYPE(None, ddwaf_subcontext)(
        ("ddwaf_subcontext_destroy", library),
        ((1, "subcontext"),),
    )

    ddwaf_builder_init = ctypes.CFUNCTYPE(ddwaf_builder)(
        ("ddwaf_builder_init", library),
        (),
    )

    ddwaf_builder_add_or_update_config = ctypes.CFUNCTYPE(
        ctypes.c_bool, ddwaf_builder, ctypes.c_char_p, ctypes.c_uint32, ddwaf_object_p, ddwaf_object_p
    )(
        ("ddwaf_builder_add_or_update_config", library),
        (
            (1, "builder"),
            (1, "path"),
            (1, "path_len"),
            (1, "config"),
            (1, "diagnostics"),
        ),
    )

    ddwaf_builder_remove_config = ctypes.CFUNCTYPE(ctypes.c_bool, ddwaf_builder, ctypes.c_char_p, ctypes.c_uint32)(
        ("ddwaf_builder_remove_config", library),
        (
            (1, "builder"),
            (1, "path"),
            (1, "path_len"),
        ),
    )

    ddwaf_builder_build_instance = ctypes.CFUNCTYPE(ddwaf_handle, ddwaf_builder)(
        ("ddwaf_builder_build_instance", library),
        ((1, "builder"),),
    )

    ddwaf_builder_get_config_paths = ctypes.CFUNCTYPE(
        ctypes.c_uint32, ddwaf_builder, ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32
    )(
        ("ddwaf_builder_get_config_paths", library),
        (
            (1, "builder"),
            (1, "paths"),
            (1, "filter"),
            (1, "filter_len"),
        ),
    )

    ddwaf_builder_destroy = ctypes.CFUNCTYPE(None, ddwaf_builder)(
        ("ddwaf_builder_destroy", library),
        ((1, "builder"),),
    )

    ddwaf_object_set_string = ctypes.CFUNCTYPE(
        ddwaf_object_p, ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32, ddwaf_allocator
    )(
        ("ddwaf_object_set_string", library),
        (
            (1, "object"),
            (1, "string"),
            (1, "length"),
            (1, "alloc"),
        ),
    )

    ddwaf_object_set_signed = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ctypes.c_int64)(
        ("ddwaf_object_set_signed", library),
        (
            (1, "object"),
            (1, "value"),
        ),
    )

    ddwaf_object_set_unsigned = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ctypes.c_uint64)(
        ("ddwaf_object_set_unsigned", library),
        (
            (1, "object"),
            (1, "value"),
        ),
    )

    ddwaf_object_set_bool = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ctypes.c_bool)(
        ("ddwaf_object_set_bool", library),
        (
            (1, "object"),
            (1, "value"),
        ),
    )

    ddwaf_object_set_float = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ctypes.c_double)(
        ("ddwaf_object_set_float", library),
        (
            (1, "object"),
            (1, "value"),
        ),
    )

    ddwaf_object_set_null = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p)(
        ("ddwaf_object_set_null", library),
        ((1, "object"),),
    )

    ddwaf_object_set_array = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ctypes.c_uint16, ddwaf_allocator)(
        ("ddwaf_object_set_array", library),
        (
            (1, "object"),
            (1, "capacity"),
            (1, "alloc"),
        ),
    )

    ddwaf_object_set_map = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ctypes.c_uint16, ddwaf_allocator)(
        ("ddwaf_object_set_map", library),
        (
            (1, "object"),
            (1, "capacity"),
            (1, "alloc"),
        ),
    )

    ddwaf_object_insert = ctypes.CFUNCTYPE(ddwaf_object_p, ddwaf_object_p, ddwaf_allocator)(
        ("ddwaf_object_insert", library),
        (
            (1, "array"),
            (1, "alloc"),
        ),
    )

    ddwaf_object_insert_key = ctypes.CFUNCTYPE(
        ddwaf_object_p, ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32, ddwaf_allocator
    )(
        ("ddwaf_object_insert_key", library),
        (
            (1, "map"),
            (1, "key"),
            (1, "length"),
            (1, "alloc"),
        ),
    )

    ddwaf_object_from_json = ctypes.CFUNCTYPE(
        ctypes.c_bool, ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32, ddwaf_allocator
    )(
        ("ddwaf_object_from_json", library),
        (
            (1, "output"),
            (1, "json_str"),
            (1, "length"),
            (1, "alloc"),
        ),
    )

    ddwaf_get_version = ctypes.CFUNCTYPE(ctypes.c_char_p)(
        ("ddwaf_get_version", library),
        (),
    )

    ddwaf_set_log_cb = ctypes.CFUNCTYPE(ctypes.c_bool, ddwaf_log_cb, ctypes.c_int)(
        ("ddwaf_set_log_cb", library),
        (
            (1, "cb"),
            (1, "min_level"),
        ),
    )
