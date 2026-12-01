from collections.abc import Iterator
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
from typing import Union

from ddtrace.appsec._ddwaf._backend import EvalResult
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_DEPTH
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_SIZE
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_STRING_LENGTH
from ddtrace.appsec._ddwaf._types import DDWAF_OBJ_MAX_CAPACITY
from ddtrace.appsec._ddwaf._types import DDWafInputType
from ddtrace.appsec._ddwaf._types import DDWafOutputType
from ddtrace.appsec._ddwaf._types import _observator
from ddtrace.internal import _libddwaf_platform
from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import threading_Lock


log = logging.getLogger(__name__)

_UINT32_MAX = 0xFFFFFFFF
_UINT64_MAX = 0xFFFFFFFFFFFFFFFF
_Bytes = bytes

#
# Dynamic loading of libddwaf: either the library bundled in the package, or, when the build
# bundled none, the names the dynamic linker may resolve (see ddtrace.internal._libddwaf_platform).
#

_load_lock = forksafe.Lock()
_loaded = False
_loaded_library: Optional[str] = None
_version: Optional[str] = None

_ddwaf: ctypes.CDLL
_DEFAULT_ALLOCATOR: "_ddwaf_allocator"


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
        loaded_version = _ddwaf_get_version().decode()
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


def _ensure_loaded() -> None:
    if not _loaded:
        load()


def version() -> str:
    """Return the loaded libddwaf version string, loading the library if needed."""
    loaded_version, _ = load()
    return loaded_version


def _checked_bytes(value: _Bytes) -> tuple[_Bytes, int]:
    """Validate a bytes buffer and return (exact_bytes, real_length) bounded to uint32."""
    if not isinstance(value, _Bytes):
        raise TypeError(f"Expected bytes, got {type(value).__name__}")
    raw = value if type(value) is _Bytes else _Bytes(value)
    length = _Bytes.__len__(raw)
    if length > _UINT32_MAX:
        raise ValueError(f"Byte length {length} exceeds uint32 maximum ({_UINT32_MAX})")
    return raw, length


class _NonCopyable:
    """Mixin preventing Python shallow-copy, deep-copy, and pickling of native owners."""

    __slots__ = ()

    def __copy__(self) -> Any:
        raise TypeError(f"{type(self).__name__} objects cannot be copied")

    def __deepcopy__(self, _memo: Any) -> Any:
        raise TypeError(f"{type(self).__name__} objects cannot be deep-copied")

    def __reduce_ex__(self, _protocol: Any) -> Any:
        raise TypeError(f"{type(self).__name__} objects cannot be pickled")


# Type tags are not a bitfield: UNSIGNED (0x06) overlaps BOOL (0x02) | SIGNED (0x04), so compare
# with exact equality, never bitmasks. Strings have 3 variants (heap, literal, inline "small").
class DDWAF_OBJ_TYPE(IntEnum):
    DDWAF_OBJ_INVALID = 0
    DDWAF_OBJ_NULL = 0x01
    DDWAF_OBJ_BOOL = 0x02
    DDWAF_OBJ_SIGNED = 0x04
    DDWAF_OBJ_UNSIGNED = 0x06
    DDWAF_OBJ_FLOAT = 0x08
    DDWAF_OBJ_STRING = 0x10
    DDWAF_OBJ_LITERAL_STRING = 0x12
    DDWAF_OBJ_SMALL_STRING = 0x14
    DDWAF_OBJ_ARRAY = 0x20
    DDWAF_OBJ_MAP = 0x40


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


_ddwaf_allocator = ctypes.c_void_p
_ddwaf_handle = ctypes.c_void_p
_ddwaf_context = ctypes.c_void_p
_ddwaf_subcontext = ctypes.c_void_p
_ddwaf_builder = ctypes.c_void_p


#
# Low-level ctypes layout of the libddwaf 2.0 16-byte tagged union
#


class _ddwaf_object(ctypes.Union):
    type: int
    value: "_ddwaf_object_value"


_ddwaf_object_p = ctypes.POINTER(_ddwaf_object)


class _ddwaf_object_kv(ctypes.Structure):
    key: _ddwaf_object
    val: _ddwaf_object


_ddwaf_object_kv_p = ctypes.POINTER(_ddwaf_object_kv)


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
    # ptr is a raw pointer read with ctypes.string_at using the explicit size
    # (the buffer is not necessarily NUL-terminated in libddwaf 2.0).
    _fields_ = [("type", ctypes.c_uint8), ("size", ctypes.c_uint32), ("ptr", ctypes.c_void_p)]


class _ddwaf_object_small_string(ctypes.Structure):
    type: int
    size: int
    _fields_ = [("type", ctypes.c_uint8), ("size", ctypes.c_uint8), ("data", ctypes.c_char * 14)]


_SMALL_STRING_DATA_OFFSET = _ddwaf_object_small_string.data.offset


class _ddwaf_object_array(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("capacity", ctypes.c_uint16),
        ("ptr", _ddwaf_object_p),
    ]


class _ddwaf_object_map(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("capacity", ctypes.c_uint16),
        ("ptr", _ddwaf_object_kv_p),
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


_ddwaf_object._fields_ = [
    ("type", ctypes.c_uint8),
    ("value", _ddwaf_object_value),
]

_ddwaf_object_kv._fields_ = [
    ("key", _ddwaf_object),
    ("val", _ddwaf_object),
]

_DDWAF_OBJECT_SIZE = ctypes.sizeof(_ddwaf_object)


def _decode_object(raw: _ddwaf_object) -> DDWafOutputType:
    t = raw.type
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_SMALL_STRING:
        sstr = raw.value.sstr
        if not sstr.size:
            return ""
        # Length-based read: slicing the c_char array would truncate at an embedded NUL.
        return ctypes.string_at(ctypes.addressof(sstr) + _SMALL_STRING_DATA_OFFSET, sstr.size).decode(
            "UTF-8", errors="ignore"
        )
    if t in _STRING_TYPES:
        s = raw.value.str
        if not s.ptr or not s.size:
            return ""
        return ctypes.string_at(s.ptr, s.size).decode("UTF-8", errors="ignore")
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_MAP:
        m = raw.value.map
        return {_decode_object(m.ptr[i].key): _decode_object(m.ptr[i].val) for i in range(m.size)}  # type: ignore[misc]
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_ARRAY:
        a = raw.value.array
        return [_decode_object(a.ptr[i]) for i in range(a.size)]
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_SIGNED:
        return raw.value.i64.val
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_UNSIGNED:
        return raw.value.u64.val
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_BOOL:
        return raw.value.b8.val
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_FLOAT:
        return raw.value.f64.val
    if t == DDWAF_OBJ_TYPE.DDWAF_OBJ_NULL or t == DDWAF_OBJ_TYPE.DDWAF_OBJ_INVALID:
        return None
    log.debug("ddwaf_object decode: unknown object type: %r", t)
    return None


#
# Direct-to-slot encoder for the ctypes backend: fills a single root WafObject in place
# without allocating per-child WafObject wrappers or memmoving elements.
#


def _build_sequence_slot(
    slot: Any,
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
    _ddwaf_object_set_array(slot, min(len(struct), max_objects), _DEFAULT_ALLOCATOR)
    for counter_object, elt in enumerate(struct):
        if counter_object >= max_objects:
            observator.set_container_size(len(struct))
            break
        child = _ddwaf_object_insert(slot, _DEFAULT_ALLOCATOR)
        _build_slot(child, elt, observator, max_objects, max_depth - 1, max_string_length)


def _build_mapping_slot(
    slot: Any,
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
    _ddwaf_object_set_map(slot, min(len(struct), max_objects), _DEFAULT_ALLOCATOR)
    counter_object = 0
    for key, val in struct.items():
        kt = type(key)
        if kt is str:
            res_key = key.encode("UTF-8", errors="ignore")
        elif kt is _Bytes:
            res_key = key
        else:  # discards non string keys
            continue
        if counter_object >= max_objects:
            observator.set_container_size(len(struct))
            break
        if len(res_key) > max_string_length:
            observator.set_string_length(len(res_key))
            res_key = res_key[:max_string_length]
        child = _ddwaf_object_insert_key(slot, res_key, len(res_key), _DEFAULT_ALLOCATOR)
        _build_slot(child, val, observator, max_objects, max_depth - 1, max_string_length)
        counter_object += 1


def _build_slot(
    slot: Any,
    struct: Any,
    observator: _observator,
    max_objects: int,
    max_depth: int,
    max_string_length: int,
) -> None:
    t = type(struct)
    if t is dict:
        _build_mapping_slot(slot, struct, observator, max_objects, max_depth, max_string_length)
    elif t is str:
        encoded = struct.encode("UTF-8", errors="ignore")
        if len(encoded) > max_string_length:
            observator.set_string_length(len(encoded))
            encoded = encoded[:max_string_length]
        _ddwaf_object_set_string(slot, encoded, len(encoded), _DEFAULT_ALLOCATOR)
    elif t is list:
        _build_sequence_slot(slot, struct, observator, max_objects, max_depth, max_string_length)
    elif t is int:
        _ddwaf_object_set_signed(slot, struct)
    elif t is bool:
        _ddwaf_object_set_bool(slot, struct)
    elif t is float:
        _ddwaf_object_set_float(slot, struct)
    elif t is _Bytes:
        if len(struct) > max_string_length:
            observator.set_string_length(len(struct))
            struct = struct[:max_string_length]
        _ddwaf_object_set_string(slot, struct, len(struct), _DEFAULT_ALLOCATOR)
    elif struct is None:
        _ddwaf_object_set_null(slot)
    elif isinstance(struct, Sequence):
        _build_sequence_slot(slot, struct, observator, max_objects, max_depth, max_string_length)
    elif isinstance(struct, Mapping):
        _build_mapping_slot(slot, struct, observator, max_objects, max_depth, max_string_length)
    else:
        encoded = str(struct).encode("UTF-8", errors="ignore")
        if len(encoded) > max_string_length:
            observator.set_string_length(len(encoded))
            encoded = encoded[:max_string_length]
        _ddwaf_object_set_string(slot, encoded, len(encoded), _DEFAULT_ALLOCATOR)


def encode_object(
    struct: Optional[DDWafInputType] = None,
    observator: Optional[_observator] = None,
    max_objects: int = DDWAF_MAX_CONTAINER_SIZE,
    max_depth: int = DDWAF_MAX_CONTAINER_DEPTH,
    max_string_length: int = DDWAF_MAX_STRING_LENGTH,
) -> "WafObject":
    """Encode a Python value directly into a single owned WafObject."""
    _ensure_loaded()
    if observator is None:
        observator = _observator()
    obj = WafObject(_ddwaf_object())
    _build_slot(ctypes.byref(obj._raw), struct, observator, max_objects, max_depth, max_string_length)
    return obj


#
# Function prototypes (bound lazily by load())
#

_ddwaf_get_default_allocator: Callable[[], _ddwaf_allocator]
_ddwaf_object_destroy: Callable[[_ddwaf_object, _ddwaf_allocator], None]
_ddwaf_destroy: Callable[[_ddwaf_handle], None]
_ddwaf_known_addresses: Callable[[_ddwaf_handle, ctypes.c_uint32], "ctypes._Pointer[ctypes.c_char_p]"]
_ddwaf_context_init: Callable[[_ddwaf_handle, _ddwaf_allocator], _ddwaf_context]
_ddwaf_context_eval: Callable[[_ddwaf_context, _ddwaf_object, _ddwaf_allocator, _ddwaf_object, Any], int]
_ddwaf_context_destroy: Callable[[_ddwaf_context], None]
_ddwaf_subcontext_init: Callable[[_ddwaf_context], _ddwaf_subcontext]
_ddwaf_subcontext_eval: Callable[[_ddwaf_subcontext, _ddwaf_object, _ddwaf_allocator, _ddwaf_object, Any], int]
_ddwaf_subcontext_destroy: Callable[[_ddwaf_subcontext], None]
_ddwaf_builder_init: Callable[[], _ddwaf_builder]
_ddwaf_builder_add_or_update_config: Callable[[_ddwaf_builder, bytes, int, _ddwaf_object, _ddwaf_object], bool]
_ddwaf_builder_remove_config: Callable[[_ddwaf_builder, bytes, int], bool]
_ddwaf_builder_build_instance: Callable[[_ddwaf_builder], _ddwaf_handle]
_ddwaf_builder_get_config_paths: Callable[[_ddwaf_builder, None, Optional[bytes], int], int]
_ddwaf_builder_destroy: Callable[[_ddwaf_builder], None]
_ddwaf_object_set_string: Callable[[Any, bytes, int, _ddwaf_allocator], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_signed: Callable[[Any, int], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_unsigned: Callable[[Any, int], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_bool: Callable[[Any, bool], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_float: Callable[[Any, float], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_null: Callable[[Any], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_array: Callable[[Any, int, _ddwaf_allocator], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_set_map: Callable[[Any, int, _ddwaf_allocator], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_insert: Callable[[Any, _ddwaf_allocator], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_insert_key: Callable[[Any, bytes, int, _ddwaf_allocator], "ctypes._Pointer[_ddwaf_object]"]
_ddwaf_object_from_json: Callable[[_ddwaf_object, bytes, int, _ddwaf_allocator], bool]
_ddwaf_get_version: Callable[[], bytes]


def _bind_functions(library: ctypes.CDLL) -> None:
    global _ddwaf, _DEFAULT_ALLOCATOR
    global _ddwaf_get_default_allocator, _ddwaf_object_destroy
    global _ddwaf_destroy, _ddwaf_known_addresses
    global _ddwaf_context_init, _ddwaf_context_eval, _ddwaf_context_destroy
    global _ddwaf_subcontext_init, _ddwaf_subcontext_eval, _ddwaf_subcontext_destroy
    global _ddwaf_builder_init, _ddwaf_builder_add_or_update_config, _ddwaf_builder_remove_config
    global _ddwaf_builder_build_instance, _ddwaf_builder_get_config_paths, _ddwaf_builder_destroy
    global _ddwaf_object_set_string, _ddwaf_object_set_signed, _ddwaf_object_set_unsigned
    global _ddwaf_object_set_bool, _ddwaf_object_set_float, _ddwaf_object_set_null
    global _ddwaf_object_set_array, _ddwaf_object_set_map
    global _ddwaf_object_insert, _ddwaf_object_insert_key, _ddwaf_object_from_json
    global _ddwaf_get_version

    _ddwaf = library

    _ddwaf_get_default_allocator = ctypes.CFUNCTYPE(_ddwaf_allocator)(
        ("ddwaf_get_default_allocator", library),
        (),
    )
    _DEFAULT_ALLOCATOR = _ddwaf_get_default_allocator()

    _ddwaf_object_destroy = ctypes.CFUNCTYPE(None, _ddwaf_object_p, _ddwaf_allocator)(
        ("ddwaf_object_destroy", library),
        ((1, "object"), (1, "alloc")),
    )

    _ddwaf_destroy = ctypes.CFUNCTYPE(None, _ddwaf_handle)(
        ("ddwaf_destroy", library),
        ((1, "handle"),),
    )

    _ddwaf_known_addresses = ctypes.CFUNCTYPE(
        ctypes.POINTER(ctypes.c_char_p), _ddwaf_handle, ctypes.POINTER(ctypes.c_uint32)
    )(
        ("ddwaf_known_addresses", library),
        ((1, "handle"), (1, "size")),
    )

    _ddwaf_context_init = ctypes.CFUNCTYPE(_ddwaf_context, _ddwaf_handle, _ddwaf_allocator)(
        ("ddwaf_context_init", library),
        ((1, "handle"), (1, "output_alloc")),
    )

    _ddwaf_context_eval = ctypes.CFUNCTYPE(
        ctypes.c_int, _ddwaf_context, _ddwaf_object_p, _ddwaf_allocator, _ddwaf_object_p, ctypes.c_uint64
    )(
        ("ddwaf_context_eval", library),
        ((1, "context"), (1, "data"), (1, "alloc"), (1, "result"), (1, "timeout")),
    )

    _ddwaf_context_destroy = ctypes.CFUNCTYPE(None, _ddwaf_context)(
        ("ddwaf_context_destroy", library),
        ((1, "context"),),
    )

    _ddwaf_subcontext_init = ctypes.CFUNCTYPE(_ddwaf_subcontext, _ddwaf_context)(
        ("ddwaf_subcontext_init", library),
        ((1, "context"),),
    )

    _ddwaf_subcontext_eval = ctypes.CFUNCTYPE(
        ctypes.c_int, _ddwaf_subcontext, _ddwaf_object_p, _ddwaf_allocator, _ddwaf_object_p, ctypes.c_uint64
    )(
        ("ddwaf_subcontext_eval", library),
        ((1, "subcontext"), (1, "data"), (1, "alloc"), (1, "result"), (1, "timeout")),
    )

    _ddwaf_subcontext_destroy = ctypes.CFUNCTYPE(None, _ddwaf_subcontext)(
        ("ddwaf_subcontext_destroy", library),
        ((1, "subcontext"),),
    )

    _ddwaf_builder_init = ctypes.CFUNCTYPE(_ddwaf_builder)(
        ("ddwaf_builder_init", library),
        (),
    )

    _ddwaf_builder_add_or_update_config = ctypes.CFUNCTYPE(
        ctypes.c_bool, _ddwaf_builder, ctypes.c_char_p, ctypes.c_uint32, _ddwaf_object_p, _ddwaf_object_p
    )(
        ("ddwaf_builder_add_or_update_config", library),
        ((1, "builder"), (1, "path"), (1, "path_len"), (1, "config"), (1, "diagnostics")),
    )

    _ddwaf_builder_remove_config = ctypes.CFUNCTYPE(ctypes.c_bool, _ddwaf_builder, ctypes.c_char_p, ctypes.c_uint32)(
        ("ddwaf_builder_remove_config", library),
        ((1, "builder"), (1, "path"), (1, "path_len")),
    )

    _ddwaf_builder_build_instance = ctypes.CFUNCTYPE(_ddwaf_handle, _ddwaf_builder)(
        ("ddwaf_builder_build_instance", library),
        ((1, "builder"),),
    )

    _ddwaf_builder_get_config_paths = ctypes.CFUNCTYPE(
        ctypes.c_uint32, _ddwaf_builder, _ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32
    )(
        ("ddwaf_builder_get_config_paths", library),
        ((1, "builder"), (1, "paths"), (1, "filter"), (1, "filter_len")),
    )

    _ddwaf_builder_destroy = ctypes.CFUNCTYPE(None, _ddwaf_builder)(
        ("ddwaf_builder_destroy", library),
        ((1, "builder"),),
    )

    _ddwaf_object_set_string = ctypes.CFUNCTYPE(
        _ddwaf_object_p, _ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32, _ddwaf_allocator
    )(
        ("ddwaf_object_set_string", library),
        ((1, "object"), (1, "string"), (1, "length"), (1, "alloc")),
    )

    _ddwaf_object_set_signed = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, ctypes.c_int64)(
        ("ddwaf_object_set_signed", library),
        ((1, "object"), (1, "value")),
    )

    _ddwaf_object_set_unsigned = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, ctypes.c_uint64)(
        ("ddwaf_object_set_unsigned", library),
        ((1, "object"), (1, "value")),
    )

    _ddwaf_object_set_bool = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, ctypes.c_bool)(
        ("ddwaf_object_set_bool", library),
        ((1, "object"), (1, "value")),
    )

    _ddwaf_object_set_float = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, ctypes.c_double)(
        ("ddwaf_object_set_float", library),
        ((1, "object"), (1, "value")),
    )

    _ddwaf_object_set_null = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p)(
        ("ddwaf_object_set_null", library),
        ((1, "object"),),
    )

    _ddwaf_object_set_array = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, ctypes.c_uint16, _ddwaf_allocator)(
        ("ddwaf_object_set_array", library),
        ((1, "object"), (1, "capacity"), (1, "alloc")),
    )

    _ddwaf_object_set_map = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, ctypes.c_uint16, _ddwaf_allocator)(
        ("ddwaf_object_set_map", library),
        ((1, "object"), (1, "capacity"), (1, "alloc")),
    )

    _ddwaf_object_insert = ctypes.CFUNCTYPE(_ddwaf_object_p, _ddwaf_object_p, _ddwaf_allocator)(
        ("ddwaf_object_insert", library),
        ((1, "array"), (1, "alloc")),
    )

    _ddwaf_object_insert_key = ctypes.CFUNCTYPE(
        _ddwaf_object_p, _ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32, _ddwaf_allocator
    )(
        ("ddwaf_object_insert_key", library),
        ((1, "map"), (1, "key"), (1, "length"), (1, "alloc")),
    )

    _ddwaf_object_from_json = ctypes.CFUNCTYPE(
        ctypes.c_bool, _ddwaf_object_p, ctypes.c_char_p, ctypes.c_uint32, _ddwaf_allocator
    )(
        ("ddwaf_object_from_json", library),
        ((1, "output"), (1, "json_str"), (1, "length"), (1, "alloc")),
    )

    _ddwaf_get_version = ctypes.CFUNCTYPE(ctypes.c_char_p)(
        ("ddwaf_get_version", library),
        (),
    )


#
# Owned, Rust-shaped resource wrappers
#


class WafObject(_NonCopyable):
    """Owned libddwaf value, freed automatically on drop or moved on container insert / eval."""

    __slots__ = ("_raw", "_owned", "_borrows", "_state_lock")

    def __init__(self, _raw: _ddwaf_object) -> None:
        self._raw = _raw
        self._owned = True
        self._borrows = 0
        self._state_lock: threading_Lock = threading_Lock()

    @contextlib.contextmanager
    def _borrow(self) -> Iterator[_ddwaf_object]:
        with self._state_lock:
            if not self._owned:
                raise ValueError("WafObject has already been consumed")
            self._borrows += 1
        try:
            yield self._raw
        finally:
            with self._state_lock:
                self._borrows -= 1

    def _take(self) -> _ddwaf_object:
        with self._state_lock:
            if not self._owned:
                raise ValueError("WafObject has already been consumed")
            if self._borrows > 0:
                raise RuntimeError("Cannot consume WafObject while it is borrowed")
            self._owned = False
            return self._raw

    @classmethod
    def null(cls) -> "WafObject":
        _ensure_loaded()
        raw = _ddwaf_object()
        _ddwaf_object_set_null(ctypes.byref(raw))
        return cls(raw)

    @classmethod
    def bool(cls, value: bool) -> "WafObject":
        _ensure_loaded()
        raw = _ddwaf_object()
        _ddwaf_object_set_bool(ctypes.byref(raw), bool(value))
        return cls(raw)

    @classmethod
    def signed(cls, value: int) -> "WafObject":
        _ensure_loaded()
        raw = _ddwaf_object()
        _ddwaf_object_set_signed(ctypes.byref(raw), value)
        return cls(raw)

    @classmethod
    def unsigned(cls, value: int) -> "WafObject":
        _ensure_loaded()
        raw = _ddwaf_object()
        _ddwaf_object_set_unsigned(ctypes.byref(raw), value)
        return cls(raw)

    @classmethod
    def float(cls, value: float) -> "WafObject":
        _ensure_loaded()
        raw = _ddwaf_object()
        _ddwaf_object_set_float(ctypes.byref(raw), value)
        return cls(raw)

    @classmethod
    def bytes(cls, value: _Bytes) -> "WafObject":
        raw_bytes, length = _checked_bytes(value)
        _ensure_loaded()
        raw = _ddwaf_object()
        _ddwaf_object_set_string(ctypes.byref(raw), raw_bytes, length, _DEFAULT_ALLOCATOR)
        return cls(raw)

    @classmethod
    def array(cls, items: Sequence["WafObject"]) -> "WafObject":
        if len(items) > DDWAF_OBJ_MAX_CAPACITY:
            raise ValueError(f"WafObject array exceeds max capacity ({DDWAF_OBJ_MAX_CAPACITY})")
        for item in items:
            if not isinstance(item, WafObject):
                raise TypeError(f"Expected WafObject item, got {type(item).__name__}")
            if not item._owned:
                raise ValueError("WafObject has already been consumed")
        _ensure_loaded()
        obj = cls(_ddwaf_object())
        ptr = ctypes.byref(obj._raw)
        _ddwaf_object_set_array(ptr, len(items), _DEFAULT_ALLOCATOR)
        for item in items:
            raw_item = item._take()
            slot = _ddwaf_object_insert(ptr, _DEFAULT_ALLOCATOR)
            if not slot:
                _ddwaf_object_destroy(raw_item, _DEFAULT_ALLOCATOR)
                raise MemoryError("Failed to insert element into ddwaf array")
            ctypes.memmove(slot, ctypes.byref(raw_item), _DDWAF_OBJECT_SIZE)
        return obj

    @classmethod
    def map(cls, entries: Sequence[tuple[_Bytes, "WafObject"]]) -> "WafObject":
        if len(entries) > DDWAF_OBJ_MAX_CAPACITY:
            raise ValueError(f"WafObject map exceeds max capacity ({DDWAF_OBJ_MAX_CAPACITY})")
        checked_entries: list[tuple[_Bytes, int, WafObject]] = []
        for key, val in entries:
            raw_key, key_len = _checked_bytes(key)
            if not isinstance(val, WafObject):
                raise TypeError(f"Expected WafObject value, got {type(val).__name__}")
            if not val._owned:
                raise ValueError("WafObject has already been consumed")
            checked_entries.append((raw_key, key_len, val))
        _ensure_loaded()
        obj = cls(_ddwaf_object())
        ptr = ctypes.byref(obj._raw)
        _ddwaf_object_set_map(ptr, len(checked_entries), _DEFAULT_ALLOCATOR)
        for raw_key, key_len, val in checked_entries:
            raw_val = val._take()
            slot = _ddwaf_object_insert_key(ptr, raw_key, key_len, _DEFAULT_ALLOCATOR)
            if not slot:
                _ddwaf_object_destroy(raw_val, _DEFAULT_ALLOCATOR)
                raise MemoryError("Failed to insert entry into ddwaf map")
            ctypes.memmove(slot, ctypes.byref(raw_val), _DDWAF_OBJECT_SIZE)
        return obj

    @classmethod
    def from_json(cls, data: _Bytes) -> Optional["WafObject"]:
        raw_bytes, length = _checked_bytes(data)
        _ensure_loaded()
        raw = _ddwaf_object()
        if not _ddwaf_object_from_json(raw, raw_bytes, length, _DEFAULT_ALLOCATOR):
            log.debug("Failed to create WafObject from JSON (%d bytes)", length)
            _ddwaf_object_destroy(raw, _DEFAULT_ALLOCATOR)
            return None
        return cls(raw)

    def to_python(self) -> DDWafOutputType:
        with self._borrow() as raw:
            return _decode_object(raw)

    def __repr__(self) -> str:
        try:
            return repr(self.to_python())
        except ValueError:
            return "<WafObject (consumed)>"

    def __del__(self) -> None:
        if getattr(self, "_owned", False):
            self._owned = False
            try:
                _ddwaf_object_destroy(self._raw, _DEFAULT_ALLOCATOR)
            except TypeError:
                log.debug("Failed to free WafObject", exc_info=True)


class Context(_NonCopyable):
    """Owned libddwaf evaluation context or subcontext.

    Retains a reference to its parent Handle so the native handle always outlives every
    context and subcontext derived from it (matching Arc<libddwaf::Handle> in Rust).
    """

    __slots__ = ("_handle", "_ctx", "_is_subcontext", "_lock")

    def __init__(self, handle: "Handle", ctx: _ddwaf_context, *, is_subcontext: bool = False) -> None:
        self._handle = handle
        self._ctx = ctx
        self._is_subcontext = is_subcontext
        # Serializes concurrent eval / subcontext calls on the same context: ctypes releases the
        # GIL, so thread-pool workers and the event loop can hit a shared context at once, which
        # libddwaf does not allow.
        self._lock: threading_Lock = threading_Lock()

    def subcontext(self) -> Optional["Context"]:
        if self._is_subcontext:
            raise RuntimeError("Cannot create a subcontext from a subcontext")
        with self._lock:
            raw_subctx = _ddwaf_subcontext_init(self._ctx)
        if not raw_subctx:
            return None
        return Context(self._handle, raw_subctx, is_subcontext=True)

    def eval(self, data: WafObject, timeout_us: int) -> EvalResult:
        if not isinstance(data, WafObject):
            raise TypeError(f"Expected WafObject, got {type(data).__name__}")
        if not isinstance(timeout_us, int) or isinstance(timeout_us, bool):
            raise TypeError(f"Expected int timeout_us, got {type(timeout_us).__name__}")
        if timeout_us < 0 or timeout_us > _UINT64_MAX:
            raise ValueError(f"timeout_us out of uint64 range: {timeout_us}")
        c_timeout = ctypes.c_uint64(timeout_us)
        result_raw = _ddwaf_object()
        eval_fn = _ddwaf_subcontext_eval if self._is_subcontext else _ddwaf_context_eval
        with self._lock:
            raw_input = data._take()
            try:
                error = eval_fn(self._ctx, raw_input, _DEFAULT_ALLOCATOR, result_raw, c_timeout)
            except BaseException:
                _ddwaf_object_destroy(result_raw, _DEFAULT_ALLOCATOR)
                raise

        # Input ownership after eval (ddwaf.h): OK/MATCH -> context owns it (freed on context
        # destroy); INVALID_OBJECT(-2) -> libddwaf already freed it (don't read/free);
        # INVALID_ARGUMENT(-1) -> not taken, free here; INTERNAL(-3) -> undefined, leave alone.
        if error == DDWAF_RET_CODE.DDWAF_ERR_INVALID_ARGUMENT:
            _ddwaf_object_destroy(raw_input, _DEFAULT_ALLOCATOR)

        try:
            decoded = _decode_object(result_raw)
        finally:
            _ddwaf_object_destroy(result_raw, _DEFAULT_ALLOCATOR)

        if error == DDWAF_RET_CODE.DDWAF_ERR_INTERNAL or not isinstance(decoded, dict):
            return EvalResult(return_code=error, valid=False)

        return EvalResult(
            return_code=error,
            events=decoded["events"],  # type: ignore[arg-type]
            actions=decoded["actions"],  # type: ignore[arg-type]
            duration_ns=decoded["duration"],  # type: ignore[arg-type]
            timeout=decoded["timeout"],  # type: ignore[arg-type]
            attributes=decoded["attributes"],  # type: ignore[arg-type]
            keep=decoded["keep"],  # type: ignore[arg-type]
            valid=True,
        )

    def __del__(self) -> None:
        ctx = getattr(self, "_ctx", None)
        if ctx:
            self._ctx = _ddwaf_context(0)
            destroy_fn = _ddwaf_subcontext_destroy if self._is_subcontext else _ddwaf_context_destroy
            try:
                destroy_fn(ctx)
            except TypeError:
                log.debug("Failed to free context", exc_info=True)


class Handle(_NonCopyable):
    """Owned compiled libddwaf ruleset handle."""

    __slots__ = ("_handle",)

    def __init__(self, handle: _ddwaf_handle) -> None:
        self._handle = handle

    def known_addresses(self) -> list[str]:
        size = ctypes.c_uint32()
        arr = _ddwaf_known_addresses(self._handle, size)
        if not arr or not size.value:
            return []
        return [arr[i].decode("UTF-8") for i in range(size.value)]

    def context(self) -> Optional[Context]:
        raw_ctx = _ddwaf_context_init(self._handle, _DEFAULT_ALLOCATOR)
        if not raw_ctx:
            return None
        return Context(self, raw_ctx, is_subcontext=False)

    def __del__(self) -> None:
        handle = getattr(self, "_handle", None)
        if handle:
            self._handle = _ddwaf_handle(0)
            try:
                _ddwaf_destroy(handle)
            except TypeError:
                log.debug("Failed to free handle", exc_info=True)


class Builder(_NonCopyable):
    """Owned libddwaf configuration builder."""

    __slots__ = ("_builder", "_lock")

    def __init__(self) -> None:
        _ensure_loaded()
        raw_builder = _ddwaf_builder_init()
        if not raw_builder:
            raise RuntimeError("Failed to initialize libddwaf builder")
        self._builder = raw_builder
        self._lock: threading_Lock = forksafe.Lock()

    def add_or_update_config(self, path: str, config: Union[_Bytes, WafObject]) -> tuple[bool, dict[str, Any]]:
        if isinstance(config, _Bytes):
            waf_config = WafObject.from_json(config)
            if waf_config is None:
                raise ValueError("Invalid JSON config")
        elif isinstance(config, WafObject):
            waf_config = config
        else:
            raise TypeError(f"Expected bytes or WafObject, got {type(config).__name__}")

        bin_path, path_len = _checked_bytes(path.encode("utf-8"))
        diagnostics_raw = _ddwaf_object()
        try:
            with waf_config._borrow() as raw_config:
                with self._lock:
                    ok = bool(
                        _ddwaf_builder_add_or_update_config(
                            self._builder, bin_path, path_len, raw_config, diagnostics_raw
                        )
                    )
            decoded = _decode_object(diagnostics_raw)
        finally:
            _ddwaf_object_destroy(diagnostics_raw, _DEFAULT_ALLOCATOR)
        diagnostics: dict[str, Any] = decoded if isinstance(decoded, dict) else {}
        return ok, diagnostics

    def remove_config(self, path: str) -> bool:
        bin_path, path_len = _checked_bytes(path.encode("utf-8"))
        with self._lock:
            return bool(_ddwaf_builder_remove_config(self._builder, bin_path, path_len))

    def config_paths_count(self, filter_str: Optional[str] = None) -> int:
        if filter_str is None:
            bin_filter: Optional[bytes] = None
            filter_len = 0
        else:
            bin_filter, filter_len = _checked_bytes(filter_str.encode("utf-8"))
        with self._lock:
            return int(_ddwaf_builder_get_config_paths(self._builder, None, bin_filter, filter_len))

    def build(self) -> Optional[Handle]:
        with self._lock:
            raw_handle = _ddwaf_builder_build_instance(self._builder)
        if not raw_handle:
            return None
        return Handle(raw_handle)

    def __del__(self) -> None:
        builder = getattr(self, "_builder", None)
        if builder:
            self._builder = _ddwaf_builder(0)
            try:
                _ddwaf_builder_destroy(builder)
            except TypeError:
                log.debug("Failed to free builder", exc_info=True)
