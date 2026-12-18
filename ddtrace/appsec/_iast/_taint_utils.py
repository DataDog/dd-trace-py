#!/usr/bin/env python3
from collections import abc
from reprlib import recursive_repr
from typing import Any
from typing import Callable
from typing import Literal
from typing import Optional
from typing import SupportsIndex
from typing import Union
from typing import overload

from ddtrace.appsec._iast._constants import TEXT_TYPES
from ddtrace.appsec._iast._iast_env import _get_iast_env
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config


DBAPI_PREFIXES = ("django-",)
_OriginPair = tuple[Union[OriginType, Literal[0]], Union[OriginType, Literal[0]]]
_SourceName = Union[str, bytes, bytearray, OriginType]
_Structure = Union[list[object], dict[object, object]]

log = get_logger(__name__)


def _should_taint(
    value: object, source_name: _SourceName, source_origin: OriginType, override_pyobject_tainted: bool
) -> bool:
    if not override_pyobject_tainted:
        return not is_pyobject_tainted(value)

    # The native map's address and value hash cannot establish object identity.
    # Only sources retained since tainting can safely keep existing secure marks.
    if isinstance(value, (str, bytes)):
        env = _get_iast_env()
        if env is None or env.iast_taint_source_objects.get(id(value)) is not value:
            return True
        ranges = get_tainted_ranges(value)
        if len(ranges) == 1:
            taint_range = ranges[0]
            source = taint_range.source
            if isinstance(source_name, (bytes, bytearray)):
                source_name = source_name.decode("utf-8", errors="ignore")
            elif isinstance(source_name, OriginType):
                source_name = origin_to_str(source_name)
            source_value = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else value
            try:
                if (
                    taint_range.start == 0
                    and taint_range.length == len(value)
                    and source.origin == source_origin
                    and source.name == source_name
                    and source.value == source_value
                ):
                    return False
            except UnicodeDecodeError:
                # Native source truncation can split a UTF-8 character, so equality is unknown.
                return True
    return True


# Non Lazy Tainting


# don't use dataclass that can create circular import problems here
# @dataclasses.dataclass
class _DeepTaintCommand:
    def __init__(
        self,
        source_key: Union[str, OriginType],
        obj: object,
        store_struct: _Structure,
        key: Optional[list[object]] = None,
        struct: Optional[_Structure] = None,
        is_key: bool = False,
    ) -> None:
        self.source_key = source_key
        self.obj = obj
        self.store_struct = store_struct
        self.key = key
        self.struct = struct
        self.is_key = is_key

    def store(self, value: object) -> None:
        if isinstance(self.store_struct, list):
            self.store_struct.append(value)
        elif isinstance(self.store_struct, dict):
            key = self.key[0] if self.key else None
            self.store_struct[key] = value
        else:
            raise ValueError(f"store_struct of type {type(self.store_struct)}")

    def post(self, struct: _Structure) -> "_DeepTaintCommand":
        return self.__class__(self.source_key, self.obj, self.store_struct, self.key, struct)


def build_new_tainted_object_from_generic_object(initial_object: object, wanted_object: _Structure) -> object:
    # Reconstructing framework containers relies on their runtime constructor signatures.
    constructor: Any = initial_object.__class__
    if constructor is wanted_object.__class__:
        return wanted_object
    # Custom tailor actions
    wanted_type = constructor.__module__, constructor.__name__
    if wanted_type in (("builtins", "tuple"), ("builtins", "frozendict")):
        return constructor(wanted_object)
    # Django
    if wanted_type == ("django.http.request", "HttpHeaders") and isinstance(wanted_object, dict):
        res = constructor({})
        headers: dict[object, tuple[object, object]] = {}
        for k, v in wanted_object.items():
            framework_key: Any = k
            headers[framework_key.lower()] = (k, v)
        res._store = headers
        return res
    if wanted_type == ("django.http.request", "QueryDict") and isinstance(wanted_object, dict):
        res = constructor()
        for k, v in wanted_object.items():
            dict.__setitem__(res, k, v)
        return res
    # Flask 2+
    if wanted_type == ("werkzeug.datastructures.structures", "ImmutableMultiDict"):
        return constructor(wanted_object)
    # Flask 1
    if wanted_type == ("werkzeug.datastructures", "ImmutableMultiDict"):
        return constructor(wanted_object)

    # if the class is unknown, return the initial object
    # this may prevent interned string to be tainted but ensure
    # that normal behavior of the code is not changed.
    return initial_object


def _taint_structure_eager(
    main_obj: object, source_key: OriginType, source_value: OriginType, override_pyobject_tainted: bool = False
) -> object:
    """taint any structured object
    use a queue like mechanism to avoid recursion
    Best effort: mutate mutable structures and rebuild immutable ones if possible.
    Overrides preserve matching immutable sources only while the request retains their identity.
    """
    if not main_obj:
        return main_obj

    result = None
    main_res: list[object] = []
    try:
        # Build child containers first, then store each completed container.
        stack = [_DeepTaintCommand(source_key, main_obj, main_res)]
        while stack:
            command = stack.pop()
            if command.struct is None:  # first processing of the object
                if not command.obj:
                    command.store(command.obj)
                elif isinstance(command.obj, TEXT_TYPES):
                    if _should_taint(
                        command.obj,
                        command.source_key,
                        source_key if command.is_key else source_value,
                        override_pyobject_tainted,
                    ):
                        new_obj = taint_pyobject(
                            pyobject=command.obj,
                            source_name=command.source_key,
                            source_value=command.obj,
                            source_origin=source_key if command.is_key else source_value,
                        )
                        command.store(new_obj)
                    else:
                        command.store(command.obj)
                elif isinstance(command.obj, abc.Mapping):
                    mapping_res: dict[object, object] = {}
                    stack.append(command.post(mapping_res))
                    # use dict fundamental enumeration if possible to bypass any override of custom classes
                    iterable = dict.items(command.obj) if isinstance(command.obj, dict) else command.obj.items()
                    todo = []
                    for k, v in list(iterable):
                        key_store: list[object] = []
                        todo.append(_DeepTaintCommand(str(k), k, key_store, is_key=True))
                        todo.append(_DeepTaintCommand(str(k), v, mapping_res, key_store))
                    stack.extend(reversed(todo))
                elif isinstance(command.obj, abc.Sequence):
                    sequence_res: list[object] = []
                    stack.append(command.post(sequence_res))
                    todo = [_DeepTaintCommand(command.source_key, v, sequence_res) for v in command.obj]
                    stack.extend(reversed(todo))
                else:
                    command.store(command.obj)
            else:
                command.store(build_new_tainted_object_from_generic_object(command.obj, command.struct))
    except Exception:
        log.debug("taint_structure error", exc_info=True)
        pass
    finally:
        result = main_res[0] if main_res else main_obj
    return result


# Lazy Tainting


def _is_tainted_struct(obj: object) -> bool:
    return hasattr(obj, "_origins")


def _unwrap_operand(obj: object) -> object:
    if hasattr(obj, "_origins"):
        proxy: Any = obj
        return proxy._obj
    return obj


def _source_name_for_key(key: object, origin: OriginType) -> str:
    """Return a non-empty UTF-8 source name for key, falling back to origin."""
    # Native PyObjectToString reads a NUL-terminated UTF-8 C string and rejects
    # empty results; fast-path common ASCII str keys without encoding.
    if type(key) is str and key and key[0] != "\x00" and key.isascii():
        return key
    # Check real C types before calling unbound builtin methods to avoid subclass
    # overrides and __class__-spoofing proxies (e.g. SimpleLazyObject).
    key_type = type(key)
    if issubclass(key_type, OriginType) and isinstance(key, OriginType):
        return origin_to_str(key)
    if issubclass(key_type, str) and isinstance(key, str):
        name = str.__str__(key)
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            name = ""
    elif issubclass(key_type, bytes) and isinstance(key, bytes):
        name = bytes.decode(key, "utf-8", errors="ignore")
    elif issubclass(key_type, bytearray) and isinstance(key, bytearray):
        name = bytearray.decode(key, "utf-8", errors="ignore")
    elif issubclass(key_type, int) and isinstance(key, int):
        try:
            name = str(key) if key_type is bool else int.__repr__(key)
        except ValueError:  # exceeds sys.int_max_str_digits
            name = ""
    else:
        name = ""
    return name if name and name[0] != "\x00" else origin_to_str(origin)


class LazyTaintList:
    """
    Encapsulate a list to lazily taint all content on any depth
    It will appear and act as the original list except for some additional private fields
    """

    def __init__(
        self,
        original_list: Union[abc.Sequence[object], "LazyTaintList"],
        origins: _OriginPair = (0, 0),
        override_pyobject_tainted: bool = False,
        source_name: _SourceName = "[]",
    ) -> None:
        # Follow the existing duck-typed proxy convention for framework containers.
        wrapped: Any = original_list
        self._obj: abc.Sequence[object] = wrapped._obj if _is_tainted_struct(wrapped) else wrapped
        self._origins = origins
        self._origin_value = origins[1] if origins[1] else OriginType.PARAMETER
        self._override_pyobject_tainted = override_pyobject_tainted
        self._source_name = source_name

    @property
    def _delegate(self) -> Any:
        # Proxy container operations beyond the ABC depend on the runtime container.
        return self._obj

    @overload
    def _taint(self, value: bytes) -> bytes: ...

    @overload
    def _taint(self, value: object) -> object: ...

    def _taint(self, value: object) -> object:
        if value:
            if isinstance(value, TEXT_TYPES):
                if _should_taint(value, self._source_name, self._origin_value, self._override_pyobject_tainted):
                    try:
                        # TODO: migrate this part to shift ranges instead of creating a new one
                        value = taint_pyobject(
                            pyobject=value,
                            source_name=self._source_name,
                            source_value=value,
                            source_origin=self._origin_value,
                        )
                    except SystemError:
                        # TODO: Find the root cause for
                        # SystemError: NULL object passed to Py_BuildValue
                        log.debug("IAST SystemError while tainting value: %s", value, exc_info=True)
                    except Exception:
                        log.debug("IAST Unexpected exception while tainting value", exc_info=True)
            elif isinstance(value, abc.Mapping) and not _is_tainted_struct(value):
                value = LazyTaintDict(
                    value, origins=self._origins, override_pyobject_tainted=self._override_pyobject_tainted
                )
            elif isinstance(value, abc.Sequence) and not _is_tainted_struct(value):
                value = LazyTaintList(
                    value,
                    origins=self._origins,
                    override_pyobject_tainted=self._override_pyobject_tainted,
                    source_name=self._source_name,
                )
        return value

    def __add__(self, other: object) -> "LazyTaintList":
        other = _unwrap_operand(other)
        return LazyTaintList(
            self._delegate + other,
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
            source_name=self._source_name,
        )

    __class__ = property(lambda self: list)  # type: ignore[assignment]

    def __contains__(self, item: object) -> bool:
        return item in self._obj

    def __delitem__(self, key: Union[SupportsIndex, slice]) -> None:
        del self._delegate[key]

    def __eq__(self, other: object) -> bool:
        other = _unwrap_operand(other)
        return self._obj == other

    def __ge__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate >= other

    def __getitem__(self, key: Union[int, slice]) -> object:
        return self._taint(self._obj[key])

    def __gt__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate > other

    def __iadd__(self, other: object) -> "LazyTaintList":
        other = _unwrap_operand(other)
        delegate = self._delegate
        delegate += other
        self._obj = delegate
        return self

    def __imul__(self, other: SupportsIndex) -> "LazyTaintList":
        delegate = self._delegate
        delegate *= other
        self._obj = delegate
        return self

    def __iter__(self) -> abc.Iterator[object]:
        return (self[i] for i in range(len(self._obj)))

    def __le__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate <= other

    def __len__(self) -> int:
        return len(self._obj)

    def __lt__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate < other

    def __mul__(self, other: SupportsIndex) -> "LazyTaintList":
        return LazyTaintList(
            self._delegate * other,
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
            source_name=self._source_name,
        )

    def __ne__(self, other: object) -> bool:
        other = _unwrap_operand(other)
        return self._obj != other

    def __radd__(self, other: object) -> "LazyTaintList":
        return LazyTaintList(
            other + self._delegate,
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
            source_name=self._source_name,
        )

    def __repr__(self) -> str:
        return repr(self._obj)

    def __reversed__(self) -> abc.Iterator[object]:
        return (self[i] for i in reversed(range(len(self._obj))))

    def __rmul__(self, other: SupportsIndex) -> "LazyTaintList":
        return self.__mul__(other)

    def __setitem__(self, key: Union[SupportsIndex, slice], value: object) -> None:
        self._delegate[key] = value

    def __str__(self) -> str:
        return str(self._obj)

    def append(self, item: object) -> None:
        self._delegate.append(item)

    def clear(self) -> None:
        # TODO: stop tainting in this case
        self._delegate.clear()

    def copy(self) -> "LazyTaintList":
        return LazyTaintList(
            self._delegate.copy(),
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
            source_name=self._source_name,
        )

    def count(self, value: object, /, *bounds: SupportsIndex) -> int:
        if not bounds:
            return self._obj.count(value)
        # Text sequences also accept start and end bounds.
        count: Callable[..., int] = self._delegate.count
        return count(value, *bounds)

    def extend(self, *args: abc.Iterable[object]) -> object:
        return self._delegate.extend(*args)

    def index(self, value: object, /, *bounds: int) -> int:
        return self._obj.index(value, *bounds)

    def insert(self, *args: object) -> object:
        return self._delegate.insert(*args)

    def pop(self, *args: SupportsIndex) -> object:
        return self._taint(self._delegate.pop(*args))

    def remove(self, *args: object) -> object:
        return self._delegate.remove(*args)

    def reverse(self, *args: object) -> object:
        return self._delegate.reverse(*args)

    def sort(self, *args: object, **kwargs: object) -> object:
        key = kwargs.get("key")
        if callable(key):

            def tainted_key(value: object) -> object:
                return key(self._taint(value))

            kwargs["key"] = tainted_key
        return self._delegate.sort(*args, **kwargs)

    # psycopg2 support
    def __conform__(self, proto: object) -> "LazyTaintList":
        return self

    def getquoted(self) -> bytes:
        import psycopg2.extensions as ext

        value: bytes = ext.adapt(self._obj).getquoted()
        return self._taint(value)


class _LazyTaintKeysView(abc.KeysView[object]):
    _mapping: "LazyTaintDict"

    def __init__(self, mapping: "LazyTaintDict") -> None:
        self._mapping = mapping

    @recursive_repr()
    def __repr__(self) -> str:
        return f"{type(self).__name__}({list(self._mapping._obj.keys())!r})"

    def __reversed__(self) -> abc.Iterator[object]:
        return reversed(self._mapping)


class _LazyTaintItemsView(abc.ItemsView[object, object]):
    _mapping: "LazyTaintDict"

    def __init__(self, mapping: "LazyTaintDict") -> None:
        self._mapping = mapping

    @recursive_repr()
    def __repr__(self) -> str:
        return f"{type(self).__name__}({list(self._mapping._obj.items())!r})"

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, tuple) or len(item) != 2:
            return False
        key, _ = item
        return key in self._mapping and super().__contains__(item)

    def __reversed__(self) -> abc.Iterator[tuple[object, object]]:
        for k in reversed(self._mapping):
            yield (k, self._mapping[k])


class _LazyTaintValuesView(abc.ValuesView[object]):
    _mapping: "LazyTaintDict"

    def __init__(self, mapping: "LazyTaintDict") -> None:
        self._mapping = mapping

    @recursive_repr()
    def __repr__(self) -> str:
        return f"{type(self).__name__}({list(self._mapping._obj.values())!r})"

    def __reversed__(self) -> abc.Iterator[object]:
        for k in reversed(self._mapping):
            yield self._mapping[k]


class LazyTaintDict:
    def __init__(
        self,
        original_dict: abc.Mapping[object, object],
        origins: _OriginPair = (0, 0),
        override_pyobject_tainted: bool = False,
    ) -> None:
        self._obj = original_dict
        self._origins = origins
        self._origin_key = origins[0] if origins[0] else OriginType.PARAMETER_NAME
        self._origin_value = origins[1] if origins[1] else OriginType.PARAMETER
        self._override_pyobject_tainted = override_pyobject_tainted

    @property
    def _delegate(self) -> Any:
        # Proxy container operations beyond the ABC depend on the runtime container.
        return self._obj

    def _taint(self, value: object, key: object, origin: Optional[OriginType] = None) -> object:
        if origin is None:
            origin = self._origin_value
        if value:
            if isinstance(value, TEXT_TYPES):
                source_name = _source_name_for_key(key, origin)
                if _should_taint(value, source_name, origin, self._override_pyobject_tainted):
                    try:
                        # TODO: migrate this part to shift ranges instead of creating a new one
                        value = taint_pyobject(
                            pyobject=value,
                            source_name=source_name,
                            source_value=value,
                            source_origin=origin,
                        )
                    except Exception:
                        log.debug("IAST Unexpected exception while tainting value", exc_info=True)
            elif isinstance(value, abc.Mapping) and not _is_tainted_struct(value):
                value = LazyTaintDict(
                    value, origins=self._origins, override_pyobject_tainted=self._override_pyobject_tainted
                )
            elif isinstance(value, abc.Sequence) and not _is_tainted_struct(value):
                value = LazyTaintList(
                    value,
                    origins=self._origins,
                    override_pyobject_tainted=self._override_pyobject_tainted,
                    source_name=_source_name_for_key(key, origin),
                )
        return value

    __class__ = property(lambda self: dict)  # type: ignore[assignment]

    def __contains__(self, item: object) -> bool:
        return item in self._obj

    def __delitem__(self, key: object) -> None:
        del self._delegate[key]

    def __eq__(self, other: object) -> bool:
        other = _unwrap_operand(other)
        return self._obj == other

    def __ge__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate >= other

    def __getitem__(self, key: object) -> object:
        return self._taint(self._obj[key], key)

    def __gt__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate > other

    def __ior__(self, other: object) -> "LazyTaintDict":
        other = _unwrap_operand(other)
        delegate = self._delegate
        delegate |= other
        self._obj = delegate
        return self

    def __iter__(self) -> abc.Iterator[object]:
        for k in self._obj.keys():
            yield self._taint(k, k, self._origin_key)

    def __le__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate <= other

    def __len__(self) -> int:
        return len(self._obj)

    def __lt__(self, other: object) -> object:
        other = _unwrap_operand(other)
        return self._delegate < other

    def __ne__(self, other: object) -> bool:
        other = _unwrap_operand(other)
        return self._obj != other

    def __or__(self, other: object) -> "LazyTaintDict":
        other = _unwrap_operand(other)
        return LazyTaintDict(
            self._delegate | other,
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
        )

    def __repr__(self) -> str:
        return repr(self._obj)

    def __reversed__(self) -> abc.Iterator[object]:
        return reversed(list(self))

    def __ror__(self, other: object) -> "LazyTaintDict":
        return LazyTaintDict(
            other | self._delegate,
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
        )

    def __setitem__(self, key: object, value: object) -> None:
        self._delegate[key] = value

    def __str__(self) -> str:
        return str(self._obj)

    def clear(self) -> None:
        # TODO: stop tainting in this case
        self._delegate.clear()

    def copy(self) -> "LazyTaintDict":
        return LazyTaintDict(
            self._delegate.copy(),
            origins=self._origins,
            override_pyobject_tainted=self._override_pyobject_tainted,
        )

    @classmethod
    def fromkeys(cls, iterable: abc.Iterable[object], value: object = None, /) -> dict[object, object]:
        return dict.fromkeys(iterable, value)

    def get(self, key: object, default: object = None) -> object:
        observer = object()
        res = self._obj.get(key, observer)
        if res is observer:
            return default
        return self._taint(res, key)

    def items(self) -> _LazyTaintItemsView:
        return _LazyTaintItemsView(self)

    def keys(self) -> _LazyTaintKeysView:
        return _LazyTaintKeysView(self)

    def pop(self, key: object, /, *args: object) -> object:
        if len(args) == 1:
            observer = object()
            value = self._delegate.pop(key, observer)
            if value is observer:
                return args[0]
        else:
            value = self._delegate.pop(key, *args)
        return self._taint(value, key)

    def popitem(self) -> tuple[object, object]:
        k, v = self._delegate.popitem()
        return self._taint(k, k, self._origin_key), self._taint(v, k)

    def remove(self, *args: object) -> object:
        return self._delegate.remove(*args)

    def setdefault(self, *args: object) -> object:
        return self._taint(self._delegate.setdefault(*args), args[0])

    def update(self, *args: object, **kargs: object) -> None:
        self._delegate.update(*args, **kargs)

    def values(self) -> _LazyTaintValuesView:
        return _LazyTaintValuesView(self)

    # Django Query Dict support
    def getlist(self, key: object, default: object = None) -> object:
        return self._taint(self._delegate.getlist(key, default=default), key)

    def setlist(self, key: object, list_: abc.Iterable[object]) -> None:
        self._delegate.setlist(key, list_)

    def appendlist(self, key: object, item: object) -> None:
        self._delegate.appendlist(key, item)

    def setlistdefault(self, key: object, default_list: Optional[abc.Iterable[object]] = None) -> object:
        return self._taint(self._delegate.setlistdefault(key, default_list=default_list), key)

    def lists(self) -> object:
        return self._taint(self._delegate.lists(), self._origin_value)

    def dict(self) -> "LazyTaintDict":
        return self

    def urlencode(self, safe: Optional[str] = None) -> object:
        return self._taint(self._delegate.urlencode(safe=safe), self._origin_value)


def _taint_structure_lazy(
    main_obj: object, origin_key: OriginType, origin_value: OriginType, override_pyobject_tainted: bool = False
) -> object:
    if isinstance(main_obj, abc.Mapping):
        return LazyTaintDict(main_obj, (origin_key, origin_value), override_pyobject_tainted)
    if isinstance(main_obj, abc.Sequence):
        return LazyTaintList(main_obj, (origin_key, origin_value), override_pyobject_tainted)
    return None


taint_structure = _taint_structure_lazy if asm_config._iast_lazy_taint else _taint_structure_eager


def taint_dictionary(
    origin_key: OriginType,
    origin_value: OriginType,
    original_func: Callable[..., object],
    instance: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> object:
    result = original_func(*args, **kwargs)

    return taint_structure(result, origin_key, origin_value, override_pyobject_tainted=True)
