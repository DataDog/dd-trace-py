"""Extracted from dd-trace-py (``ddtrace/internal/wrapping/__init__.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from collections.abc import Iterator
from types import CodeType
from types import FunctionType
from typing import Any
from typing import Callable
from typing import Optional
from typing import Protocol
from typing import cast
import weakref

import bytecode as bc
from bytecode import Instr

from _ddtrace_internal.assembly import Assembly
from _ddtrace_internal.compat import NEXT_PY_UNSUPPORTED_MSG
from _ddtrace_internal.compat import is_at_least_py
from _ddtrace_internal.compat import is_supported_python_version
from _ddtrace_internal.logger import get_logger
from _ddtrace_internal.threads import Lock
from _ddtrace_internal.utils.obfuscation import is_obfuscated_code
from _ddtrace_internal.wrapping.asyncs import wrap_async
from _ddtrace_internal.wrapping.generators import wrap_generator


log = get_logger(__name__)

# Each wrapping layer is described by a _WrappingLink stored in the __dict__ of
# the function that runs the trampoline. The links form the singly-linked list
# of wrapping layers: the link of f points at its inner copy, whose own link (if
# any) points at the next layer, and so on.
#
# Code objects are not tracked by the cyclic GC, so anything a trampoline holds
# in its co_consts is a GC root. The inner copy shares the closure, globals and
# defaults of f, so a strong constant reference to it (or to a wrapper that can
# reach f) turns any reference cycle through f into a leak (issue #22164).
# The trampoline therefore holds only a weak reference to the link, and the link
# is kept alive by f.__dict__, which the GC does traverse.
_LINK_ATTR = "__dd_wrapping_link__"
# Links of removed layers whose trampoline may still be running (see _retire).
_RETIRED_ATTR = "__dd_wrapping_retired__"
_wrapped_lock = Lock()


class _WrappingLink:
    """Strong home of the wrapper and inner copy of a single wrapping layer.

    Trampolines reference their link only weakly, because code objects are not
    tracked by the cyclic GC (see _LINK_ATTR).
    """

    __slots__ = ("wrapper", "wrapped", "owner", "__weakref__")

    def __init__(self, wrapper: "Wrapper", wrapped: FunctionType) -> None:
        self.wrapper = wrapper
        self.wrapped = wrapped
        # The function whose __dict__ owns this link, set by _set_link. Copies
        # of that __dict__ (e.g. functools.wraps) must not make other functions
        # look wrapped.
        self.owner: weakref.ref[FunctionType]

    # Copying a __dict__ that contains a link (e.g. deepcopy of an object
    # updated from a function's __dict__) must neither duplicate the layer nor
    # fail on the unpicklable inner copy. Copies resolve to "not wrapped".
    def __copy__(self) -> "_WrappingLink":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "_WrappingLink":
        return self

    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (type(None), ())


class _LinkRef(weakref.ref[_WrappingLink]):
    """The weak reference to a wrapping link that a trampoline holds as a constant.

    Weak references cannot be pickled, but cloudpickle serializes functions it
    cannot import by value, constants included (e.g. Ray Serve shipping an app
    with nested endpoints). The copy is rebuilt with a strong reference instead.
    """

    __slots__ = ()

    # Code objects hash and compare their constants. A weak reference hashes its
    # referent, so it cannot be hashed once released unless it was hashed before,
    # which would make the trampoline code unhashable. There is one reference per
    # link, so identity is equivalent.
    __hash__ = object.__hash__
    __eq__ = object.__eq__

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        link = self()
        if link is None:
            # The unpickled trampoline takes the same fallback as this one.
            return (_get_released_link_ref, ())
        return (_StrongLinkRef, (link.wrapper, link.wrapped))


def _released_link_ref() -> None:
    """Stand-in for a released _LinkRef in an unpickled trampoline."""
    return None


def _get_released_link_ref() -> Any:
    return _released_link_ref


class _StrongLinkRef:
    """Stand-in for _LinkRef in an unpickled trampoline.

    Holding the wrapper and the inner copy strongly gives the unpickled copy the
    behavior of a trampoline with plain constants. The copy is not registered as
    wrapped, since unpickling does not restore the link in its __dict__.
    """

    __slots__ = ("wrapper", "wrapped")

    def __init__(self, wrapper: "Wrapper", wrapped: FunctionType) -> None:
        self.wrapper = wrapper
        self.wrapped = wrapped

    def __call__(self) -> "_StrongLinkRef":
        return self

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        return (_StrongLinkRef, (self.wrapper, self.wrapped))


def _get_link(f: Any) -> Optional[_WrappingLink]:
    # Callers hold _wrapped_lock: wrap() moves a link to the inner copy (changing
    # its owner) before it installs the new link of f, so an unlocked read could
    # find f transiently unwrapped.
    try:
        link = f.__dict__.get(_LINK_ATTR)
    except AttributeError:
        return None
    if type(link) is _WrappingLink and link.owner() is f:
        return link
    return None


def _release(holder_ref: "weakref.ref[FunctionType]", key: int) -> None:
    holder = holder_ref()
    if holder is None:
        return
    # Only the entry is removed, never the dict: this runs from the GC, possibly
    # while _retire is between fetching the dict and storing into it, and a link
    # stored into a dict detached from holder would be freed straight away.
    retired = holder.__dict__.get(_RETIRED_ATTR)
    if type(retired) is dict:
        retired.pop(key, None)


def _retire(holder: FunctionType, trampoline: CodeType, link: _WrappingLink) -> None:
    """Keep the link of a layer removed from holder alive for as long as its trampoline.

    A thread may have entered the trampoline just before the layer was removed,
    without having dereferenced the link yet. Holding the link until the code
    object dies guarantees that such a call still finds it. The code object is
    normally referenced only by holder, so this usually releases the link as
    soon as the layer is removed. The link is held by holder.__dict__ rather
    than by the finalizer, whose registry is a GC root: a retired link reaches
    holder through its inner copy, so holding it from a root would leak holder
    if the trampoline outlived the removal.
    """
    key = id(link)
    holder.__dict__.setdefault(_RETIRED_ATTR, {})[key] = link
    weakref.finalize(trampoline, _release, weakref.ref(holder), key).atexit = False


def _set_link(f: FunctionType, link: Optional[_WrappingLink]) -> None:
    if link is None:
        f.__dict__.pop(_LINK_ATTR, None)
    else:
        link.owner = weakref.ref(f)
        f.__dict__[_LINK_ATTR] = link


class _IdentityWeakValueDictionary:
    """Maps code objects to functions by code-object identity, not equality.

    CodeType overrides __eq__/__hash__ (equal for structurally-identical code,
    e.g. two CodeType.replace() clones of the same original, or two exec()'d
    copies of identical source). A plain weakref.WeakValueDictionary keyed by
    CodeType would conflate such distinct objects, returning the wrong
    function for a given code object. This keys on id(code) instead, holding
    the code object strongly (it may otherwise be referenced only here, once
    the owning function's __code__ is replaced by wrapping) and the function
    weakly, so wrapped ephemeral functions are not kept alive by this mapping
    alone -- inspection.py falls back to gc.get_referrers on a miss.
    """

    __slots__ = ("_data",)

    def __init__(self) -> None:
        self._data: dict[int, tuple[CodeType, weakref.ref[FunctionType]]] = {}

    def _make_remove(self, code_id: int) -> Any:
        def remove(_ref: "weakref.ref[FunctionType]") -> None:
            self._data.pop(code_id, None)

        return remove

    def __setitem__(self, code: CodeType, function: FunctionType) -> None:
        code_id = id(code)
        self._data[code_id] = (code, weakref.ref(function, self._make_remove(code_id)))

    def __getitem__(self, code: CodeType) -> FunctionType:
        item = self._data.get(id(code))
        if item is not None:
            stored_code, ref = item
            if stored_code is code:
                function = ref()
                if function is not None:
                    return function
        raise KeyError(code)

    def clear(self) -> None:
        self._data.clear()


# Maps original code objects to the functions that own them. Written by
# link_function_to_code; read by functions_for_code in inspection.py.
_code_to_fn: _IdentityWeakValueDictionary = _IdentityWeakValueDictionary()


def link_function_to_code(code: CodeType, function: FunctionType) -> None:
    """Link a function to its original code object for fast reverse lookup."""
    _code_to_fn[code] = function


class WrappedFunction(Protocol):
    """A wrapped function."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        pass


Wrapper = Callable[[FunctionType, tuple[Any], dict[str, Any]], Any]


def _add(lineno: int) -> Instr:
    if is_at_least_py(3, 11):
        return Instr("BINARY_OP", bc.BinaryOp.ADD, lineno=lineno)

    return Instr("INPLACE_ADD", lineno=lineno)


def _call_unwrapped(f: FunctionType, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    return f(*args, **kwargs)


def _revive(code: CodeType, globals_: dict[str, Any], closure: Optional[tuple[Any, ...]]) -> _StrongLinkRef:
    """Stand in for a released wrapping link by calling the innermost code without any wrapper.

    A trampoline can run after the function that owns its link has been freed:
    a copy of the function made from its code object (e.g. FunctionType(f.__code__, ...)),
    or, before Python 3.11, a generator or coroutine resumed for the first time after
    its function was freed, since frames do not reference their function there. The
    wrappers are no longer reachable, so the call proceeds uninstrumented. The inner
    function is rebuilt with the closure cells of the running frame, so it shares
    the state of the function the trampoline belongs to. Defaults are not needed,
    because the trampoline passes every argument explicitly.
    """
    return _StrongLinkRef(_call_unwrapped, FunctionType(code, globals_, "<wrapped>", None, closure))


# Push the wrapper and the inner copy. The link is dereferenced from its weak
# reference (see _LINK_ATTR for why the constant is weak); if it has been
# released, _revive provides a replacement. {closure} is the closure of the
# frame, which _load_closure fills in for functions that have free variables.
HEAD = Assembly()
if is_at_least_py(3, 13):
    HEAD.parse(
        r"""
            resume                          0
            load_const                      {link}
            push_null
            call                            0
            copy                            1
            pop_jump_if_not_none            @alive
            pop_top
            load_const                      {revive}
            push_null
            load_const                      {code}
            load_const                      globals
            push_null
            call                            0
            load_const                      {closure}
            call                            3

        alive:
            copy                            1
            load_attr                       $wrapper
            swap                            2
            push_null
            swap                            2
            load_attr                       $wrapped
        """
    )

elif is_at_least_py(3, 12):
    HEAD.parse(
        r"""
            resume                          0
            push_null
            push_null
            load_const                      {link}
            call                            0
            copy                            1
            pop_jump_if_not_none            @alive
            pop_top
            push_null
            load_const                      {revive}
            load_const                      {code}
            push_null
            load_const                      globals
            call                            0
            load_const                      {closure}
            call                            3

        alive:
            copy                            1
            load_attr                       $wrapper
            swap                            2
            load_attr                       $wrapped
        """
    )

elif is_at_least_py(3, 11):
    HEAD.parse(
        r"""
            resume                          0
            push_null
            push_null
            load_const                      {link}
            precall                         0
            call                            0
            copy                            1
            pop_jump_forward_if_not_none    @alive
            pop_top
            push_null
            load_const                      {revive}
            load_const                      {code}
            push_null
            load_const                      globals
            precall                         0
            call                            0
            load_const                      {closure}
            precall                         3
            call                            3

        alive:
            copy                            1
            load_attr                       $wrapper
            swap                            2
            load_attr                       $wrapped
        """
    )

else:
    HEAD.parse(
        r"""
            load_const                      {link}
            call_function                   0
            dup_top
            load_const                      None
            is_op                           1
            pop_jump_if_true                @alive
            pop_top
            load_const                      {revive}
            load_const                      {code}
            load_const                      globals
            call_function                   0
            load_const                      {closure}
            call_function                   3

        alive:
            dup_top
            load_attr                       $wrapper
            rot_two
            load_attr                       $wrapped
        """
    )


# Stands for the closure of the frame in HEAD until _load_closure replaces it.
_CLOSURE = object()


def _load_closure(instrs: bc.Bytecode, code: CodeType, lineno: int) -> None:
    """Replace the closure placeholder of HEAD with the opcodes that build the frame's closure.

    The cells themselves are loaded, not their contents, so a function rebuilt by
    _revive shares the state of the function the trampoline belongs to.
    """
    index = next(n for n, instr in enumerate(instrs) if isinstance(instr, Instr) and instr.arg is _CLOSURE)
    # LOAD_CLOSURE is a pseudo-instruction for LOAD_FAST from 3.13.
    load = "LOAD_FAST" if is_at_least_py(3, 13) else "LOAD_CLOSURE"
    instrs[index : index + 1] = [
        *(Instr(load, bc.FreeVar(name), lineno=lineno) for name in code.co_freevars),  # type: ignore[attr-defined]
        Instr("BUILD_TUPLE", len(code.co_freevars), lineno=lineno),
    ]


_UPDATE_MAP_FAST = Assembly()
_UPDATE_MAP_DEREF = Assembly()
if is_at_least_py(3, 12):
    _UPDATE_MAP_FAST.parse(
        r"""
            copy                1
            load_method         $update
            load_fast           {varkwargsname}
            call                1
            pop_top
        """
    )
    _UPDATE_MAP_DEREF.parse(
        r"""
            copy                1
            load_method         $update
            load_deref          {varkwargsname}
            call                1
            pop_top
        """
    )
elif is_at_least_py(3, 11):
    _UPDATE_MAP_FAST.parse(
        r"""
            copy                1
            load_method         $update
            load_fast           {varkwargsname}
            precall             1
            call                1
            pop_top
        """
    )
    _UPDATE_MAP_DEREF.parse(
        r"""
            copy                1
            load_method         $update
            load_deref          {varkwargsname}
            precall             1
            call                1
            pop_top
        """
    )
else:
    _UPDATE_MAP_FAST.parse(
        r"""
            dup_top
            load_attr           $update
            load_fast           {varkwargsname}
            call_function       1
            pop_top
        """
    )
    _UPDATE_MAP_DEREF.parse(
        r"""
            dup_top
            load_attr           $update
            load_deref          {varkwargsname}
            call_function       1
            pop_top
        """
    )


def _generate_update_map(name: str, code: CodeType, lineno: int) -> Iterator[Any]:
    """Yield opcodes to call ``dict.update(name)`` where ``name`` may be a cell var."""
    if is_at_least_py(3, 11) and name in code.co_cellvars:
        yield from _UPDATE_MAP_DEREF.bind({"varkwargsname": bc.CellVar(name)}, lineno=lineno)  # type: ignore[attr-defined]
    else:
        yield from _UPDATE_MAP_FAST.bind({"varkwargsname": name}, lineno=lineno)


CALL_RETURN = Assembly()
if is_at_least_py(3, 12):
    CALL_RETURN.parse(
        r"""
            call                {arg}
            return_value
        """
    )

elif is_at_least_py(3, 11):
    CALL_RETURN.parse(
        r"""
            precall             {arg}
            call                {arg}
            return_value
        """
    )

else:
    CALL_RETURN.parse(
        r"""
            call_function       {arg}
            return_value
        """
    )


FIRSTLINENO_OFFSET = int(is_at_least_py(3, 11))


def _load_var(name: str, code: CodeType, lineno: int) -> Instr:
    """Return the correct load instruction for a function parameter.

    On Python 3.11+, parameters captured by inner closures become cell
    variables and must be loaded with LOAD_DEREF instead of LOAD_FAST.
    """
    if is_at_least_py(3, 11) and name in code.co_cellvars:
        return Instr("LOAD_DEREF", bc.CellVar(name), lineno=lineno)  # type: ignore[attr-defined]
    return Instr("LOAD_FAST", name, lineno=lineno)


def generate_posargs(code: CodeType) -> Iterator[Any]:
    """Generate the opcodes for building the positional arguments tuple."""
    varnames = code.co_varnames
    lineno = code.co_firstlineno + FIRSTLINENO_OFFSET
    varargs = bool(code.co_flags & bc.CompilerFlags.VARARGS)
    nargs = code.co_argcount
    varargsname: Optional[str] = varnames[nargs + code.co_kwonlyargcount] if varargs else None

    if nargs:  # posargs [+ varargs]
        yield from (_load_var(argname, code, lineno) for argname in varnames[:nargs])

        yield Instr("BUILD_TUPLE", nargs, lineno=lineno)
        if varargsname is not None:
            yield _load_var(varargsname, code, lineno)
            yield _add(lineno)

    elif varargsname is not None:  # varargs
        yield _load_var(varargsname, code, lineno)

    else:  # ()
        yield Instr("BUILD_TUPLE", 0, lineno=lineno)


def generate_kwargs(code: CodeType) -> Iterator[Any]:
    """Generate the opcodes for building the keyword arguments dictionary."""
    flags = code.co_flags
    varnames = code.co_varnames
    lineno = code.co_firstlineno + FIRSTLINENO_OFFSET
    varargs = bool(flags & bc.CompilerFlags.VARARGS)
    varkwargs = bool(flags & bc.CompilerFlags.VARKEYWORDS)
    nargs = code.co_argcount
    kwonlyargs = code.co_kwonlyargcount
    varkwargsname: Optional[str] = varnames[nargs + kwonlyargs + varargs] if varkwargs else None

    if kwonlyargs:
        for arg in varnames[nargs : nargs + kwonlyargs]:  # kwargs [+ varkwargs]
            yield Instr("LOAD_CONST", arg, lineno=lineno)
            yield _load_var(arg, code, lineno)
        yield Instr("BUILD_MAP", kwonlyargs, lineno=lineno)
        if varkwargsname is not None:
            yield from _generate_update_map(varkwargsname, code, lineno)

    elif varkwargsname is not None:  # varkwargs
        yield _load_var(varkwargsname, code, lineno)

    else:  # {}
        yield Instr("BUILD_MAP", 0, lineno=lineno)


def wrap_bytecode(link: _LinkRef, wrapped: FunctionType, revive_code: CodeType) -> bc.Bytecode:
    """Wrap a function with a wrapper function.

    The wrapper function expects the wrapped function as the first argument,
    followed by the tuple of arguments and the dictionary of keyword arguments.
    The nature of the wrapped function is also honored, meaning that a generator
    function will return a generator function, and a coroutine function will
    return a coroutine function, and so on. The signature is also preserved to
    avoid breaking, e.g., usages of the ``inspect`` module.

    The trampoline calls revive_code without any wrapper if the link has been
    released (see _revive).
    """
    # wrap() trampoline is live through the rolling runtime ceiling.
    if not is_supported_python_version():
        raise NotImplementedError(NEXT_PY_UNSUPPORTED_MSG)

    code = wrapped.__code__
    lineno = code.co_firstlineno + FIRSTLINENO_OFFSET

    # Push the wrapper function that is to be called and the wrapped function to
    # be passed as first argument.
    instrs = HEAD.bind(
        {"link": link, "revive": _revive, "code": revive_code, "closure": _CLOSURE if code.co_freevars else None},
        lineno=lineno,
    )
    if code.co_freevars:
        _load_closure(instrs, code, lineno)

    # Add positional arguments
    instrs.extend(generate_posargs(code))

    # Add keyword arguments
    instrs.extend(generate_kwargs(code))

    # Call the wrapper function with the wrapped function, the positional and
    # keyword arguments, and return the result. This is equivalent to
    #
    #   >>> return wrapper(wrapped, args, kwargs)
    instrs.extend(CALL_RETURN.bind({"arg": 3}, lineno=lineno))

    # Include code for handling free/cell variables, if needed
    if is_at_least_py(3, 11):
        if code.co_cellvars:
            instrs[0:0] = [Instr("MAKE_CELL", bc.CellVar(_), lineno=lineno) for _ in code.co_cellvars]  # type: ignore[attr-defined]

        if code.co_freevars:
            instrs.insert(0, Instr("COPY_FREE_VARS", len(code.co_freevars), lineno=lineno))

    # If the function has special flags set, like the generator, async generator
    # or coroutine, inject unraveling code before the return opcode.
    if (bc.CompilerFlags.GENERATOR & code.co_flags) and not (bc.CompilerFlags.COROUTINE & code.co_flags):
        wrap_generator(instrs, code, lineno)
    else:
        wrap_async(instrs, code, lineno)

    return instrs


def wrap(f: FunctionType, wrapper: Wrapper) -> WrappedFunction:
    """Wrap a function with a wrapper.

    The wrapper expects the function as first argument, followed by the tuple
    of positional arguments and the dict of keyword arguments.

    Note that this changes the behavior of the original function with the
    wrapper function, instead of creating a new function object.
    """
    if not is_supported_python_version():
        raise NotImplementedError(NEXT_PY_UNSUPPORTED_MSG)

    if is_obfuscated_code(f.__code__):
        log.warning("Cannot wrap %r: code object appears to be obfuscated (e.g. by PyArmor)", f.__code__.co_name)
        return cast(WrappedFunction, f)

    wrapped = FunctionType(
        code := f.__code__,
        f.__globals__,
        "<wrapped>",
        f.__defaults__,
        f.__closure__,
    )
    wrapped.__kwdefaults__ = f.__kwdefaults__

    link = _WrappingLink(wrapper, wrapped)

    # If the link is ever released, the trampoline runs the code of the
    # innermost copy instead, since the links of all the inner layers belong to
    # the same released chain. Referencing the trampoline of the previous layer
    # instead would keep it alive, and with it the link of that layer once it
    # is unwrapped (see _retire).
    innermost = f
    with _wrapped_lock:
        inner_link = _get_link(innermost)
        while inner_link is not None:
            innermost = inner_link.wrapped
            inner_link = _get_link(innermost)

    flags = code.co_flags
    nargs = (
        (argcount := code.co_argcount)
        + (kwonlycount := code.co_kwonlyargcount)
        + bool(flags & bc.CompilerFlags.VARARGS)
        + bool(flags & bc.CompilerFlags.VARKEYWORDS)
    )

    # Wrap the wrapped function with the wrapper
    wrapped_code = wrap_bytecode(_LinkRef(link), wrapped, innermost.__code__)

    # Copy over the code attributes
    wrapped_code.argcount = argcount
    wrapped_code.argnames = list(code.co_varnames[:nargs])
    wrapped_code.filename = code.co_filename
    wrapped_code.freevars = list(code.co_freevars)
    wrapped_code.flags = bc.CompilerFlags(flags)
    wrapped_code.kwonlyargcount = kwonlycount
    wrapped_code.name = code.co_name
    wrapped_code.posonlyargcount = code.co_posonlyargcount
    if is_at_least_py(3, 11):
        wrapped_code.cellvars = list(code.co_cellvars)
        wrapped_code.qualname = code.co_qualname  # type: ignore[attr-defined]

    trampoline = wrapped_code.to_code()

    # DEV: Multiple wrapping is implemented as a singly-linked list of links.
    # The inner copy runs the current code of f, so it takes over the link (if
    # any) that the current code dereferences. The link must be installed
    # before the code swap so that the new trampoline never finds it dead.
    with _wrapped_lock:
        outer = _get_link(f)
        _set_link(wrapped, outer)
        _set_link(f, link)
        f.__code__ = trampoline

    # Link the original code object to the original function. When f was
    # already wrapped, code is the trampoline of the previous layer: registering
    # it would hold it strongly for the lifetime of f, which keeps the link of
    # that layer retired forever once it is unwrapped (see _retire).
    if outer is None:
        link_function_to_code(code, f)

    return cast(WrappedFunction, f)


def _unwrap_method(f: Any) -> Any:
    """Return the underlying function if *f* is a bound or unbound method."""
    func = getattr(f, "__func__", f)
    return func


def is_wrapped(f: FunctionType) -> bool:
    """Check if a function is wrapped with any wrapper."""
    with _wrapped_lock:
        return _get_link(_unwrap_method(f)) is not None


def _layers(f: Any) -> list[tuple[FunctionType, _WrappingLink]]:
    """Return the wrapping layers of f, outermost first, as (holder, link) pairs.

    The caller holds _wrapped_lock.
    """
    layers = []
    link = _get_link(f)
    while link is not None:
        layers.append((f, link))
        f = link.wrapped
        link = _get_link(f)
    return layers


def _is_wrapper(candidate: Wrapper, wrapper: Wrapper) -> bool:
    # Wrappers are compared outside _wrapped_lock: a callable object may define
    # __eq__ in terms of wrapping functions, which would deadlock on the lock.
    return candidate is wrapper or candidate == wrapper


def is_wrapped_with(f: FunctionType, wrapper: Wrapper) -> bool:
    """Check if a function is wrapped with a specific wrapper."""
    with _wrapped_lock:
        layers = _layers(_unwrap_method(f))
    return any(_is_wrapper(link.wrapper, wrapper) for _, link in layers)


def unwrap(wf: WrappedFunction, wrapper: Wrapper) -> FunctionType:
    """Unwrap a wrapped function.

    This is the reverse of :func:`wrap`. In case of multiple wrapping layers,
    this will unwrap the one that uses ``wrapper`` and return the function it
    was removed from, which is the inner copy of the layer above it if it is
    not the outermost one. If the function was not wrapped with ``wrapper``,
    it will return the first argument.
    """
    # DEV: Multiple wrapping layers are singly-linked via their links. When we
    # find the layer that needs to be removed we move the next one over it, so
    # that the function at the deletion site takes over the tail.
    f = cast(FunctionType, wf)
    while True:
        with _wrapped_lock:
            layers = _layers(f)

        for holder, link in layers:
            if _is_wrapper(link.wrapper, wrapper):
                break
        else:
            # The function is not wrapped with wrapper so we return it as is.
            return f

        # The code swap and link update must be atomic: two concurrent unwrap
        # calls on the same function and wrapper must not both succeed. The
        # layer was matched outside the lock, so check that it is still in
        # place, and look again if the layers changed in the meantime.
        with _wrapped_lock:
            if _get_link(holder) is not link:
                continue
            inner = link.wrapped
            _retire(holder, holder.__code__, link)
            holder.__code__ = inner.__code__
            _set_link(holder, _get_link(inner))

        # The function the layer was removed from: f for the outermost layer,
        # the inner copy of the layer above it otherwise. Calling it runs only
        # the layers that were below the removed one (e.g. the lazy context
        # trampoline calls it to proceed with the call it is serving).
        return holder


def get_function_code(f: FunctionType) -> CodeType:
    with _wrapped_lock:
        link = _get_link(f)
        return (link.wrapped if link is not None else f).__code__


def set_function_code(f: FunctionType, code: CodeType) -> None:
    with _wrapped_lock:
        link = _get_link(f)
        (link.wrapped if link is not None else f).__code__ = code


def get_wrapped(f: FunctionType) -> Optional[FunctionType]:
    """Return the inner bytecode copy of *f* if it is wrapped, else None."""
    with _wrapped_lock:
        link = _get_link(_unwrap_method(f))
        return link.wrapped if link is not None else None
